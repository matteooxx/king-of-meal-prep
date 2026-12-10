"""ai/store.py (final plan R1.5): provider rows, the write-ahead
reservation and the counting rules of §3.7, stale rows and pruning."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import config
import db
from ai import store
from ai.registry import UNLIMITED

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 12, 0, 0, 500000, tzinfo=timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")
YESTERDAY = (NOW - timedelta(days=1)).strftime("%Y-%m-%d")
# Each count inside a reservation is followed by this pause, so racing
# reservations overlap whenever the lock does not serialise them.
RACE_PAUSE_S = 0.05


def reset_database() -> None:
    db.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    db.init()


def gemini_id() -> int:
    return int(db._conn().execute(
        "SELECT id FROM ai_providers WHERE kind = 'gemini'"
    ).fetchone()[0])


def set_cap(provider_id: int, role: str, cap: int | None) -> None:
    db._conn().execute(
        f"UPDATE ai_providers SET daily_cap_{role} = ? WHERE id = ?",
        (cap, provider_id),
    )


def add_provider(label: str, *, address_class: str = "hosted",
                 base_url: str = "https://llm-gw.example/v1",
                 confirmed_url: str | None = None, priority: int = 10,
                 enabled: int = 1, caps=(None, None, None),
                 models=("m-fast", "m-quality", None)) -> int:
    confirmed_at = None if confirmed_url is None else "2026-12-01T10:00:00+00:00"
    cursor = db._conn().execute(
        "INSERT INTO ai_providers (kind, label, base_url, address_class, "
        "model_fast, model_quality, model_vision, enabled, priority, "
        "local_confirmed_at, local_confirmed_url, daily_cap_fast, "
        "daily_cap_quality, daily_cap_vision, created_at, updated_at) "
        "VALUES ('openai_compat', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "'2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00')",
        (label, base_url, address_class, *models, enabled, priority,
         confirmed_at, confirmed_url, *caps),
    )
    return int(cursor.lastrowid)


def add_row(*, run_id: str, status: str, task: str = "recipe_generate",
            role: str = "quality", provider_id: int | None = None,
            ts: str | None = None, attempt: int = 1) -> None:
    db._conn().execute(
        "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
        "provider_id, provider_kind, locality, model, status) VALUES "
        "(?, ?, ?, ?, ?, 'generic', ?, 'gemini', 'hosted', 'm', ?)",
        (ts or (NOW - timedelta(seconds=60)).isoformat(timespec="microseconds"),
         run_id, attempt, task, role,
         gemini_id() if provider_id is None else provider_id, status),
    )


def args(**overrides):
    values = dict(
        run_id="run-1", attempt=1, task="recipe_generate", role="quality",
        privacy="generic", provider_id=gemini_id(), provider_kind="gemini",
        base_url=None, locality="hosted", model="gemini-2.5-pro",
        task_cap=UNLIMITED, now=NOW,
    )
    values.update(overrides)
    # Kind, URL and locality follow the provider row unless a test claims
    # them (what the router verified).
    stored = store.provider(values["provider_id"])
    if stored is not None:
        if "provider_kind" not in overrides:
            values["provider_kind"] = stored.kind
        if "base_url" not in overrides:
            values["base_url"] = stored.base_url
        if "locality" not in overrides:
            values["locality"] = stored.locality
    return values


def has_ts_index() -> bool:
    row = db._conn().execute(
        "SELECT tbl_name, sql FROM sqlite_master "
        "WHERE type = 'index' AND name = 'idx_ai_calls_ts'"
    ).fetchone()
    return row is not None and row["tbl_name"] == "ai_calls" and \
        row["sql"].endswith("ON ai_calls(ts)")


class FakeSend:
    """Counts the requests that would have gone out."""

    def __init__(self):
        self.count = 0
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            self.count += 1


def attempt(send: FakeSend, **overrides) -> int:
    """The router's order: reserve, then send; a failed reservation
    raises before the send."""
    call_id = store.reserve(**args(**overrides))
    send()
    return call_id


def rows(where: str = "1", params=()) -> list[dict]:
    return [dict(r) for r in db._conn().execute(
        f"SELECT * FROM ai_calls WHERE {where} ORDER BY id", params
    )]


@contextmanager
def widened_race():
    """Pause after every count inside a reservation."""
    patches = []
    for name in ("_count_task_runs", "_count_provider_attempts"):
        real = getattr(store, name)

        def slow(*a, _real=real, **k):
            n = _real(*a, **k)
            time.sleep(RACE_PAUSE_S)
            return n
        patches.append(mock.patch.object(store, name, slow))
    for p in patches:
        p.start()
    try:
        yield
    finally:
        for p in patches:
            p.stop()


def race(n: int, make_args) -> dict:
    """`n` threads reserve at once; each sends after a reservation."""
    barrier = threading.Barrier(n)
    send = FakeSend()
    lock = threading.Lock()
    refused: list[str] = []
    errors: list[str] = []

    def worker(i: int) -> None:
        try:
            barrier.wait(timeout=10)
            try:
                attempt(send, **make_args(i))
            except store.CapReached as e:
                with lock:
                    refused.append(e.reason)
        except Exception as e:  # noqa: BLE001 - reported by the test
            with lock:
                errors.append(repr(e))
        finally:
            db.close_thread_conn()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    with widened_race():
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    return {"sends": send.count, "refused": refused, "errors": errors}


class PrivacyCheckTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_personal_insert_for_hosted_or_private_raises_and_sends_nothing(self):
        private = add_provider("Home", address_class="private",
                               base_url="http://10.0.0.1:8080/v1")
        send = FakeSend()
        for locality, provider_id in (("hosted", gemini_id()), ("private", private)):
            with self.subTest(locality=locality):
                with self.assertRaisesRegex(sqlite3.IntegrityError,
                                            "CHECK constraint failed"):
                    attempt(send, privacy="personal", locality=locality,
                            provider_id=provider_id)
                # The plain insert is refused by the table itself, too.
                with self.assertRaises(sqlite3.IntegrityError):
                    db._conn().execute(
                        "INSERT INTO ai_calls (ts, run_id, attempt, task, role, "
                        "privacy, provider_kind, locality, model, status) VALUES "
                        "('2026-12-09T10:00:00', 'r', 1, 't', 'fast', 'personal', "
                        "'gemini', ?, 'm', 'started')", (locality,))
        self.assertEqual(send.count, 0)
        self.assertEqual(rows(), [])
        self.assertFalse(db._conn().in_transaction)

    def test_personal_row_for_a_confirmed_local_provider_is_reserved(self):
        url = "http://10.0.0.1:8080/v1"
        local = add_provider("Home", address_class="private", base_url=url,
                             confirmed_url=url)
        call_id = store.reserve(**args(privacy="personal", locality="local",
                                       provider_id=local,
                                       provider_kind="openai_compat"))
        [row] = rows()
        self.assertEqual(row["id"], call_id)
        self.assertEqual((row["privacy"], row["locality"], row["status"]),
                         ("personal", "local", "started"))


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_eight_threads_against_a_provider_cap_of_three_send_three(self):
        set_cap(gemini_id(), "quality", 3)
        result = race(8, lambda i: {"run_id": f"run-{i}"})
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["sends"], 3)
        self.assertEqual(result["refused"], [store.CapReached.PROVIDER] * 5)
        self.assertEqual(len(rows("status = 'started'")), 3)

    def test_eight_threads_against_a_task_cap_of_three_send_three(self):
        set_cap(gemini_id(), "quality", None)
        result = race(8, lambda i: {"run_id": f"run-{i}", "task_cap": 3})
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["sends"], 3)
        self.assertEqual(result["refused"], [store.CapReached.TASK] * 5)
        self.assertEqual(len({r["run_id"] for r in rows()}), 3)

    CHILD = r"""
import json, os, sys, threading, time
from datetime import datetime
from unittest import mock
import db
from ai import store
from ai.registry import UNLIMITED

provider_id, tag, ready, go, n, now, pause = sys.argv[1:8]
provider_id, n, pause = int(provider_id), int(n), float(pause)
now = datetime.fromisoformat(now)
for name in ("_count_task_runs", "_count_provider_attempts"):
    real = getattr(store, name)
    def slow(*a, _real=real, **k):
        v = _real(*a, **k)
        time.sleep(pause)
        return v
    setattr(store, name, slow)
sends, refused, errors = [], [], []
lock = threading.Lock()
open(ready, "w").close()
deadline = time.monotonic() + 30
while not os.path.exists(go):
    if time.monotonic() > deadline:
        sys.exit("no go signal")
    time.sleep(0.005)
barrier = threading.Barrier(n)
def worker(i):
    try:
        barrier.wait(timeout=10)
        try:
            store.reserve(run_id=f"{tag}-{i}", attempt=1, task="recipe_generate",
                          role="quality", privacy="generic",
                          provider_id=provider_id, provider_kind="gemini",
                          base_url=None, locality="hosted",
                          model="gemini-2.5-pro",
                          task_cap=UNLIMITED, now=now)
        except store.CapReached as e:
            with lock:
                refused.append(e.reason)
            return
        with lock:
            sends.append(i)  # the fake send
    except Exception as e:
        with lock:
            errors.append(repr(e))
    finally:
        db.close_thread_conn()
threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
for t in threads: t.start()
for t in threads: t.join(60)
print(json.dumps({"sends": len(sends), "refused": refused, "errors": errors}))
"""

    def test_two_processes_against_a_provider_cap_of_three_send_three(self):
        set_cap(gemini_id(), "quality", 3)
        db.close_thread_conn()
        with tempfile.TemporaryDirectory() as sync:
            go = os.path.join(sync, "go")
            # Absolute, whatever the parent was given: the children run
            # with cwd=REPO (review #14d, 2; the guard refuses relative paths).
            env = {**os.environ, "DB_PATH": str(Path(config.DB_PATH).resolve())}
            procs, readies = [], []
            for tag in ("p1", "p2"):
                ready = os.path.join(sync, f"ready-{tag}")
                readies.append(ready)
                procs.append(subprocess.Popen(
                    [sys.executable, "-c", self.CHILD, str(gemini_id()), tag,
                     ready, go, "4", NOW.isoformat(), str(RACE_PAUSE_S)],
                    cwd=REPO, env=env, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True,
                ))
            try:
                deadline = time.monotonic() + 30
                while not all(os.path.exists(r) for r in readies):
                    self.assertLess(time.monotonic(), deadline, "children not ready")
                    time.sleep(0.01)
                Path(go).touch()
                results = []
                for p in procs:
                    out, err = p.communicate(timeout=60)
                    self.assertEqual(p.returncode, 0, err)
                    results.append(json.loads(out))
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
        self.assertEqual([r["errors"] for r in results], [[], []])
        self.assertEqual(sum(r["sends"] for r in results), 3)
        self.assertEqual(sum(len(r["refused"]) for r in results), 5)
        self.assertEqual(len(rows("status = 'started'")), 3)


class ReservationTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_nothing_is_sent_when_the_reservation_fails(self):
        send = FakeSend()
        set_cap(gemini_id(), "quality", 1)
        uncapped = add_provider("Uncapped")
        attempt(send, run_id="first")
        self.assertEqual(send.count, 1)
        failures = {
            "provider cap": dict(run_id="second"),
            "task cap": dict(run_id="third", task_cap=1),
            "privacy CHECK": dict(run_id="fourth", privacy="personal",
                                  provider_id=uncapped),
            "unknown provider": dict(run_id="fifth", provider_id=9999),
        }
        expected = {
            "provider cap": store.CapReached,
            "task cap": store.CapReached,
            "privacy CHECK": sqlite3.IntegrityError,
            "unknown provider": store.ProviderGone,
        }
        for name, overrides in failures.items():
            with self.subTest(name):
                with self.assertRaises(expected[name]):
                    attempt(send, **overrides)
        self.assertEqual(send.count, 1)
        self.assertEqual([r["run_id"] for r in rows()], ["first"])

    def test_nothing_is_sent_when_the_database_stays_locked(self):
        holder = sqlite3.connect(config.DB_PATH, isolation_level=None)
        send = FakeSend()
        try:
            holder.execute("BEGIN IMMEDIATE")
            db._conn().execute("PRAGMA busy_timeout = 100")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                attempt(send)
            self.assertEqual(send.count, 0)
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        # The thread is usable afterwards: no transaction left marked open.
        self.assertFalse(getattr(db._local, "in_tx", False))
        attempt(send)
        self.assertEqual(send.count, 1)

    def test_a_row_that_ends_in_failure_stops_counting(self):
        set_cap(gemini_id(), "quality", 1)
        for status in ("error", "timeout", "rate_limited", "invalid_output",
                       "refused"):
            with self.subTest(status=status):
                call_id = store.reserve(**args(run_id=f"a-{status}"))
                with self.assertRaises(store.CapReached):
                    store.reserve(**args(run_id=f"b-{status}"))
                self.assertTrue(store.finish(call_id, status, error_code="x_code"))
        # ...while an ok row keeps counting.
        call_id = store.reserve(**args(run_id="ok"))
        self.assertTrue(store.finish(call_id, "ok", input_tokens=3,
                                     output_tokens=4, duration_ms=50))
        with self.assertRaises(store.CapReached) as caught:
            store.reserve(**args(run_id="after-ok"))
        self.assertEqual(caught.exception.reason, store.CapReached.PROVIDER)

    def test_an_error_row_stops_counting_for_the_task_cap(self):
        call_id = store.reserve(**args(run_id="r1", task_cap=1))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="r2", task_cap=1))
        store.finish(call_id, "error", error_code="server_error")
        store.reserve(**args(run_id="r2", task_cap=1))

    def test_fifth_run_falls_back_on_its_second_attempt_and_sixth_is_refused(self):
        a = gemini_id()
        b = add_provider("Backup", priority=20, caps=(None, 50, None))
        send = FakeSend()

        def run(run_id, outcomes):
            for n, (provider_id, status) in enumerate(outcomes, start=1):
                call_id = attempt(send, run_id=run_id, attempt=n, task_cap=5,
                                  provider_id=provider_id)
                store.finish(call_id, status,
                             error_code=None if status == "ok" else "server_error")

        # Four runs already ok, two of them after a failed first attempt.
        run("run-1", [(a, "ok")])
        run("run-2", [(a, "error"), (b, "ok")])
        run("run-3", [(a, "ok")])
        run("run-4", [(a, "timeout"), (b, "ok")])
        self.assertEqual(send.count, 6)
        # Fifth run: the first attempt fails, the second is admitted.
        run("run-5", [(a, "error"), (b, "ok")])
        self.assertEqual(send.count, 8)
        self.assertEqual(
            [(r["attempt"], r["status"]) for r in rows("run_id = 'run-5'")],
            [(1, "error"), (2, "ok")],
        )
        # Sixth run: refused, nothing sent, no row.
        with self.assertRaises(store.CapReached) as caught:
            attempt(send, run_id="run-6", task_cap=5, provider_id=a)
        self.assertEqual(caught.exception.reason, store.CapReached.TASK)
        self.assertEqual(send.count, 8)
        self.assertEqual(rows("run_id = 'run-6'"), [])

    def test_the_current_run_is_not_counted_against_its_own_cap(self):
        for i in range(4):
            add_row(run_id=f"other-{i}", status="ok")
        # Run 5's first attempt is still open (e.g. its finish was lost).
        add_row(run_id="run-5", status="started")
        store.reserve(**args(run_id="run-5", attempt=2, task_cap=5))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="run-6", task_cap=5))

    def test_the_task_cap_counts_runs_not_attempts(self):
        add_row(run_id="r1", status="ok")
        add_row(run_id="r2", status="ok")
        add_row(run_id="r3", status="started", attempt=1)  # never closed
        add_row(run_id="r3", status="ok", attempt=2)
        add_row(run_id="r4", status="error", attempt=1)
        add_row(run_id="r4", status="ok", attempt=2)
        store.reserve(**args(run_id="r5", task_cap=5))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="r6", task_cap=5))

    def test_tasks_sharing_a_cap_count_together(self):
        shared = ("recipe_generate", "recipe_generate_local")
        for i in range(3):
            add_row(run_id=f"g-{i}", status="ok", task="recipe_generate")
        for i in range(2):
            add_row(run_id=f"l-{i}", status="ok", task="recipe_generate_local")
        add_row(run_id="other", status="ok", task="recipe_import_page")
        store.reserve(**args(run_id="x", task_cap=6, cap_tasks=shared))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="y", task="recipe_generate_local",
                                 task_cap=6, cap_tasks=shared))
        # Alone, recipe_generate has 4 runs today.
        store.reserve(**args(run_id="z", task_cap=5))

    def test_unlimited_task_and_uncapped_provider(self):
        set_cap(gemini_id(), "fast", None)
        for i in range(20):
            add_row(run_id=f"t-{i}", status="ok", task="translate_terms",
                    role="fast")
        store.reserve(**args(run_id="next", task="translate_terms", role="fast",
                             task_cap=UNLIMITED))

    def test_provider_caps_are_per_role(self):
        set_cap(gemini_id(), "fast", 1)
        set_cap(gemini_id(), "quality", 1)
        store.reserve(**args(run_id="q", role="quality"))
        store.reserve(**args(run_id="f", role="fast"))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="f2", role="fast"))

    def test_provider_caps_do_not_leak_between_providers(self):
        a = gemini_id()
        b = add_provider("Backup", caps=(1, 1, None))
        set_cap(a, "quality", 1)
        set_cap(a, "fast", 1)
        # A at its quality cap; B, capped for the same role, is admitted.
        store.reserve(**args(run_id="a-q", provider_id=a))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="a-q2", provider_id=a))
        store.reserve(**args(run_id="b-q", provider_id=b))
        # B at its fast cap never refuses A for that role.
        store.reserve(**args(run_id="b-f", provider_id=b, role="fast"))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="b-f2", provider_id=b, role="fast"))
        store.reserve(**args(run_id="a-f", provider_id=a, role="fast"))
        self.assertEqual(
            sorted((r["provider_id"], r["role"]) for r in rows()),
            sorted([(a, "quality"), (b, "quality"), (b, "fast"), (a, "fast")]),
        )

    def test_every_stamp_starts_with_a_t_separated_date(self):
        # The day bounds and age cut-offs compare ts as text: a space
        # separator (or any other shape) would break them.
        pattern = r"^\d{4}-\d\d-\d\dT"
        for i, now in enumerate((
            None, NOW, NOW.replace(microsecond=0),
            datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
            datetime(2027, 1, 1, 1, 0, tzinfo=timezone(timedelta(hours=2))),
            datetime(2026, 12, 9, 6, 0, tzinfo=timezone(timedelta(hours=-11))),
        )):
            store.reserve(**args(run_id=f"r{i}", now=now))
        stamps = [r["ts"] for r in rows()]
        self.assertEqual(len(stamps), 6)
        for ts in stamps:
            self.assertRegex(ts, pattern)
            self.assertTrue(ts.endswith("+00:00"), ts)

    def test_bad_arguments_are_rejected(self):
        for overrides in (dict(task_cap=0), dict(task_cap=None),
                          dict(task_cap=True), dict(role="huge"),
                          dict(attempt=0), dict(run_id="has space"),
                          dict(cap_tasks=("other",)),
                          dict(now=datetime(2026, 12, 9, 12, 0))):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    store.reserve(**args(**overrides))
        self.assertEqual(rows(), [])


class ProviderClaimTests(unittest.TestCase):
    """reserve compares the caller's kind and locality with the stored
    provider row (§3.3) and refuses a mismatch without writing a row."""

    def setUp(self):
        reset_database()

    def assertRefused(self, field, **overrides):
        send = FakeSend()
        with self.assertRaises(store.ProviderMismatch) as caught:
            attempt(send, **overrides)
        self.assertEqual(caught.exception.field, field)
        self.assertEqual(send.count, 0)
        self.assertEqual(rows(), [])
        return caught.exception

    def test_personal_local_claim_for_gemini_is_refused(self):
        error = self.assertRefused("locality", privacy="personal",
                                   locality="local", provider_id=gemini_id())
        self.assertNotIn("local'", str(error))
        self.assertNotIn("hosted", str(error))

    def test_claims_must_match_the_stored_row(self):
        url = "http://10.0.0.1:8080/v1"
        confirmed = add_provider("Home", address_class="private", base_url=url,
                                 confirmed_url=url)
        unconfirmed = add_provider("Lan", address_class="private",
                                   base_url="http://10.0.0.2/v1")
        moved = add_provider("Moved", address_class="private",
                             base_url="http://10.0.0.3/v1",
                             confirmed_url="http://10.0.0.4/v1")
        hosted = add_provider("Cloud")
        cases = (
            ("provider_kind", dict(provider_id=gemini_id(),
                                   provider_kind="openai_compat")),
            ("provider_kind", dict(provider_id=hosted, provider_kind="gemini")),
            ("locality", dict(provider_id=unconfirmed, locality="local",
                              privacy="personal")),
            ("locality", dict(provider_id=moved, locality="local",
                              privacy="personal")),
            ("locality", dict(provider_id=confirmed, locality="hosted")),
            ("locality", dict(provider_id=hosted, locality="private")),
            ("locality", dict(provider_id=hosted, locality="none")),
        )
        for field, overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertRefused(field, **overrides)
        # The true claims are accepted.
        for provider_id in (confirmed, unconfirmed, moved, hosted, gemini_id()):
            store.reserve(**args(run_id=f"ok-{provider_id}", provider_id=provider_id))
        self.assertEqual(
            [r["locality"] for r in rows()],
            ["local", "private", "private", "hosted", "hosted"],
        )

    def test_a_provider_with_a_boundary_violation_serves_nothing(self):
        url = "http://10.0.0.1:8080/v1"
        local = add_provider("Home", address_class="private", base_url=url,
                             confirmed_url=url)
        private = add_provider("Lan", address_class="private",
                               base_url="http://10.0.0.2/v1")
        hosted = add_provider("Cloud")
        db._conn().execute(
            "UPDATE ai_providers SET boundary_violation_at = "
            "'2026-12-09T08:00:00+00:00' WHERE id IN (?, ?, ?)",
            (local, private, hosted))
        self.assertRefused("boundary_violation", provider_id=local,
                           privacy="personal")
        self.assertRefused("boundary_violation", provider_id=private)
        self.assertRefused("boundary_violation", provider_id=hosted)

    def test_the_url_the_router_verified_must_still_be_stored(self):
        lan = add_provider("Lan", address_class="private",
                           base_url="http://10.0.0.2/v1")
        cloud = add_provider("Cloud", base_url="https://llm-gw.example/v1")
        # The owner moved each to another address of the same class after
        # the router chose it.
        self.assertRefused("base_url", provider_id=lan,
                           base_url="http://10.0.0.9/v1")
        self.assertRefused("base_url", provider_id=cloud,
                           base_url="https://other.example/v1")
        # Gemini has no base URL; claiming one is a mismatch too.
        self.assertRefused("base_url", provider_id=gemini_id(),
                           base_url="https://llm-gw.example/v1")
        self.assertRefused("base_url", provider_id=lan, base_url=None)
        store.reserve(**args(run_id="lan", provider_id=lan))
        store.reserve(**args(run_id="gemini", base_url=None))

    def test_a_disabled_provider_is_refused(self):
        cloud = add_provider("Cloud", enabled=0)
        db._conn().execute(
            "UPDATE ai_providers SET enabled = 0 WHERE id = ?", (gemini_id(),))
        self.assertRefused("disabled", provider_id=cloud)
        self.assertRefused("disabled", provider_id=gemini_id())
        db._conn().execute(
            "UPDATE ai_providers SET enabled = 1 WHERE id = ?", (cloud,))
        store.reserve(**args(run_id="back", provider_id=cloud))


class LegacyRowsTests(unittest.TestCase):
    """Rows migrated out of llm_calls count like any other (§3.7)."""

    V8_LLM_CALLS = """CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  model TEXT NOT NULL,
  purpose TEXT NOT NULL,
  input_tokens INTEGER,
  output_tokens INTEGER,
  status TEXT NOT NULL CHECK (status IN ('ok','rate_limited','error'))
);"""
    V8_TRANSLATIONS = """CREATE TABLE IF NOT EXISTS translations (
  english TEXT PRIMARY KEY,
  italian TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('static','gemini'))
)"""

    def setUp(self):
        self.write_schema_eight()
        db.init()
        self.assertEqual(len(rows("run_id LIKE 'legacy-%'")), 11)

    def write_schema_eight(self):
        reset_database()
        db.close_thread_conn()
        for path in Path(config.DB_PATH).parent.glob(
                Path(config.DB_PATH).name + "*"):
            path.unlink()
        schema = db.SCHEMA
        for new, old in ((db._AI_PROVIDERS_SQL + ";", ""),
                         (db._AI_PROVIDERS_GEMINI_INDEX_SQL + ";", ""),
                         (db._AI_CALLS_SQL + ";", self.V8_LLM_CALLS),
                         (db._TRANSLATIONS_SQL, self.V8_TRANSLATIONS)):
            self.assertIn(new, schema)
            schema = schema.replace(new, old)
        legacy = sqlite3.connect(config.DB_PATH)
        legacy.executescript(schema)
        flash, pro = "gemini-2.5-flash", "gemini-2.5-pro"
        legacy.executemany(
            "INSERT INTO llm_calls (ts, model, purpose, input_tokens, "
            "output_tokens, status) VALUES (?, ?, ?, 1, 1, ?)",
            [
                (f"{TODAY}T01:00:00.123456", flash, "translate_ingredient", "ok"),
                (f"{TODAY}T02:00:00.123456", flash, "translate_ingredient", "ok"),
                (f"{TODAY}T03:00:00.123456", flash, "translate_ingredient", "error"),
                (f"{TODAY}T04:00:00.123456", flash, "translate_ingredient",
                 "rate_limited"),
                (f"{YESTERDAY}T23:00:00.123456", flash, "translate_ingredient", "ok"),
            ] + [
                (f"{TODAY}T0{i}:30:00", pro, "recipe_generate", "ok")
                for i in range(4)
            ] + [
                (f"{TODAY}T05:30:00", pro, "recipe_generate", "error"),
                (f"{YESTERDAY}T10:00:00", pro, "recipe_generate", "ok"),
            ],
        )
        legacy.execute(
            "INSERT INTO settings_kv (key, value_json, updated_at, is_default) "
            "VALUES ('gemini_daily_caps', '{\"flash\": 3, \"pro\": 40}', "
            "'2026-12-01T10:00:00+00:00', 0)"
        )
        legacy.execute("PRAGMA user_version = 8")
        legacy.commit()
        legacy.close()

    def test_a_migrated_database_has_the_ts_index(self):
        self.assertTrue(has_ts_index())

    def test_migration_nine_itself_creates_the_ts_index(self):
        # Not only db.init() afterwards: the migration step creates it.
        self.write_schema_eight()
        c = sqlite3.connect(config.DB_PATH, isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE")
            db._migration_9(c)
            c.execute("COMMIT")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_ai_calls_ts' AND tbl_name = 'ai_calls'"
            ).fetchone()[0], 1)
        finally:
            c.close()

    def test_todays_legacy_ok_rows_count_against_the_provider_cap(self):
        # Two ok flash rows today against a cap of 3: one more attempt.
        store.reserve(**args(run_id="new-1", task="translate_terms",
                             role="fast", model="gemini-2.5-flash"))
        with self.assertRaises(store.CapReached) as caught:
            store.reserve(**args(run_id="new-2", task="translate_terms",
                                 role="fast", model="gemini-2.5-flash"))
        self.assertEqual(caught.exception.reason, store.CapReached.PROVIDER)

    def test_todays_legacy_generations_count_against_the_task_cap(self):
        # Four ok generations today (legacy), daily_cap 5: one more run.
        store.reserve(**args(run_id="new-1", task_cap=5))
        with self.assertRaises(store.CapReached) as caught:
            store.reserve(**args(run_id="new-2", task_cap=5))
        self.assertEqual(caught.exception.reason, store.CapReached.TASK)


class UtcDayTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_counts_reset_at_midnight_utc(self):
        set_cap(gemini_id(), "quality", 2)
        for i in range(5):
            add_row(run_id=f"y-{i}", status="ok",
                    ts=f"{YESTERDAY}T23:59:59.999999+00:00")
        add_row(run_id="t-0", status="ok", ts=f"{TODAY}T00:00:00.000000+00:00")
        tomorrow = (NOW + timedelta(days=1)).strftime("%Y-%m-%d")
        for i in range(5):
            add_row(run_id=f"n-{i}", status="ok",
                    ts=f"{tomorrow}T00:00:00.000000+00:00")
        store.reserve(**args(run_id="a", task_cap=2))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="b"))

    def test_a_local_time_is_counted_on_its_utc_day(self):
        set_cap(gemini_id(), "quality", 1)
        add_row(run_id="t-0", status="ok", ts=f"{TODAY}T08:00:00.000000+00:00")
        # 01:30 on the 10th at UTC+2 is 23:30 on the 9th in UTC.
        late = datetime(2026, 12, 10, 1, 30, tzinfo=timezone(timedelta(hours=2)))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="a", now=late))
        set_cap(gemini_id(), "quality", 2)
        store.reserve(**args(run_id="a", now=late))
        [row] = rows("run_id = 'a'")
        self.assertEqual(row["ts"], f"{TODAY}T23:30:00.000000+00:00")

    def test_rows_are_stamped_in_utc_without_a_given_time(self):
        call_id = store.reserve(**args(now=None))
        [row] = rows("id = ?", (call_id,))
        stamped = datetime.fromisoformat(row["ts"])
        self.assertEqual(stamped.utcoffset(), timedelta(0))
        self.assertLess(abs(datetime.now(timezone.utc) - stamped),
                        timedelta(minutes=1))


class FinishTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_finish_records_the_outcome_once(self):
        call_id = store.reserve(**args())
        self.assertTrue(store.finish(call_id, "ok", input_tokens=10,
                                     output_tokens=20, duration_ms=1234))
        [row] = rows()
        self.assertEqual(
            (row["status"], row["error_code"], row["input_tokens"],
             row["output_tokens"], row["duration_ms"]),
            ("ok", None, 10, 20, 1234),
        )
        with self.assertLogs("king-of-meal-prep.ai.store", "WARNING"):
            self.assertFalse(store.finish(call_id, "error", error_code="late"))
        self.assertEqual(rows()[0]["status"], "ok")

    def test_finish_takes_only_fixed_tokens(self):
        call_id = store.reserve(**args())
        upstream = "API key not valid. Please pass a valid API key."
        bad = (
            dict(status="started"), dict(status="done"),
            dict(status="error", error_code=upstream),
            dict(status="error", error_code="x" * 41),
            dict(status="ok", error_code="server_error"),
            dict(status="ok", input_tokens=-1),
            dict(status="ok", output_tokens=1.5),
            dict(status="ok", duration_ms=True),
        )
        for kwargs in bad:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    store.finish(call_id, **kwargs)
                self.assertNotIn("API key", str(caught.exception))
        self.assertEqual(rows()[0]["status"], "started")


class TransactionTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_the_store_refuses_to_run_inside_a_caller_transaction(self):
        call_id = store.reserve(**args(run_id="open"))
        calls = {
            "reserve": lambda: store.reserve(**args(run_id="inner")),
            "finish": lambda: store.finish(call_id, "ok"),
            "close_stale": lambda: store.close_stale(NOW + timedelta(days=1)),
            "prune": lambda: store.prune(NOW + timedelta(days=365)),
        }
        for name, call in calls.items():
            with self.subTest(name):
                with self.assertRaises(RuntimeError):
                    with db.tx():
                        call()
        [row] = rows()
        self.assertEqual((row["run_id"], row["status"]), ("open", "started"))
        self.assertFalse(db._conn().in_transaction)

    def test_a_raw_transaction_on_the_connection_is_refused_too(self):
        call_id = store.reserve(**args(run_id="open"))
        c = db._conn()
        c.execute("BEGIN")
        try:
            with self.assertRaisesRegex(RuntimeError, "inside a db transaction"):
                store.reserve(**args(run_id="inner"))
            with self.assertRaisesRegex(RuntimeError, "inside a db transaction"):
                store.finish(call_id, "ok")
        finally:
            c.execute("ROLLBACK")
        self.assertEqual([(r["run_id"], r["status"]) for r in rows()],
                         [("open", "started")])

    def test_a_reservation_is_itself_a_db_transaction(self):
        # Anything nested inside a reservation's transaction is refused as
        # nested, and the reservation rolls back.
        real = store._count_task_runs

        def nests(*a, **k):
            with db.tx():
                pass
            return real(*a, **k)
        with mock.patch.object(store, "_count_task_runs", nests):
            with self.assertRaisesRegex(RuntimeError, "nested"):
                store.reserve(**args(task_cap=5))
        self.assertEqual(rows(), [])
        self.assertFalse(getattr(db._local, "in_tx", False))
        self.assertFalse(db._conn().in_transaction)
        store.reserve(**args(task_cap=5))


class HousekeepingTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    @staticmethod
    def stamp(at: datetime) -> str:
        return at.isoformat(timespec="microseconds")

    def stale_fixture(self):
        add_row(run_id="crashed", status="started",
                ts=self.stamp(NOW - timedelta(seconds=181)))
        add_row(run_id="limit", status="started",
                ts=self.stamp(NOW - timedelta(seconds=180)))
        add_row(run_id="limit-legacy", status="started",
                ts=(NOW - timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%S"))
        add_row(run_id="old-ok", status="ok",
                ts=self.stamp(NOW - timedelta(seconds=900)))

    STALE_AFTER = {
        "crashed": ("error", "stale"),
        "limit": ("started", None),
        "limit-legacy": ("started", None),
        "old-ok": ("ok", None),
    }

    def test_close_stale_closes_started_rows_older_than_180_s(self):
        self.stale_fixture()
        self.assertEqual(store.STALE_AFTER_S, 180)
        self.assertEqual(store.close_stale(NOW), 1)
        self.assertEqual(
            {r["run_id"]: (r["status"], r["error_code"]) for r in rows()},
            self.STALE_AFTER,
        )

    def test_reserve_closes_stale_rows_before_counting(self):
        # Four rows would count; the crashed one is 181 s old, so reserve
        # closes it (no close_stale call) and admits a fourth under cap 4.
        set_cap(gemini_id(), "quality", 4)
        self.stale_fixture()
        store.reserve(**args(run_id="new"))
        by_run = {r["run_id"]: (r["status"], r["error_code"]) for r in rows()}
        self.assertEqual(by_run, {**self.STALE_AFTER, "new": ("started", None)})
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="newer"))
        crashed = rows("run_id = 'crashed'")[0]["id"]
        with self.assertLogs("king-of-meal-prep.ai.store", "WARNING"):
            self.assertFalse(store.finish(crashed, "ok"))
        self.assertEqual(rows("run_id = 'crashed'")[0]["status"], "error")

    def test_a_crash_shortly_before_a_restart_does_not_hold_the_cap_all_day(self):
        # The reviewer's case: cap 1, the process dies 30 s after reserving
        # and restarts (housekeeping finds nothing stale yet); later calls
        # must not be refused for the rest of the UTC day.
        set_cap(gemini_id(), "quality", 1)
        crash = NOW - timedelta(hours=6)
        store.reserve(**args(run_id="crashed", now=crash))
        self.assertEqual(store.housekeeping(crash + timedelta(seconds=30)), (0, 0))
        call_id = store.reserve(**args(run_id="later"))
        self.assertEqual(
            [(r["run_id"], r["status"], r["error_code"]) for r in rows()],
            [("crashed", "error", "stale"), ("later", "started", None)],
        )
        self.assertTrue(store.finish(call_id, "ok"))

    def test_stale_closes_are_logged_only_once_committed(self):
        add_row(run_id="crashed", status="started",
                ts=self.stamp(NOW - timedelta(seconds=181)))
        set_cap(gemini_id(), "quality", 0)
        with self.assertNoLogs("king-of-meal-prep.ai.store", "INFO"):
            with self.assertRaises(store.CapReached):
                store.reserve(**args(run_id="refused"))
        self.assertEqual(rows("run_id = 'crashed'")[0]["status"], "started")
        set_cap(gemini_id(), "quality", 1)
        with self.assertLogs("king-of-meal-prep.ai.store", "INFO") as logs:
            store.reserve(**args(run_id="admitted"))
        self.assertEqual(logs.output,
                         ["INFO:king-of-meal-prep.ai.store:"
                          "closed 1 stale ai_calls rows"])
        self.assertEqual(rows("run_id = 'crashed'")[0]["status"], "error")

    def test_rows_older_than_ninety_days_are_pruned(self):
        edge = NOW - timedelta(days=90)
        naive_edge = edge.strftime("%Y-%m-%dT%H:%M:%S")
        cases = {
            "exactly-90-days": (self.stamp(edge), True),
            "90-days-and-1s": (self.stamp(edge - timedelta(seconds=1)), False),
            "legacy-exactly": (naive_edge, True),
            "legacy-older": (
                (edge - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%f"),
                False),
            "recent": (self.stamp(NOW - timedelta(days=1)), True),
        }
        for run_id, (ts, _) in cases.items():
            add_row(run_id=run_id, status="ok", ts=ts)
        self.assertEqual(store.RETENTION_DAYS, 90)
        self.assertEqual(store.prune(NOW), 2)
        self.assertEqual(
            {r["run_id"] for r in rows()},
            {k for k, (_, kept) in cases.items() if kept},
        )

    def test_housekeeping_closes_then_prunes(self):
        add_row(run_id="ancient-open", status="started",
                ts=self.stamp(NOW - timedelta(days=91)))
        add_row(run_id="stale", status="started",
                ts=self.stamp(NOW - timedelta(hours=1)))
        add_row(run_id="live", status="started",
                ts=self.stamp(NOW - timedelta(seconds=5)))
        self.assertEqual(store.housekeeping(NOW), (2, 1))
        self.assertEqual(
            [(r["run_id"], r["status"]) for r in rows()],
            [("stale", "error"), ("live", "started")],
        )


class ProviderTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_a_fresh_database_has_the_ts_index(self):
        self.assertTrue(has_ts_index())
        plan = " ".join(r[3] for r in db._conn().execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM ai_calls "
            "WHERE ts >= '2026-12-09' AND ts < '2026-12-10'"))
        self.assertIn("idx_ai_calls_ts", plan)

    def test_enabled_providers_in_priority_order(self):
        url = "http://172.18.0.5:30068/v1"
        local = add_provider("Gateway", address_class="private", base_url=url,
                             confirmed_url=url, priority=0,
                             caps=(None, 7, None))
        add_provider("Off", priority=-5, enabled=0)
        moved = add_provider("Moved", address_class="private",
                             base_url="http://10.0.0.2/v1",
                             confirmed_url="http://10.0.0.1/v1", priority=50)
        listed = store.providers()
        self.assertEqual([p.label for p in listed], ["Gateway", "Gemini", "Moved"])
        self.assertEqual([p.label for p in store.providers(enabled_only=False)],
                         ["Off", "Gateway", "Gemini", "Moved"])
        gateway, gemini, other = listed
        self.assertEqual((gateway.id, gateway.kind, gateway.locality),
                         (local, "openai_compat", "local"))
        self.assertEqual(gateway.daily_cap("quality"), 7)
        self.assertIsNone(gateway.daily_cap("fast"))
        self.assertEqual(gateway.model("quality"), "m-quality")
        self.assertIsNone(gateway.model("vision"))
        self.assertEqual((gemini.kind, gemini.address_class, gemini.locality),
                         ("gemini", "hosted", "hosted"))
        self.assertEqual((gemini.daily_cap("fast"), gemini.daily_cap("quality")),
                         (1200, 40))
        self.assertEqual(gemini.model("fast"), "gemini-2.5-flash")
        # A confirmation given for another URL does not make it local.
        self.assertEqual((other.id, other.confirmed, other.locality),
                         (moved, False, "private"))
        self.assertEqual(store.provider(local), gateway)
        self.assertIsNone(store.provider(9999))
        with self.assertRaises(ValueError):
            gateway.model("huge")


class SettleTests(unittest.TestCase):
    """R1.6: reserve(settle=...) finishes the run's previous failed attempt
    in the reservation's own transaction (§3.7: an admitted run keeps a
    counting row while it falls back)."""

    def setUp(self):
        reset_database()

    def test_the_interleaving_that_lost_an_admitted_run(self):
        # daily_cap 5, four runs ok today; run 5's attempt 1 failed. With
        # finish-then-reserve, run 6 slipped in and run 5's fallback was
        # refused. With settle, run 6 is refused and run 5 falls back.
        for i in range(4):
            add_row(run_id=f"done-{i}", status="ok")
        other = add_provider("Other")
        first = store.reserve(**args(run_id="run-5", task_cap=5))
        failed = store.Outcome(first, "error", error_code="server_error")
        with self.assertRaises(store.CapReached) as caught:
            store.reserve(**args(run_id="run-6", task_cap=5))
        self.assertEqual(caught.exception.reason, store.CapReached.TASK)
        second = store.reserve(**args(run_id="run-5", attempt=2, task_cap=5,
                                      provider_id=other, settle=failed))
        self.assertEqual(
            [(r["id"], r["status"], r["error_code"]) for r in rows("run_id = 'run-5'")],
            [(first, "error", "server_error"), (second, "started", None)])
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="run-6", task_cap=5))

    def test_finish_first_would_have_admitted_run_6(self):
        # The old order, for contrast: the failed row stops counting at once.
        for i in range(4):
            add_row(run_id=f"done-{i}", status="ok")
        first = store.reserve(**args(run_id="run-5", task_cap=5))
        store.finish(first, "error", error_code="server_error")
        store.reserve(**args(run_id="run-6", task_cap=5))
        with self.assertRaises(store.CapReached):
            store.reserve(**args(run_id="run-5", attempt=2, task_cap=5))

    def test_a_settled_row_no_longer_counts_against_its_provider(self):
        set_cap(gemini_id(), "quality", 1)
        first = store.reserve(**args())
        with self.assertRaises(store.CapReached):
            store.reserve(**args(attempt=2))  # the open row still counts
        second = store.reserve(**args(attempt=2, settle=store.Outcome(
            first, "invalid_output", error_code="schema_no_json",
            input_tokens=5, output_tokens=6, duration_ms=70)))
        [a, b] = rows()
        self.assertEqual((a["status"], a["error_code"], a["input_tokens"],
                          a["output_tokens"], a["duration_ms"]),
                         ("invalid_output", "schema_no_json", 5, 6, 70))
        self.assertEqual((b["id"], b["status"]), (second, "started"))

    def test_a_refused_reservation_rolls_the_settle_back(self):
        set_cap(gemini_id(), "quality", 1)
        other = add_provider("Other", caps=(None, 0, None))
        first = store.reserve(**args())
        with self.assertRaises(store.CapReached):
            store.reserve(**args(attempt=2, provider_id=other,
                                 settle=store.Outcome(first, "error",
                                                      error_code="server_error")))
        self.assertEqual([r["status"] for r in rows()], ["started"])
        # The caller still owns it and finishes it at the end of the run.
        self.assertTrue(store.finish(first, "error", error_code="server_error"))

    def test_settling_a_row_that_is_not_open_only_logs(self):
        first = store.reserve(**args())
        store.finish(first, "error", error_code="stale")
        with self.assertLogs("king-of-meal-prep.ai.store", "WARNING"):
            store.reserve(**args(attempt=2, settle=store.Outcome(
                first, "timeout", error_code="timeout")))
        self.assertEqual([r["status"] for r in rows()], ["error", "started"])
        self.assertEqual(rows()[0]["error_code"], "stale")

    def test_outcomes_take_only_fixed_tokens(self):
        upstream = "API key not valid. Please pass a valid API key."
        bad = (
            dict(status="started"), dict(status="done"),
            dict(status="error", error_code=upstream),
            dict(status="ok", error_code="server_error"),
            dict(status="ok", input_tokens=-1),
            dict(status="ok", duration_ms=True),
        )
        for kwargs in bad:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    store.Outcome(1, **kwargs)
                self.assertNotIn("API key", str(caught.exception))
        with self.assertRaises(ValueError):
            store.reserve(**args(settle=("not", "an", "outcome")))
        with self.assertRaises(ValueError):
            store.finish_outcome(None)

    def test_finish_outcome(self):
        call_id = store.reserve(**args())
        self.assertTrue(store.finish_outcome(store.Outcome(call_id, "ok",
                                                           duration_ms=5)))
        self.assertEqual(rows()[0]["status"], "ok")
        with self.assertRaises(RuntimeError):
            with db.tx():
                store.finish_outcome(store.Outcome(call_id, "ok"))


class RefusalRowTests(unittest.TestCase):
    """R1.6: record_refusal writes the final row of a run refused before
    any provider (§3.6 status `refused`, locality 'none'; §5 busy rows)."""

    def setUp(self):
        reset_database()

    def refuse(self, **overrides):
        values = dict(run_id="refused-1", attempt=1, task="recipe_generate",
                      role="quality", privacy="generic", error_code="busy",
                      now=NOW)
        values.update(overrides)
        return store.record_refusal(**values)

    def test_the_row(self):
        row_id = self.refuse(privacy="personal", error_code="local_ai_required")
        [row] = rows()
        self.assertEqual(
            {k: row[k] for k in ("id", "ts", "run_id", "attempt", "task", "role",
                                 "privacy", "provider_id", "provider_kind",
                                 "locality", "model", "status", "error_code")},
            {"id": row_id, "ts": NOW.isoformat(timespec="microseconds"),
             "run_id": "refused-1", "attempt": 1, "task": "recipe_generate",
             "role": "quality", "privacy": "personal", "provider_id": None,
             "provider_kind": "none", "locality": "none", "model": "",
             "status": "refused", "error_code": "local_ai_required"})

    def test_refusal_rows_never_count(self):
        set_cap(gemini_id(), "quality", 1)
        for i, code in enumerate(sorted(store.REFUSAL_CODES) * 3):
            self.refuse(run_id=f"r-{i}", error_code=code)
        store.reserve(**args(run_id="real", task_cap=1))

    def test_only_fixed_codes_and_valid_fields(self):
        self.assertEqual(store.REFUSAL_CODES,
                         {"busy", "cap_reached", "local_ai_required"})
        for overrides in (dict(error_code="all_failed"),
                          dict(error_code="Upstream said no"),
                          dict(run_id="bad id"), dict(attempt=0),
                          dict(role="huge"), dict(privacy="secret"),
                          dict(task="")):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.refuse(**overrides)
        self.assertEqual(rows(), [])

    def test_not_inside_a_caller_transaction(self):
        with self.assertRaises(RuntimeError):
            with db.tx():
                self.refuse()
        self.assertEqual(rows(), [])

    def test_the_refusal_settles_the_last_failed_row_in_its_own_write(self):
        # Review #14b: a run refused after falling back ends with ONE write.
        first = store.reserve(**args(run_id="refused-1"))
        failed = store.Outcome(first, "timeout", error_code="timeout",
                               input_tokens=5, output_tokens=0, duration_ms=1200)
        with mock.patch.object(db, "tx", wraps=db.tx) as tx:
            row_id = self.refuse(attempt=2, error_code="cap_reached", settle=failed)
        tx.assert_called_once()
        self.assertEqual(
            [(r["id"], r["status"], r["error_code"], r["input_tokens"],
              r["output_tokens"], r["duration_ms"]) for r in rows()],
            [(first, "timeout", "timeout", 5, 0, 1200),
             (row_id, "refused", "cap_reached", None, None, None)])

    def test_a_refusal_row_that_is_rejected_rolls_the_settle_back(self):
        first = store.reserve(**args(run_id="refused-1"))
        failed = store.Outcome(first, "error", error_code="server_error")
        with mock.patch.object(store, "NO_MODEL", None), \
                self.assertRaises(sqlite3.IntegrityError):
            self.refuse(attempt=2, settle=failed)
        [row] = rows()
        self.assertEqual((row["status"], row["error_code"]), ("started", None))
        for bad in ("settle", 7, {"call_id": first}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.refuse(attempt=2, settle=bad)
        self.assertEqual(len(rows()), 1)

    def test_settling_a_row_that_is_not_open_still_writes_the_refusal(self):
        first = store.reserve(**args(run_id="refused-1"))
        store.finish(first, "error", error_code="server_error")
        late = store.Outcome(first, "timeout", error_code="timeout")
        self.refuse(attempt=2, settle=late)
        self.assertEqual([(r["status"], r["error_code"]) for r in rows()],
                         [("error", "server_error"), ("refused", "busy")])


class StoreSupportTests(unittest.TestCase):
    """What R1.6 added for the router: in_transaction(), Provider.updated_at,
    and the exact base URL comparison (review note 10)."""

    def setUp(self):
        reset_database()

    def test_in_transaction(self):
        self.assertFalse(store.in_transaction())
        with db.tx():
            self.assertTrue(store.in_transaction())
        c = db._conn()
        c.execute("BEGIN")
        try:
            self.assertTrue(store.in_transaction())
        finally:
            c.execute("ROLLBACK")
        self.assertFalse(store.in_transaction())

    def test_provider_updated_at(self):
        cloud = add_provider("Cloud")
        self.assertEqual(store.provider(cloud).updated_at,
                         "2026-12-01T10:00:00+00:00")
        db._conn().execute("UPDATE ai_providers SET updated_at = 'later' WHERE id = ?",
                           (cloud,))
        self.assertEqual(store.provider(cloud).updated_at, "later")

    def test_the_base_url_must_match_exactly(self):
        stored = "https://llm-gw.example/v1"
        cloud = add_provider("Cloud", base_url=stored)
        for claim in (stored + "/", stored.upper(), "https://LLM-GW.example/v1",
                      stored + " ", " " + stored, stored.rstrip("1"),
                      "https://llm-gw.example:443/v1"):
            with self.subTest(claim=claim):
                with self.assertRaises(store.ProviderMismatch) as caught:
                    store.reserve(**args(run_id="r", provider_id=cloud,
                                         base_url=claim))
                self.assertEqual(caught.exception.field, "base_url")
        self.assertEqual(rows(), [])
        # And the other way round: a stored URL with a trailing slash.
        slash = add_provider("Slash", base_url=stored + "/")
        with self.assertRaises(store.ProviderMismatch):
            store.reserve(**args(run_id="r", provider_id=slash, base_url=stored))
        store.reserve(**args(run_id="r", provider_id=slash, base_url=stored + "/"))


if __name__ == "__main__":
    unittest.main()
