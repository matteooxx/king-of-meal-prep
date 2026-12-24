"""R1.6: ai/router.py and the public entry point in ai/__init__.py (final
plan §3.1-§3.4, §3.7; Release 1 step 6).

The Check of R1 step 6, one test each (names start with test_check_):
- `ai.run` inside `db.tx()` raises;
- a fourth concurrent interactive call returns `busy`;
- the breaker opens and half-opens under a fake clock;
- a registered fake personal task returns `local_ai_required` with zero
  transport calls when no provider is confirmed as local (R3.2: a
  confirmed one serves it);
- one invalid output -> one retry -> next provider;
- the total budget (90 s) is enforced under a fake clock.

Fakes only: a fake clock, a fake `send` (ai.transport.send's signature)
or httpx.MockTransport under the real transport; no network. Generic
example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import logging
import os
import sys
import sqlite3
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import httpx

import config
from _fake_dns import FakeDns  # noqa: E402  (tests/_fake_dns.py)
import db
import ai
from ai import router as R
from ai import store
from ai.adapters import HTTPRequest, ProviderError, Reply
from ai.adapters import gemini as G
from ai.registry import (GENERIC, HOUSEHOLD, PERSONAL, TYPED, UNLIMITED,
                         CheckFailed, InputError, Prompt, Registry, Spec, Task)
from ai.transport import Timeouts

REPO = Path(__file__).resolve().parents[1]
KEY = "AIzaTEST-router-key-0123456789"
UPSTREAM = "UPSTREAM-SENTINEL detailed provider text"
HOSTED_URL = "https://llm-gw.example/v1"
OTHER_URL = "https://llm-other.example/v1"
PRIVATE_URL = "http://10.0.0.1:8080/v1"


# ------------------------------------------------------------------ database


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
        "SELECT id FROM ai_providers WHERE kind = 'gemini'").fetchone()[0])


def add_provider(label: str, *, base_url: str = HOSTED_URL,
                 address_class: str = "hosted", confirmed: bool = False,
                 priority: int = 10, caps=(None, None, None),
                 models=("m-fast", "m-quality", None)) -> int:
    cursor = db._conn().execute(
        "INSERT INTO ai_providers (kind, label, base_url, address_class, "
        "model_fast, model_quality, model_vision, enabled, priority, "
        "local_confirmed_at, local_confirmed_url, daily_cap_fast, "
        "daily_cap_quality, daily_cap_vision, created_at, updated_at) "
        "VALUES ('openai_compat', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, "
        "'2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00')",
        (label, base_url, address_class, *models, priority,
         "2026-12-01T10:00:00+00:00" if confirmed else None,
         base_url if confirmed else None, *caps),
    )
    return int(cursor.lastrowid)


def rows(where: str = "1", params=()) -> list[dict]:
    return [dict(r) for r in db._conn().execute(
        f"SELECT * FROM ai_calls WHERE {where} ORDER BY id", params)]


def add_ok_run(run_id: str, task: str) -> None:
    db._conn().execute(
        "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
        "provider_id, provider_kind, locality, model, status) VALUES "
        "(strftime('%Y-%m-%dT%H:%M:%f', 'now'), ?, 1, ?, 'fast', 'generic', ?, "
        "'gemini', 'hosted', 'gemini-2.5-flash', 'ok')",
        (run_id, task, gemini_id()))


# --------------------------------------------------------------------- fakes


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


class FakeSend:
    """ai.transport.send's signature. `script[host]` is a list of actions
    used in order for requests to that host (the last one repeats); an
    action is a reply body, a ProviderError, or a callable
    (request, timeouts) -> body that may raise."""

    def __init__(self, clock: FakeClock | None = None, **script) -> None:
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[dict] = []
        self.clock = clock
        self._lock = threading.Lock()

    def host_of(self, request: HTTPRequest) -> str:
        if request.url.startswith(G.API_BASE):
            return "gemini"
        return httpx.URL(request.url).host.split(".")[0].replace("-", "_")

    def __call__(self, request, *, privacy, timeouts, endpoint, refine=None,
                 max_bytes=None, transport=None):
        host = self.host_of(request)
        with self._lock:
            self.calls.append({"host": host, "privacy": privacy,
                               "timeouts": timeouts, "refine": refine,
                               "request": request, "endpoint": endpoint})
            actions = self.script.get(host) or [ProviderError("connect_failed")]
            action = actions.pop(0) if len(actions) > 1 else actions[0]
        if callable(action) and not isinstance(action, ProviderError):
            return action(request, timeouts)
        if isinstance(action, ProviderError):
            raise ProviderError(action.code, http_status=action.http_status,
                                input_tokens=action.input_tokens,
                                output_tokens=action.output_tokens)
        return action

    def hosts(self) -> list[str]:
        return [c["host"] for c in self.calls]


class _Body(httpx.SyncByteStream):
    """An unread body, as from a real connection."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data


def streamed(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "application/json"},
                          stream=_Body(json.dumps(body).encode()))


def gem(text: str, finish: str = "STOP") -> dict:
    return {"candidates": [{"content": {"parts": [{"text": text}]},
                            "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 22}}


def compat(text: str) -> dict:
    return {"text": text}


def answer(value: str = "ok", **extra) -> str:
    return json.dumps({"answer": value, **extra})


class FakeCompat:
    """A fake adapter for kind openai_compat (Release 2 adds the real one)."""

    def __init__(self) -> None:
        self.builds = 0

    def build(self, task, inputs, model, key, base_url):
        self.builds += 1
        prompt = task.prompt(inputs)
        return HTTPRequest(url=f"{base_url}/chat/completions",
                           headers={"Content-Type": "application/json"},
                           body=json.dumps({"model": model, "system": prompt.system,
                                            "user": prompt.user}).encode())

    @staticmethod
    def parse(body):
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise ProviderError("malformed_response")
        return Reply(text=body["text"], input_tokens=3, output_tokens=4)

    def adapter(self) -> R.Adapter:
        return R.Adapter(kind="openai_compat", needs_key=False,
                         build=self.build, parse=self.parse)


ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string", "minLength": 1, "maxLength": 50}},
    "required": ["answer"],
}


def fake_task(name="fake_generic", *, privacy=GENERIC, role="fast",
              daily_cap=UNLIMITED, interactive=True, attempt=30, total=90,
              check=None, origin=TYPED) -> Task:
    return Task(
        name=name, privacy=privacy, role=role,
        inputs={"text": Spec("text", max=200, origin=origin)},
        output_schema=ANSWER_SCHEMA,
        build=lambda i: Prompt("Answer in JSON.", i["text"]),
        check=check, max_output_tokens=256,
        attempt_timeout_s=attempt, total_timeout_s=total,
        daily_cap=daily_cap, interactive=interactive,
    )


def make_registry(*tasks: Task) -> Registry:
    reg = Registry()
    for t in tasks or (fake_task(),):
        reg.register(t)
    return reg


def gemini_key(provider):
    return KEY if provider.kind == "gemini" else None


class RouterCase(unittest.TestCase):
    """A fresh database, the Gemini row (key from `gemini_key`), a fake
    clock, a fake send and the fake openai_compat adapter."""

    def setUp(self):
        reset_database()
        self.clock = FakeClock()
        self.compat = FakeCompat()

    def tearDown(self):
        db.close_thread_conn()

    def router(self, send, *tasks, **kw) -> R.Router:
        kw.setdefault("keys", gemini_key)
        kw.setdefault("clock", self.clock)
        kw.setdefault("adapters", {"gemini": R.GEMINI,
                                   "openai_compat": self.compat.adapter()})
        kw.setdefault("resolver", FakeDns())
        return R.Router(send=send, registry=make_registry(*tasks), **kw)

    def assertUnavailable(self, reason, fn, *a, **k) -> R.AIUnavailable:
        with self.assertRaises(R.AIUnavailable) as caught:
            fn(*a, **k)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(caught.exception.message, R.REASONS[reason])
        return caught.exception

    def assertNoOpenRows(self):
        self.assertEqual(rows("status = 'started'"), [])


# ----------------------------------------------------------- Check: in tx


class TransactionGuardTests(RouterCase):

    def test_check_ai_run_inside_db_tx_raises(self):
        send = FakeSend(gemini=[gem(answer())])
        with mock.patch.object(R, "_default", self.router(send)):
            with db.tx():
                with mock.patch.object(R.store, "providers") as providers, \
                        self.assertRaises(RuntimeError) as caught:
                    ai.run("fake_generic", text="hello")
            providers.assert_not_called()  # refused before anything else
            self.assertNotIsInstance(caught.exception, R.AIUnavailable)
            self.assertEqual(str(caught.exception),
                             "ai.run must not be called inside a db transaction")
            self.assertEqual(send.calls, [])
            self.assertEqual(rows(), [])
            # Outside the transaction the same call goes through.
            self.assertEqual(ai.run("fake_generic", text="hello").data,
                             {"answer": "ok"})

    def test_a_raw_begin_counts_as_a_transaction(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)
        c = db._conn()
        c.execute("BEGIN")
        try:
            with self.assertRaisesRegex(RuntimeError, "inside a db transaction"):
                r.run("fake_generic", {"text": "hello"})
        finally:
            c.execute("ROLLBACK")
        self.assertEqual(send.calls, [])

    def test_the_guard_runs_before_the_task_lookup_and_inputs(self):
        r = self.router(FakeSend())
        with db.tx():
            with self.assertRaisesRegex(RuntimeError, "inside a db transaction"):
                r.run("no_such_task", {"bogus": 1})


# --------------------------------------------------- Check: concurrency


class Blocker:
    """A send action that blocks until released; counts who entered."""

    def __init__(self, body) -> None:
        self.body = body
        self.release = threading.Event()
        self.cond = threading.Condition()
        self.entered = 0

    def __call__(self, request, timeouts):
        with self.cond:
            self.entered += 1
            self.cond.notify_all()
        if not self.release.wait(timeout=10):
            raise AssertionError("never released")
        return self.body

    def wait_entered(self, n: int) -> None:
        with self.cond:
            if not self.cond.wait_for(lambda: self.entered >= n, timeout=10):
                raise AssertionError(f"only {self.entered} entered")


def in_thread(fn, *a):
    out = {}

    def target():
        try:
            out["result"] = fn(*a)
        except BaseException as e:  # noqa: BLE001 - reported by the test
            out["error"] = e
        finally:
            db.close_thread_conn()
    t = threading.Thread(target=target)
    t.start()
    return t, out


class ConcurrencyTests(RouterCase):

    def test_check_fourth_concurrent_interactive_call_is_busy(self):
        # Default limits (3 in flight, 2 per hosted provider); two hosted
        # providers so that three calls can be in flight at once.
        add_provider("Other hosted", base_url=OTHER_URL)
        gem_block = Blocker(gem(answer("g")))
        other_block = Blocker(compat(answer("o")))
        send = FakeSend(gemini=[gem_block], llm_other=[other_block])
        r = self.router(send, busy_wait_s=0.3)
        threads = []
        for _ in range(2):
            threads.append(in_thread(r.run, "fake_generic", {"text": "hi"}))
        gem_block.wait_entered(2)
        # The third waits for Gemini's slots, then moves to the next provider.
        threads.append(in_thread(r.run, "fake_generic", {"text": "hi"}))
        other_block.wait_entered(1)
        self.assertEqual(len(send.calls), 3)

        started = time.monotonic()
        error = self.assertUnavailable("busy", r.run, "fake_generic", {"text": "hi"})
        waited = time.monotonic() - started
        self.assertGreaterEqual(waited, 0.25)
        self.assertLess(waited, 3)
        self.assertEqual(len(send.calls), 3)  # the fourth sent nothing
        self.assertNotIn(KEY, str(error))

        gem_block.release.set()
        other_block.release.set()
        for t, out in threads:
            t.join(timeout=10)
            self.assertNotIn("error", out)
        self.assertEqual(sorted(o["result"].data["answer"] for _, o in threads),
                         ["g", "g", "o"])
        [refusal] = rows("status = 'refused'")
        self.assertEqual((refusal["error_code"], refusal["locality"],
                          refusal["provider_id"], refusal["attempt"]),
                         ("busy", "none", None, 1))
        self.assertEqual(len(rows("status = 'ok'")), 3)
        self.assertNoOpenRows()

    def test_busy_after_two_seconds_by_default(self):
        self.assertEqual(R.BUSY_WAIT_S, 2.0)
        self.assertEqual(R.MAX_IN_FLIGHT, 3)
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)  # default busy wait
        for _ in range(R.MAX_IN_FLIGHT):  # three calls in flight
            self.assertTrue(r._global.acquire(blocking=False))
        try:
            started = time.monotonic()
            self.assertUnavailable("busy", r.run, "fake_generic", {"text": "hi"})
            waited = time.monotonic() - started
        finally:
            for _ in range(R.MAX_IN_FLIGHT):
                r._global.release()
        self.assertGreaterEqual(waited, 1.9)
        self.assertLess(waited, 4.0)
        self.assertEqual(send.calls, [])

    def test_two_per_hosted_provider(self):
        self.assertEqual(dict(R.PER_PROVIDER_IN_FLIGHT), {"private": 1, "hosted": 2})
        block = Blocker(gem(answer()))
        send = FakeSend(gemini=[block])
        r = self.router(send, busy_wait_s=0.2)
        threads = [in_thread(r.run, "fake_generic", {"text": "hi"}) for _ in range(2)]
        block.wait_entered(2)
        # The third waited for a slot without holding a row.
        self.assertEqual(len(rows("status = 'started'")), 2)
        self.assertUnavailable("busy", r.run, "fake_generic", {"text": "hi"})
        block.release.set()
        for t, out in threads:
            t.join(timeout=10)
            self.assertIn("result", out)
        self.assertEqual(len(send.calls), 2)
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("ok", None), ("ok", None), ("refused", "busy")])

    def test_one_per_private_provider(self):
        db._conn().execute("UPDATE ai_providers SET enabled = 0")
        add_provider("Home", base_url=PRIVATE_URL, address_class="private")
        block = Blocker(compat(answer()))
        send = FakeSend(**{"10": [block]})
        r = self.router(send, busy_wait_s=0.2)
        t, out = in_thread(r.run, "fake_generic", {"text": "hi"})
        block.wait_entered(1)
        self.assertUnavailable("busy", r.run, "fake_generic", {"text": "hi"})
        block.release.set()
        t.join(timeout=10)
        self.assertIn("result", out)
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(send.calls[0]["timeouts"].connect, 2.0)  # private: 2 s

    def test_background_task_waits_and_reserves_only_after_its_slot(self):
        bg = fake_task("fake_background", interactive=False)
        add_provider("Other hosted", base_url=OTHER_URL)
        gem_block = Blocker(gem(answer("g")))
        other_block = Blocker(compat(answer("o")))
        send = FakeSend(gemini=[gem_block], llm_other=[other_block])
        r = self.router(send, fake_task(), bg, busy_wait_s=0.2)
        threads = [in_thread(r.run, "fake_generic", {"text": "hi"}) for _ in range(2)]
        gem_block.wait_entered(2)
        threads.append(in_thread(r.run, "fake_generic", {"text": "hi"}))
        other_block.wait_entered(1)

        t4, out4 = in_thread(r.run, "fake_background", {"text": "later"})
        time.sleep(0.5)  # well past the interactive wait: still waiting
        self.assertTrue(t4.is_alive())
        self.assertEqual(out4, {})
        # No row for the waiting run: it reserves after taking its slot.
        self.assertEqual(len(rows("status = 'started'")), 3)
        self.assertEqual(rows("task = 'fake_background'"), [])
        gem_block.release.set()
        other_block.release.set()
        t4.join(timeout=10)
        self.assertIn("result", out4)
        for t, out in threads:
            t.join(timeout=10)
        self.assertEqual(len(rows("task = 'fake_background' AND status = 'ok'")), 1)
        self.assertEqual(rows("status = 'refused'"), [])


# ------------------------------------------------------- Check: breaker


class BreakerTests(RouterCase):

    def test_check_breaker_opens_and_half_opens_under_a_fake_clock(self):
        send = FakeSend(gemini=[ProviderError("connect_failed"), gem(answer())])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(r.available("fake_generic"),
                         R.Availability("offline", "all_failed"))
        # Open: no network attempt for 60 s.
        self.clock.advance(59.9)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "b"})
        self.assertEqual(len(send.calls), 1)
        # Half-open: the next call is the probe; it succeeds and closes.
        self.clock.advance(0.1)
        self.assertEqual(r.available("fake_generic").state, "ready")
        self.assertEqual(r.run("fake_generic", {"text": "c"}).data, {"answer": "ok"})
        self.assertEqual(len(send.calls), 2)
        self.assertEqual(r.available("fake_generic").state, "ready")
        r.run("fake_generic", {"text": "d"})
        self.assertEqual(len(send.calls), 3)
        self.assertNoOpenRows()

    def test_a_failed_probe_opens_again(self):
        send = FakeSend(gemini=[ProviderError("connect_timeout")])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.clock.advance(R.CONNECT_OPEN_S)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "probe"})
        self.assertEqual(len(send.calls), 2)
        self.clock.advance(R.CONNECT_OPEN_S - 1)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(len(send.calls), 2)

    def test_three_failures_in_a_row_open_for_five_minutes(self):
        send = FakeSend(gemini=[ProviderError("server_error")] * 4 + [gem(answer())])
        r = self.router(send)
        for i in range(2):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(r.available("fake_generic").state, "ready")  # 2 < 3
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 3)
        self.clock.advance(R.FAILURE_OPEN_S - 0.5)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 3)
        self.clock.advance(0.5)
        # The probe fails (4th server_error): open again for 5 min.
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 4)
        self.clock.advance(R.FAILURE_OPEN_S - 1)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 4)
        self.clock.advance(1)
        self.assertEqual(r.run("fake_generic", {"text": "a"}).data["answer"], "ok")

    def test_a_success_resets_the_count(self):
        send = FakeSend(gemini=[ProviderError("server_error"),
                                ProviderError("server_error"), gem(answer()),
                                ProviderError("server_error"),
                                ProviderError("server_error"), gem(answer())])
        r = self.router(send)
        for _ in range(2):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        r.run("fake_generic", {"text": "a"})
        for _ in range(2):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        r.run("fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 6)

    def test_only_one_probe_at_a_time(self):
        br = R.Breaker(self.clock)
        br.record(1, b"f", "connect")
        self.assertIsNone(br.admit(1, b"f"))
        self.clock.advance(R.CONNECT_OPEN_S)
        self.assertEqual(br.admit(1, b"f"), R.Breaker.PROBE)
        self.assertIsNone(br.admit(1, b"f"))   # another call meanwhile
        br.release(1, b"f")                     # the probe was not sent
        self.assertEqual(br.admit(1, b"f"), R.Breaker.PROBE)
        br.record(1, b"f", None)
        self.assertEqual(br.admit(1, b"f"), R.Breaker.CLOSED)

    def test_misconfigured_until_settings_change_or_test_passes(self):
        keys = {"value": KEY}
        send = FakeSend(gemini=[ProviderError("misconfigured", http_status=401),
                                ProviderError("misconfigured", http_status=401),
                                ProviderError("misconfigured", http_status=403),
                                gem(answer())])
        r = self.router(send, keys=lambda p: keys["value"])
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.clock.advance(7 * 24 * 3600)  # time alone never closes it
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(r.available("fake_generic").state, "offline")
        # A new key is a settings change.
        keys["value"] = KEY + "-new"
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 2)
        # So is any change to the row (updated_at).
        db._conn().execute(
            "UPDATE ai_providers SET updated_at = '2026-12-09T09:00:00+00:00' "
            "WHERE id = ?", (gemini_id(),))
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 3)
        # A passing manual Test resets it.
        r.reset_breaker(gemini_id())
        self.assertEqual(r.run("fake_generic", {"text": "a"}).data["answer"], "ok")
        self.assertEqual(len(send.calls), 4)

    def test_a_model_change_is_a_settings_change(self):
        send = FakeSend(gemini=[ProviderError("misconfigured", http_status=404),
                                gem(answer())])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        db._conn().execute("UPDATE ai_providers SET model_fast = 'gemini-x' "
                           "WHERE id = ?", (gemini_id(),))
        r.run("fake_generic", {"text": "a"})
        self.assertEqual(len(send.calls), 2)

    def test_unusable_but_proper_answers_do_not_open_it(self):
        send = FakeSend(gemini=[ProviderError("blocked")] * 5 + [gem("nope")] * 6
                        + [gem(answer())])
        r = self.router(send)
        for _ in range(5):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        for _ in range(3):
            self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "a"})
        self.assertEqual(r.run("fake_generic", {"text": "a"}).data["answer"], "ok")
        self.assertEqual(len(send.calls), 12)

    def test_an_invalid_output_probe_closes_the_breaker(self):
        # Review #14d, C: invalid output proves the provider alive. A
        # half-open probe that gets one closes the breaker.
        send = FakeSend(gemini=[ProviderError("connect_failed"), gem("[]"), gem("[]"),
                                gem(answer())])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.clock.advance(R.CONNECT_OPEN_S)
        [c] = r._candidates(r._get_task("fake_generic"))
        self.assertEqual(r.breaker.peek(c.id, c.fingerprint), "half_open")
        self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "probe"})
        self.assertEqual(r.breaker.peek(c.id, c.fingerprint), "closed")
        self.assertEqual(r.available("fake_generic").state, "ready")
        self.assertEqual(r.run("fake_generic", {"text": "b"}).data["answer"], "ok")
        self.assertEqual(len(send.calls), 4)

    def test_an_invalid_output_resets_the_failure_count(self):
        send = FakeSend(gemini=[ProviderError("server_error")] * 2 + [gem("[]")] * 2
                        + [ProviderError("server_error"), gem(answer())])
        r = self.router(send)
        for _ in range(2):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "a"})
        # Two failures, then an answer, then one failure: not three in a row.
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        [c] = r._candidates(r._get_task("fake_generic"))
        self.assertEqual(r.breaker.peek(c.id, c.fingerprint), "closed")
        self.assertEqual(r.run("fake_generic", {"text": "a"}).data["answer"], "ok")
        self.assertEqual(len(send.calls), 6)

    def test_each_provider_has_its_own_breaker(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[ProviderError("connect_failed")],
                        llm_other=[compat(answer("o"))])
        r = self.router(send)
        self.assertEqual(r.run("fake_generic", {"text": "a"}).provider_label,
                         "Other hosted")
        self.assertEqual(r.run("fake_generic", {"text": "a"}).provider_label,
                         "Other hosted")
        self.assertEqual(send.hosts(), ["gemini", "llm_other", "llm_other"])


# ------------------------------------------------------ Check: personal


class PersonalTests(RouterCase):

    def personal(self):
        return fake_task("fake_personal", privacy=PERSONAL, origin=HOUSEHOLD,
                         role="quality")

    def test_check_fake_personal_task_is_local_ai_required_with_zero_transport_calls(self):
        # Gemini, a hosted server and an unconfirmed private one: none may
        # serve a personal task (§3.3, point 1), so nothing is sent anywhere.
        add_provider("Hosted", base_url=OTHER_URL, priority=1)
        add_provider("Home", base_url=PRIVATE_URL, address_class="private", priority=2)
        send = FakeSend(gemini=[gem(answer())], llm_other=[compat(answer())],
                        **{"10": [compat(answer())]})
        r = self.router(send, self.personal())
        self.assertUnavailable("local_ai_required", r.run, "fake_personal",
                               {"text": "household sentinel"})
        self.assertEqual(send.calls, [])
        self.assertEqual(self.compat.builds, 0)
        [row] = rows()
        self.assertEqual(
            (row["status"], row["error_code"], row["privacy"], row["locality"],
             row["provider_id"], row["provider_kind"], row["model"]),
            ("refused", "local_ai_required", "personal", "none", None, "none", ""))
        self.assertEqual(r.available("fake_personal"),
                         R.Availability("off", "local_ai_required"))

    def test_only_a_provider_confirmed_for_its_url_serves_a_personal_task(self):
        add_provider("Hosted", base_url=OTHER_URL, priority=1)
        home = add_provider("Home", base_url=PRIVATE_URL, address_class="private",
                            confirmed=True, priority=2)
        send = FakeSend(gemini=[gem(answer())], llm_other=[compat(answer())],
                        **{"10": [compat(answer("local"))]})
        r = self.router(send, self.personal())
        self.assertEqual(r.available("fake_personal"),
                         R.Availability("ready", None, "Home"))
        result = r.run("fake_personal", {"text": "household sentinel"})
        self.assertEqual((result.data, result.privacy, result.locality),
                         ({"answer": "local"}, "personal", "local"))
        self.assertEqual(send.hosts(), ["10"])
        self.assertEqual(send.calls[0]["privacy"], PERSONAL)
        self.assertEqual([(x["privacy"], x["locality"], x["provider_id"]) for x in rows()],
                         [("personal", "local", home)])
        # A confirmation given for another URL does not hold.
        db._conn().execute("UPDATE ai_providers SET local_confirmed_url = ? WHERE id = ?",
                           ("http://10.0.0.1:9090/v1", home))
        self.assertUnavailable("local_ai_required", r.run, "fake_personal", {"text": "x"})
        self.assertEqual(send.hosts(), ["10"])


# ------------------------------------------------------- Check: retries


class RetryTests(RouterCase):

    def test_check_one_invalid_output_one_retry_then_next_provider(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[gem('{"answer": 5}'), gem("not json at all")],
                        llm_other=[compat(answer("from other"))])
        r = self.router(send)
        result = r.run("fake_generic", {"text": "hi"})
        self.assertEqual(result.data, {"answer": "from other"})
        self.assertEqual(result.provider_label, "Other hosted")
        self.assertEqual(send.hosts(), ["gemini", "gemini", "llm_other"])
        got = [(x["attempt"], x["provider_kind"], x["status"], x["error_code"])
               for x in rows()]
        self.assertEqual(got, [
            (1, "gemini", "invalid_output", "schema_wrong_type"),
            (2, "gemini", "invalid_output", "schema_no_json"),
            (3, "openai_compat", "ok", None),
        ])
        self.assertEqual(len({x["run_id"] for x in rows()}), 1)
        self.assertEqual(rows()[0]["run_id"], result.run_id)

    def test_a_retry_can_succeed_on_the_same_provider(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[gem("[]"), gem(answer("second"))])
        r = self.router(send)
        self.assertEqual(r.run("fake_generic", {"text": "hi"}).data["answer"], "second")
        self.assertEqual(send.hosts(), ["gemini", "gemini"])

    def test_only_one_retry_per_provider(self):
        send = FakeSend(gemini=[gem("[]")])
        r = self.router(send)
        self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "hi"})
        self.assertEqual(len(send.calls), 2)

    def test_adapter_invalid_output_codes_are_retried(self):
        for code in ("max_tokens", "empty_reply", "unexpected_finish"):
            with self.subTest(code):
                reset_database()
                send = FakeSend(gemini=[ProviderError(code), gem(answer())])
                r = self.router(send)
                self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "ok")
                self.assertEqual(len(send.calls), 2)
                self.assertEqual([x["status"] for x in rows()], ["invalid_output", "ok"])
                self.assertEqual(rows()[0]["error_code"], code)

    def test_check_failures_are_invalid_output(self):
        def refuse(data, inputs):
            raise CheckFailed("blank", "$.answer")
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, fake_task(check=refuse))
        self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "x"})
        self.assertEqual([x["error_code"] for x in rows()], ["check_blank"] * 2)

    def test_blocked_goes_to_the_next_provider_without_a_retry(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[ProviderError("blocked")],
                        llm_other=[compat(answer("o"))])
        r = self.router(send)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "o")
        self.assertEqual(send.hosts(), ["gemini", "llm_other"])
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("error", "blocked"), ("ok", None)])

    def test_other_failures_are_not_retried(self):
        for code in ("server_error", "rate_limited", "timeout", "redirect",
                     "malformed_response", "misconfigured", "connect_failed"):
            with self.subTest(code):
                reset_database()
                send = FakeSend(gemini=[ProviderError(code), gem(answer())])
                r = self.router(send)
                self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
                self.assertEqual(len(send.calls), 1)
                self.assertNoOpenRows()

    def test_mixed_failures_end_all_failed(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[gem("[]")], llm_other=[ProviderError("server_error")])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["gemini", "gemini", "llm_other"])


# -------------------------------------------------------- Check: budget


class BudgetTests(RouterCase):

    def hang(self, request, timeouts):
        """The provider never answers: the attempt ends at its total."""
        self.clock.advance(timeouts.total)
        raise ProviderError("timeout")

    def four_hosted(self):
        for i, name in enumerate(("b", "c", "d")):
            add_provider(name, base_url=f"https://llm-{name}.example/v1",
                         priority=20 + i)

    def test_check_total_budget_of_90_s_is_enforced_under_a_fake_clock(self):
        from ai.registry import MAX_TOTAL_TIMEOUT_S
        self.assertEqual(MAX_TOTAL_TIMEOUT_S, 90)  # Step 0 item 4: 90 s stands
        self.assertEqual(fake_task().total_timeout_s, 90)
        self.four_hosted()
        send = FakeSend(gemini=[self.hang], llm_b=[self.hang], llm_c=[self.hang],
                        llm_d=[compat(answer())])
        r = self.router(send)
        started = self.clock()
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["gemini", "llm_b", "llm_c"])  # never d
        self.assertEqual(self.clock() - started, 90)
        self.assertEqual([c["timeouts"].total for c in send.calls], [30, 30, 30])
        self.assertTrue(all(c["timeouts"].connect == 5 for c in send.calls))
        self.assertEqual([x["status"] for x in rows()], ["timeout"] * 3)

    def test_the_last_attempt_gets_only_what_is_left(self):
        self.four_hosted()
        send = FakeSend(gemini=[self.hang], llm_b=[self.hang], llm_c=[self.hang],
                        llm_d=[self.hang])
        r = self.router(send, fake_task(attempt=40, total=90))
        started = self.clock()
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual([c["timeouts"].total for c in send.calls], [40, 40, 10])
        self.assertEqual(self.clock() - started, 90)

    def test_the_budget_runs_from_the_start_of_the_run(self):
        def slow_key(provider):
            self.clock.advance(84)  # e.g. time lost before the attempt
            return KEY
        send = FakeSend(gemini=[self.hang])
        r = self.router(send, keys=slow_key)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        [call] = send.calls
        self.assertEqual(call["timeouts"].total, 6)
        self.assertEqual(call["timeouts"].connect, 5)

    def test_no_attempt_with_less_than_a_second_left(self):
        add_provider("Other hosted", base_url=OTHER_URL)

        def nearly_all(request, timeouts):
            self.clock.advance(89.5)
            raise ProviderError("server_error")
        send = FakeSend(gemini=[nearly_all], llm_other=[compat(answer())])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["gemini"])

    def test_a_retry_counts_in_the_budget(self):
        def slow_invalid(request, timeouts):
            self.clock.advance(89.5)
            return gem("[]")
        send = FakeSend(gemini=[slow_invalid])
        r = self.router(send)
        self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(len(send.calls), 1)

    def test_registered_tasks_never_exceed_90_s(self):
        from ai import registry
        for task in registry.tasks():
            self.assertLessEqual(task.total_timeout_s, 90)


# ------------------------------------------------------------- caps (note 6)


class TaskCapTests(RouterCase):

    def test_an_admitted_run_keeps_its_slot_while_it_falls_back(self):
        # daily_cap 5, four runs ok today. Run 5's first attempt fails;
        # while it moves to the next provider a new run (6) starts. Run 6
        # must be refused and run 5 must get its answer (§3.7).
        task = fake_task(daily_cap=5)
        for i in range(4):
            add_ok_run(f"done-{i}", "fake_generic")
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[ProviderError("server_error"), gem(answer("six"))],
                        llm_other=[compat(answer("five"))])
        sixth = {}
        real_build = self.compat.build

        def build_then_start_run_6(*a, **k):
            # Between run 5's failed attempt and its next reservation.
            t, out = in_thread(r.run, "fake_generic", {"text": "run 6"})
            t.join(timeout=10)
            sixth.update(out)
            return real_build(*a, **k)
        self.compat.build = build_then_start_run_6
        r = self.router(send, task)
        result = r.run("fake_generic", {"text": "run 5"})
        self.assertEqual(result.data["answer"], "five")
        self.assertIsInstance(sixth.get("error"), R.AIUnavailable)
        self.assertEqual(sixth["error"].reason, "cap_reached")
        # Run 6 sent nothing; run 5 sent twice.
        self.assertEqual(send.hosts(), ["gemini", "llm_other"])
        run5 = rows("run_id = ?", (result.run_id,))
        self.assertEqual([(x["attempt"], x["status"]) for x in run5],
                         [(1, "error"), (2, "ok")])
        self.assertEqual(rows("status = 'refused'")[0]["error_code"], "cap_reached")
        self.assertNoOpenRows()

    def test_a_reached_task_cap_ends_the_run_with_a_refusal_row(self):
        task = fake_task(daily_cap=2)
        for i in range(2):
            add_ok_run(f"done-{i}", "fake_generic")
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, task)
        self.assertUnavailable("cap_reached", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])
        [row] = rows("status = 'refused'")
        self.assertEqual((row["error_code"], row["locality"], row["attempt"]),
                         ("cap_reached", "none", 1))

    def test_refusal_rows_never_count(self):
        task = fake_task(daily_cap=1)
        add_ok_run("done", "fake_generic")
        r = self.router(FakeSend(gemini=[gem(answer())]), task)
        for _ in range(3):
            self.assertUnavailable("cap_reached", r.run, "fake_generic", {"text": "x"})
        db._conn().execute("DELETE FROM ai_calls WHERE run_id = 'done'")
        self.assertEqual(len(rows("status = 'refused'")), 3)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "ok")

    def test_a_provider_cap_moves_to_the_next_provider(self):
        db._conn().execute("UPDATE ai_providers SET daily_cap_fast = 0 WHERE id = ?",
                           (gemini_id(),))
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[gem(answer())], llm_other=[compat(answer("o"))])
        r = self.router(send)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "o")
        self.assertEqual(send.hosts(), ["llm_other"])
        self.assertEqual([x["attempt"] for x in rows()], [1])

    def test_every_provider_capped_is_cap_reached(self):
        db._conn().execute("UPDATE ai_providers SET daily_cap_fast = 0")
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)
        self.assertUnavailable("cap_reached", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])

    def test_the_failed_row_is_settled_with_the_next_reservation(self):
        # Gemini's fast cap 1: a same-provider retry after invalid output
        # is admitted, because the failed row is settled first.
        db._conn().execute("UPDATE ai_providers SET daily_cap_fast = 1 WHERE id = ?",
                           (gemini_id(),))
        send = FakeSend(gemini=[gem("[]"), gem(answer())])
        r = self.router(send)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "ok")
        self.assertEqual([x["status"] for x in rows()], ["invalid_output", "ok"])


# --------------------------------------------- reservation errors (note 9)


class ReservationErrorTests(RouterCase):

    def test_a_locked_database_is_busy_when_nothing_was_sent(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)
        with mock.patch.object(R.store, "reserve",
                               side_effect=sqlite3.OperationalError("database is locked")):
            self.assertUnavailable("busy", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])

    def test_a_locked_database_after_a_sent_attempt_is_all_failed(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[ProviderError("server_error")],
                        llm_other=[compat(answer())])
        r = self.router(send)
        real = store.reserve
        calls = {"n": 0}

        def second_locked(**kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("database is locked")
            return real(**kw)
        with mock.patch.object(R.store, "reserve", side_effect=second_locked):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["gemini"])
        # The failed row was still finished at the end of the run.
        self.assertEqual([x["status"] for x in rows()], ["error"])

    def test_a_provider_changed_after_selection_is_skipped_and_never_sent(self):
        other = add_provider("Other hosted", base_url=OTHER_URL, priority=1)
        add_provider("Third hosted", base_url="https://llm-third.example/v1",
                     priority=2)
        db._conn().execute("UPDATE ai_providers SET enabled = 0 WHERE id = ?",
                           (gemini_id(),))
        real_build = self.compat.build

        def build_and_move(task, inputs, model, key, base_url):
            if base_url == OTHER_URL:  # the owner edits the URL meanwhile
                db._conn().execute("UPDATE ai_providers SET base_url = ? "
                                   "WHERE id = ?", (OTHER_URL + "/", other))
            return real_build(task, inputs, model, key, base_url)
        self.compat.build = build_and_move
        send = FakeSend(llm_other=[compat(answer("moved"))],
                        llm_third=[compat(answer("third"))])
        r = self.router(send)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "third")
        self.assertEqual(send.hosts(), ["llm_third"])

    def test_mismatch_vanished_provider_and_check_errors_skip_the_provider(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        for error in (store.ProviderMismatch("locality"), store.ProviderGone(1),
                      sqlite3.IntegrityError("CHECK constraint failed")):
            with self.subTest(type(error).__name__):
                reset_database()
                add_provider("Other hosted", base_url=OTHER_URL)
                send = FakeSend(gemini=[gem(answer("g"))],
                                llm_other=[compat(answer("o"))])
                r = self.router(send)
                real = store.reserve

                def refuse_gemini(**kw):
                    if kw["provider_kind"] == "gemini":
                        raise error
                    return real(**kw)
                with mock.patch.object(R.store, "reserve", side_effect=refuse_gemini):
                    self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "o")
                self.assertEqual(send.hosts(), ["llm_other"])

    def test_nothing_reservable_is_all_failed(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)
        with mock.patch.object(R.store, "reserve",
                               side_effect=store.ProviderMismatch("disabled")):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])

    def test_a_key_that_cannot_be_valid_is_misconfigured_without_a_row(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, keys=lambda p: "bad key with spaces")
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])
        self.assertEqual(rows(), [])
        self.assertEqual(r.available("fake_generic").state, "offline")


# ------------------------------------------------- rows always finished (5)


class RowLifecycleTests(RouterCase):

    def test_an_exception_in_the_attempt_still_finishes_the_row(self):
        # A bug becomes all_failed (owner decision B); an interrupt
        # propagates. Either way the row is finished and the slots are
        # given back.
        for exc, expected in ((RuntimeError("bug " + UPSTREAM), R.AIUnavailable),
                              (KeyboardInterrupt(), KeyboardInterrupt),
                              (SystemExit(3), SystemExit)):
            with self.subTest(type(exc).__name__):
                reset_database()

                def boom(request, timeouts, exc=exc):
                    raise exc
                r = self.router(FakeSend(gemini=[boom]))
                with self.assertRaises(expected) as caught:
                    r.run("fake_generic", {"text": "x"})
                if expected is R.AIUnavailable:
                    self.assertEqual(caught.exception.reason, "all_failed")
                    self.assertNotIn(UPSTREAM, str(caught.exception))
                [row] = rows()
                self.assertEqual((row["status"], row["error_code"]),
                                 ("error", "internal_error"))
                self.assertEqual(r._global._value, R.MAX_IN_FLIGHT)
                self.assertEqual(
                    r._provider_slots[(gemini_id(), "hosted")]._value,
                    R.PER_PROVIDER_IN_FLIGHT["hosted"])

    def test_an_exception_after_a_failed_attempt_finishes_both_rows(self):
        add_provider("Other hosted", base_url=OTHER_URL)

        def boom(request, timeouts):
            raise ValueError("bug")
        r = self.router(FakeSend(gemini=[ProviderError("server_error")],
                                 llm_other=[boom]))
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("error", "server_error"), ("error", "internal_error")])

    def test_every_outcome_leaves_no_open_row(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        scripts = (
            dict(gemini=[gem(answer())]),
            dict(gemini=[ProviderError("server_error")], llm_other=[compat("x")]),
            dict(gemini=[gem("[]")], llm_other=[ProviderError("timeout")]),
            dict(gemini=[ProviderError("blocked")], llm_other=[compat(answer())]),
        )
        for script in scripts:
            r = self.router(FakeSend(**script))
            try:
                r.run("fake_generic", {"text": "x"})
            except R.AIUnavailable:
                pass
            self.assertNoOpenRows()

    def test_ok_rows_carry_tokens_and_duration(self):
        def slow(request, timeouts):
            self.clock.advance(1.25)
            return gem(answer())
        r = self.router(FakeSend(gemini=[slow]))
        result = r.run("fake_generic", {"text": "x"})
        [row] = rows()
        self.assertEqual((row["status"], row["input_tokens"], row["output_tokens"],
                          row["duration_ms"]), ("ok", 11, 22, 1250))
        self.assertEqual(result.duration_ms, 1250)


# ------------------------------------------------------------ results (11)


class ResultTests(RouterCase):

    def test_data_holds_only_the_declared_keys(self):
        send = FakeSend(gemini=[gem(answer("fine", secret="undeclared",
                                           nested={"x": 1}))])
        r = self.router(send)
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual(result.data, {"answer": "fine"})
        self.assertEqual(
            (result.task, result.privacy, result.provider_label,
             result.provider_kind, result.locality, result.model),
            ("fake_generic", "generic", "Gemini", "gemini", "hosted",
             "gemini-2.5-flash"))
        self.assertRegex(result.run_id, r"\A[0-9a-f]{32}\Z")
        self.assertNotIn("fine", repr(result))

    def test_data_is_what_accept_returned(self):
        calls = []

        def normalise(data, inputs):
            calls.append(data)
            return {"answer": data["answer"].upper()}
        r = self.router(FakeSend(gemini=[gem(answer("fine", extra=1))]),
                        fake_task(check=normalise))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "FINE"})
        self.assertEqual(calls, [{"answer": "fine"}])  # projected before check

    def test_real_task_translate_terms(self):
        send = FakeSend(gemini=[gem('["  \\"pollo\\" ", "riso"]')])
        r = R.Router(send=send, keys=gemini_key, clock=self.clock, resolver=FakeDns())
        result = r.run("translate_terms", {"terms": ["chicken", "rice"]})
        self.assertEqual(result.data, ["pollo", "riso"])
        [call] = send.calls
        self.assertIn("gemini-2.5-flash", call["request"].url)

    def test_real_task_recipe_generate(self):
        reply = {"name": " Pasta ", "ingredients": ["200 g pasta"],
                 "steps": ["Boil."], "servings": None, "injected": "<b>"}
        send = FakeSend(gemini=[gem(json.dumps(reply))])
        r = R.Router(send=send, keys=gemini_key, clock=self.clock, resolver=FakeDns())
        result = r.run("recipe_generate", {"request": "quick pasta"})
        self.assertEqual(result.data["name"], "Pasta")
        self.assertNotIn("injected", result.data)
        self.assertEqual(result.model, "gemini-2.5-pro")

    def test_inputs_are_checked_before_anything(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)
        for inputs in ({"text": "x" * 201}, {"text": "x", "other": "y"}, {}):
            with self.subTest(inputs=inputs):
                with self.assertRaises(InputError):
                    r.run("fake_generic", inputs)
        self.assertEqual(send.calls, [])
        self.assertEqual(rows(), [])


# ---------------------------------------------------------- error text (12)


class ErrorTextTests(RouterCase):

    def test_no_upstream_text_or_key_reaches_errors_rows_or_logs(self):
        add_provider("Other hosted", base_url=OTHER_URL)

        def upstream(request, timeouts):
            raise ProviderError("server_error", http_status=500)
        send = FakeSend(gemini=[gem(UPSTREAM), gem(json.dumps({"answer": UPSTREAM * 3}))],
                        llm_other=[upstream])
        r = self.router(send)
        with self.assertLogs("king-of-meal-prep.ai", "DEBUG") as logs:
            error = self.assertUnavailable("all_failed", r.run, "fake_generic",
                                           {"text": "prompt " + UPSTREAM})
        text = " ".join(logs.output) + str(error) + repr(error) + error.message
        for secret in (UPSTREAM, KEY, "prompt"):
            self.assertNotIn(secret, text)
        for row in rows():
            self.assertRegex(row["error_code"], r"\A[a-z][a-z0-9_]{0,39}\Z")

    def test_every_reason_has_a_fixed_sentence(self):
        self.assertEqual(set(R.REASONS), {
            "not_configured", "local_ai_required", "local_ai_offline",
            "all_failed", "invalid_output", "cap_reached", "busy", "too_long"})
        # R2.5: a length that no provider can take is not a "try again".
        self.assertNotIn("Try again", R.REASONS["too_long"])
        for reason, sentence in R.REASONS.items():
            e = R.AIUnavailable(reason)
            self.assertEqual((e.reason, e.message, str(e)), (reason, sentence, sentence))
            self.assertIsInstance(e, RuntimeError)
        from errors import UserMessage
        self.assertIsInstance(R.AIUnavailable("busy"), UserMessage)
        with self.assertRaises(ValueError):
            R.AIUnavailable("provider said: " + UPSTREAM)

    def test_a_broken_key_source_is_no_key(self):
        def broken(provider):
            raise OSError("cannot read " + KEY)
        r = self.router(FakeSend(), keys=broken)
        with self.assertLogs("king-of-meal-prep.ai.router", "WARNING") as logs:
            self.assertUnavailable("not_configured", r.run, "fake_generic", {"text": "x"})
        self.assertNotIn(KEY, " ".join(logs.output))


# ------------------------------------------------- configuration, available


class ConfigurationTests(RouterCase):

    def test_no_key_is_not_configured_without_a_row(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, keys=lambda p: None)
        self.assertUnavailable("not_configured", r.run, "fake_generic", {"text": "x"})
        self.assertEqual((send.calls, rows()), ([], []))
        self.assertEqual(r.available("fake_generic"),
                         R.Availability("off", "not_configured"))

    def test_disabled_violating_modelless_or_adapterless_providers_are_skipped(self):
        send = FakeSend(gemini=[gem(answer())])
        add_provider("No adapter", base_url=OTHER_URL)
        # A kind without an adapter: this router knows Gemini only.
        r = R.Router(send=send, keys=gemini_key, clock=self.clock, resolver=FakeDns(),
                     registry=make_registry(), adapters={"gemini": R.GEMINI})
        db._conn().execute("UPDATE ai_providers SET enabled = 0 WHERE kind = 'gemini'")
        self.assertUnavailable("not_configured", r.run, "fake_generic", {"text": "x"})
        db._conn().execute("UPDATE ai_providers SET enabled = 1, model_fast = NULL "
                           "WHERE kind = 'gemini'")
        self.assertUnavailable("not_configured", r.run, "fake_generic", {"text": "x"})
        db._conn().execute("UPDATE ai_providers SET model_fast = 'gemini-2.5-flash', "
                           "boundary_violation_at = '2026-12-09T08:00:00+00:00' "
                           "WHERE kind = 'gemini'")
        self.assertUnavailable("not_configured", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])

    def test_priority_order_and_the_sent_to_label(self):
        add_provider("First", base_url=OTHER_URL, priority=-1)
        send = FakeSend(llm_other=[compat(answer("first"))])
        r = self.router(send)
        self.assertEqual(r.available("fake_generic"),
                         R.Availability("ready", None, "First"))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "first")

    def test_only_private_candidates_offline_is_local_ai_offline(self):
        db._conn().execute("UPDATE ai_providers SET enabled = 0")
        add_provider("Home", base_url=PRIVATE_URL, address_class="private")
        send = FakeSend(**{"10": [ProviderError("connect_failed")]})
        r = self.router(send)
        self.assertUnavailable("local_ai_offline", r.run, "fake_generic", {"text": "x"})
        self.assertUnavailable("local_ai_offline", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(len(send.calls), 1)  # the second made no attempt
        self.assertEqual(r.available("fake_generic"),
                         R.Availability("offline", "local_ai_offline"))

    def test_the_default_router_has_no_key_source_until_configured(self):
        # Until configure() is called (app.py does it at start-up, R1.7):
        # no key, so not_configured, decided before any attempt. The source
        # is reset here because importing app (another test module) sets it.
        with mock.patch.object(R, "_default", None), \
                mock.patch.object(R, "_key_source", R._no_key_source), \
                mock.patch.object(R.Router, "_try_candidates") as attempts:
            router = R.default_router()
            self.assertIs(R.default_router(), router)
            self.assertIs(router._keys, R._configured_key)
            self.assertIs(R._key_source, R._no_key_source)
            self.assertIs(router._send, R._transport.send)
            self.assertIsNone(router._resolver)  # socket.getaddrinfo (R2.3)
            self.assertUnavailable("not_configured", ai.run,
                                   "recipe_generate", request="pasta")
            self.assertEqual(ai.available("translate_terms"),
                             R.Availability("off", "not_configured"))
        attempts.assert_not_called()
        self.assertEqual(rows(), [])

    def test_public_surface(self):
        self.assertIs(ai.AIResult, R.AIResult)
        self.assertIs(ai.AIUnavailable, R.AIUnavailable)
        self.assertIs(ai.Availability, R.Availability)
        with self.assertRaises(AttributeError):
            ai.no_such_name  # noqa: B018
        takes_task = Task(
            name="takes_task", privacy=GENERIC, role="fast",
            inputs={"task": Spec("text", max=20, origin=TYPED)},
            output_schema=ANSWER_SCHEMA,
            build=lambda i: Prompt("Answer in JSON.", i["task"]),
            max_output_tokens=256, attempt_timeout_s=30, total_timeout_s=90,
            daily_cap=UNLIMITED)
        r = self.router(FakeSend(gemini=[gem(answer())]), takes_task)
        # `task` is positional-only, so an input may be called "task".
        with mock.patch.object(R, "_default", r):
            self.assertEqual(ai.run("takes_task", task="x").task, "takes_task")


# ------------------------------------------- Gemini through the transport (1)


class GeminiTransportTests(RouterCase):

    def test_real_transport_with_a_mock_http_transport(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return streamed(200, gem(answer("via transport")))
        sent_with = []
        from ai import transport as T

        def spy(request, **kw):
            sent_with.append(kw)
            return T.send(request, **kw)
        r = R.Router(send=spy, keys=gemini_key, clock=self.clock, resolver=FakeDns(),
                     http_transport=httpx.MockTransport(handler),
                     registry=make_registry())
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual(result.data, {"answer": "via transport"})
        [request] = seen
        self.assertEqual(str(request.url),
                         f"{G.API_BASE}/models/gemini-2.5-flash:generateContent")
        self.assertEqual(request.headers[G.KEY_HEADER], KEY)
        [kw] = sent_with
        self.assertIs(kw["refine"], G.error_code)
        self.assertEqual(kw["timeouts"], Timeouts.for_attempt(30, connect_s=5))
        self.assertEqual(kw["privacy"], GENERIC)

    def test_a_bad_key_reply_is_refined_to_misconfigured(self):
        def handler(request):
            return streamed(400, {"error": {
                "status": "INVALID_ARGUMENT", "message": UPSTREAM,
                "details": [{"reason": "API_KEY_INVALID"}]}})
        r = R.Router(keys=gemini_key, clock=self.clock, resolver=FakeDns(),
                     http_transport=httpx.MockTransport(handler),
                     registry=make_registry())
        with self.assertLogs("king-of-meal-prep.ai", "WARNING") as logs:
            error = self.assertUnavailable("all_failed", r.run, "fake_generic",
                                           {"text": "x"})
        self.assertNotIn(UPSTREAM, str(error) + " ".join(logs.output))
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("error", "misconfigured")])
        self.assertEqual(r.breaker.peek(gemini_id(), r._candidates(
            make_registry().get("fake_generic"))[0].fingerprint), "misconfigured")


# ---------------------------------------------------- review #14, owner A/B


class ConfigureTests(RouterCase):
    """Owner decision A: the default router's keys come from configure()."""

    def setUp(self):
        super().setUp()
        patches = [mock.patch.object(R, "_default", None),
                   mock.patch.object(R, "_key_source", R._no_key_source)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_configure_makes_the_default_router_ready(self):
        self.assertEqual(ai.available("translate_terms"),
                         R.Availability("off", "not_configured"))
        ai.configure(key_source=gemini_key)
        self.assertEqual(ai.available("translate_terms"),
                         R.Availability("ready", None, "Gemini"))
        self.assertEqual(ai.available("recipe_generate").state, "ready")

    def test_a_reconfiguration_applies_to_the_next_run(self):
        keys_seen = []

        def handler(request):
            keys_seen.append(request.headers[G.KEY_HEADER])
            return streamed(200, gem('["riso"]'))
        router = R.default_router()  # exists before configure
        router._http_transport = httpx.MockTransport(handler)
        router._resolver = FakeDns()  # R2.3: no system name lookup in tests
        ai.configure(key_source=gemini_key)
        self.assertEqual(ai.run("translate_terms", terms=["rice"]).data, ["riso"])
        ai.configure(key_source=lambda p: KEY + "-second")
        ai.run("translate_terms", terms=["rice"])
        ai.configure(key_source=lambda p: None)
        self.assertUnavailable("not_configured", ai.run, "translate_terms",
                               terms=["rice"])
        self.assertEqual(keys_seen, [KEY, KEY + "-second"])
        self.assertIs(R.default_router(), router)

    def test_the_key_never_appears_in_repr_logs_rows_or_errors(self):
        def handler(request):
            return streamed(401, {"error": {"status": "UNAUTHENTICATED",
                                            "message": "bad key " + KEY}})
        R.default_router()._http_transport = httpx.MockTransport(handler)
        R.default_router()._resolver = FakeDns()
        ai.configure(key_source=gemini_key)
        with self.assertLogs("king-of-meal-prep", "DEBUG") as logs:
            error = self.assertUnavailable("all_failed", ai.run,
                                           "translate_terms", terms=["rice"])
        router = R.default_router()
        [candidate] = router._candidates(router._get_task("translate_terms"))
        text = " ".join([" ".join(logs.output), str(error), repr(error),
                         repr(candidate), repr(router), repr(router.breaker._states),
                         json.dumps(rows())])
        self.assertNotIn(KEY, text)
        self.assertEqual(rows()[0]["error_code"], "misconfigured")

    def test_configure_takes_a_callable(self):
        with self.assertRaises(TypeError):
            ai.configure(key_source=KEY)
        self.assertIs(R._key_source, R._no_key_source)


class InternalErrorTests(RouterCase):
    """Owner decision B: an unexpected exception ends the run all_failed."""

    def test_a_bug_in_a_task_check_is_all_failed(self):
        def buggy(data, inputs):
            return {"answer": {}["SENTINEL-" + UPSTREAM]}
        r = self.router(FakeSend(gemini=[gem(answer())]), fake_task(check=buggy))
        with self.assertLogs("king-of-meal-prep.ai", "DEBUG") as logs:
            error = self.assertUnavailable("all_failed", r.run, "fake_generic",
                                           {"text": "x"})
        [row] = rows()
        self.assertEqual((row["status"], row["error_code"]), ("error", "internal_error"))
        text = " ".join(logs.output) + str(error) + repr(error) + error.message
        self.assertNotIn("SENTINEL", text)
        self.assertNotIn(UPSTREAM, text)
        self.assertIn("internal error (KeyError)", " ".join(logs.output))
        self.assertIsNone(error.__cause__)
        self.assertNoOpenRows()

    def test_the_wrapped_error_carries_no_chained_exception(self):
        """Review #14b, 1: no __context__ / __cause__, so a traceback of the
        AIUnavailable shows neither the model's text nor the key."""
        def buggy(data, inputs):
            return {"answer": {}["SENTINEL-" + UPSTREAM + KEY]}
        r = self.router(FakeSend(gemini=[gem(answer())]), fake_task(check=buggy))
        with self.assertLogs("king-of-meal-prep.ai", "DEBUG") as logs:
            error = self.assertUnavailable("all_failed", r.run, "fake_generic",
                                           {"text": "x"})
        self.assertIsNone(error.__context__)
        self.assertIsNone(error.__cause__)
        trace = "".join(traceback.format_exception(error))
        self.assertIn("AIUnavailable", trace)
        self.assertNotIn("KeyError", trace)
        for secret in ("SENTINEL", UPSTREAM, KEY):
            self.assertNotIn(secret, trace)
            self.assertNotIn(secret, " ".join(logs.output))

    def test_no_unavailable_reason_carries_a_chained_exception(self):
        def check(reason, r, *patches):
            with self.subTest(reason):
                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    error = self.assertUnavailable(reason, r.run, "fake_generic",
                                                   {"text": "x"})
                self.assertIsNone(error.__context__)
                self.assertIsNone(error.__cause__)

        check("all_failed", self.router(FakeSend(gemini=[ProviderError("server_error")])))
        check("invalid_output", self.router(FakeSend(gemini=[gem("[]")])))
        check("busy", self.router(FakeSend(gemini=[gem(answer())])),
              mock.patch.object(R.store, "reserve",
                                side_effect=sqlite3.OperationalError("database is locked")))
        check("not_configured", self.router(FakeSend(), keys=lambda p: None))
        check("local_ai_required", self.router(FakeSend(), fake_task(privacy=PERSONAL)))
        add_ok_run("done-0", "fake_generic")
        check("cap_reached", self.router(FakeSend(gemini=[gem(answer())]),
                                         fake_task(daily_cap=1)))

    def test_caller_bugs_still_propagate(self):
        r = self.router(FakeSend(gemini=[gem(answer())]))
        with self.assertRaises(InputError):
            r.run("fake_generic", {"text": 5})
        from ai.registry import UnknownTask
        with self.assertRaises(UnknownTask):
            r.run("no_such_task", {})
        with db.tx():
            with self.assertRaises(RuntimeError) as caught:
                r.run("fake_generic", {"text": "x"})
        self.assertNotIsInstance(caught.exception, R.AIUnavailable)

    def test_a_store_lookup_bug_is_not_a_vanished_provider(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[gem(answer())], llm_other=[compat(answer("o"))])
        r = self.router(send)
        for bug in (KeyError("model_fast"), IndexError("tuple index"),
                    LookupError("plain")):
            with self.subTest(type(bug).__name__):
                with mock.patch.object(R.store, "reserve", side_effect=bug), \
                        self.assertLogs("king-of-meal-prep.ai.router", "ERROR"):
                    self.assertUnavailable("all_failed", r.run, "fake_generic",
                                           {"text": "x"})
        self.assertEqual(send.calls, [])  # never skipped on to the next provider

    def test_only_a_lock_error_is_busy(self):
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send)
        for message in ("database is locked", "database table is locked"):
            with mock.patch.object(R.store, "reserve",
                                   side_effect=sqlite3.OperationalError(message)):
                self.assertUnavailable("busy", r.run, "fake_generic", {"text": "x"})
        for message in ("disk I/O error", "no such table: ai_calls"):
            with mock.patch.object(R.store, "reserve",
                                   side_effect=sqlite3.OperationalError(message)), \
                    self.assertLogs("king-of-meal-prep.ai.router", "ERROR") as logs:
                self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
            self.assertIn("internal error (OperationalError)", logs.output[-1])
        self.assertEqual(send.calls, [])


# ------------------------------------------------------- review #14 fixes


class ReviewFixTests(RouterCase):

    def hang(self, request, timeouts):
        self.clock.advance(timeouts.total)
        raise ProviderError("timeout")

    def slow_reserve(self, seconds):
        real = store.reserve

        def slow(**kw):
            self.clock.advance(seconds)  # waited for SQLite's write lock
            return real(**kw)
        return mock.patch.object(R.store, "reserve", side_effect=slow)

    def test_a_slow_reservation_never_overshoots_the_budget(self):
        for i, name in enumerate(("b", "c", "d")):
            add_provider(name, base_url=f"https://llm-{name}.example/v1",
                         priority=20 + i)
        send = FakeSend(gemini=[self.hang], llm_b=[self.hang], llm_c=[self.hang],
                        llm_d=[self.hang])
        r = self.router(send)
        started = self.clock()
        with self.slow_reserve(5):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertLessEqual(self.clock() - started, 90)
        self.assertEqual([c["timeouts"].total for c in send.calls], [30, 30, 15])
        self.assertNoOpenRows()

    def test_no_budget_left_after_the_reservation_sends_nothing(self):
        def late_key(provider):
            self.clock.advance(84)
            return KEY
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, keys=late_key)
        started = self.clock()
        with self.slow_reserve(5.5):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])
        [row] = rows()
        self.assertEqual((row["status"], row["error_code"], row["duration_ms"]),
                         ("timeout", "no_budget", 5500))
        self.assertLessEqual(self.clock() - started, 90)

    def test_the_failed_row_is_settled_inside_the_next_reservation(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[ProviderError("server_error")],
                        llm_other=[compat(answer("o"))])
        r = self.router(send)
        with mock.patch.object(R.store, "reserve", wraps=store.reserve) as reserve, \
                mock.patch.object(store, "finish_outcome",
                                  wraps=store.finish_outcome) as finish_outcome:
            self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "o")
        first_row = rows()[0]["id"]
        self.assertEqual(reserve.call_count, 2)
        self.assertIsNone(reserve.call_args_list[0].kwargs["settle"])
        self.assertEqual(reserve.call_args_list[1].kwargs["settle"],
                         store.Outcome(first_row, "error", error_code="server_error",
                                       duration_ms=0))
        # finish_outcome ran once: for the final ok, not for the failed row.
        self.assertEqual(finish_outcome.call_count, 1)
        self.assertEqual(finish_outcome.call_args.args[0].status, "ok")

    def test_a_refused_next_reservation_still_finishes_the_failed_row(self):
        add_provider("Other hosted", base_url=OTHER_URL, caps=(0, None, None))
        send = FakeSend(gemini=[ProviderError("server_error")],
                        llm_other=[compat(answer())])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["gemini"])
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("error", "server_error")])
        self.assertNoOpenRows()

    def test_a_probe_admitted_but_not_sent_is_given_back(self):
        send = FakeSend(gemini=[ProviderError("connect_failed"), gem(answer())])
        r = self.router(send)
        self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "a"})
        self.clock.advance(R.CONNECT_OPEN_S)
        db._conn().execute("UPDATE ai_providers SET daily_cap_fast = 0 WHERE id = ?",
                           (gemini_id(),))
        # The probe is admitted, then the reservation is refused: not sent.
        self.assertUnavailable("cap_reached", r.run, "fake_generic", {"text": "b"})
        self.assertEqual(len(send.calls), 1)
        db._conn().execute("UPDATE ai_providers SET daily_cap_fast = NULL WHERE id = ?",
                           (gemini_id(),))
        self.assertEqual(r.run("fake_generic", {"text": "c"}).data["answer"], "ok")
        self.assertEqual(len(send.calls), 2)

    def test_a_background_task_left_without_budget_is_busy(self):
        bg = fake_task("fake_background", interactive=False)
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, bg)
        for _ in range(R.MAX_IN_FLIGHT):
            self.assertTrue(r._global.acquire(blocking=False))
        t, out = in_thread(r.run, "fake_background", {"text": "x"})
        time.sleep(0.2)
        self.clock.advance(89.5)  # it waited almost its whole budget
        r._global.release()
        t.join(timeout=10)
        for _ in range(R.MAX_IN_FLIGHT - 1):
            r._global.release()
        self.assertIsInstance(out.get("error"), R.AIUnavailable)
        self.assertEqual(out["error"].reason, "busy")
        self.assertEqual(send.calls, [])
        [row] = rows()
        self.assertEqual((row["status"], row["error_code"]), ("refused", "busy"))
        self.assertEqual(r._global._value, R.MAX_IN_FLIGHT)

    def test_tokens_of_a_refused_reply_are_recorded(self):
        for finish, code in (("MAX_TOKENS", "max_tokens"), ("OTHER", "unexpected_finish"),
                             ("SAFETY", "blocked")):
            with self.subTest(code):
                reset_database()
                r = self.router(FakeSend(gemini=[gem('{"answer": "cut', finish),
                                                 gem(answer())]))
                try:
                    r.run("fake_generic", {"text": "x"})  # retried, or not (blocked)
                except R.AIUnavailable:
                    self.assertEqual(code, "blocked")
                first = rows()[0]
                self.assertEqual((first["error_code"], first["input_tokens"],
                                  first["output_tokens"]), (code, 11, 22))
        reset_database()
        empty = {"candidates": [{"content": {"parts": []}, "finishReason": "STOP"}],
                 "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 0}}
        r = self.router(FakeSend(gemini=[empty, gem(answer())]))
        r.run("fake_generic", {"text": "x"})
        self.assertEqual((rows()[0]["error_code"], rows()[0]["input_tokens"],
                          rows()[0]["output_tokens"]), ("empty_reply", 7, 0))


class ReviewFix14bTests(RouterCase):
    """Review #14b: the budget bound (2), whitespace keys (3), a raising key
    source (4)."""

    def hang(self, request, timeouts):
        self.clock.advance(timeouts.total)
        raise ProviderError("timeout")

    def fail_at(self, offset, started_box):
        """A send that fails once the run is `offset` seconds old."""
        def action(request, timeouts):
            self.clock.now = started_box[0] + offset
            raise ProviderError("server_error")
        return action

    def slow_writes(self, seconds, log, *, locked_from=None):
        """Every row write (reserve, finish, refusal) waits `seconds` for
        SQLite's lock first; `log` gets (name, clock at its start). With
        `locked_from` = n, reservations n, n+1, ... then fail as locked."""
        stack = contextlib.ExitStack()
        for name in ("reserve", "finish_outcome", "record_refusal"):
            real = getattr(store, name)

            def slow(*a, _real=real, _name=name, **kw):
                log.append((_name, self.clock()))
                self.clock.advance(seconds)
                if (_name == "reserve" and locked_from is not None
                        and sum(n == "reserve" for n, _ in log) >= locked_from):
                    raise sqlite3.OperationalError("database is locked")
                return _real(*a, **kw)
            stack.enter_context(mock.patch.object(store, name, side_effect=slow))
        return stack

    def assertWithinBound(self, started, log):
        """The run ended by deadline + RESERVE_WAIT_S; no reservation
        started with less than RESERVE_WAIT_S + MIN_ATTEMPT_S left; at most
        one write started at or after the deadline."""
        deadline = started + fake_task().total_timeout_s
        self.assertLessEqual(self.clock(), deadline + R.RESERVE_WAIT_S)
        late = [at for name, at in log if name == "reserve"
                and deadline - at < R.RESERVE_WAIT_S + R.MIN_ATTEMPT_S]
        self.assertEqual(late, [])
        after = [name for name, at in log if at >= deadline]
        self.assertLessEqual(len(after), 1, after)

    def test_the_reservation_wait_is_the_busy_timeout(self):
        self.assertEqual(R.RESERVE_WAIT_S, 5)
        busy_ms = db._conn().execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(busy_ms, R.RESERVE_WAIT_S * 1000)

    def test_a_first_attempt_ending_at_88_9_s_reserves_nothing_more(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        started = [self.clock()]
        send = FakeSend(gemini=[self.fail_at(88.9, started)],
                        llm_other=[compat(answer())])
        r = self.router(send)
        log = []
        with self.slow_writes(0, log):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["gemini"])
        # One reservation; the failed row is finished at the end, nothing more.
        self.assertEqual([n for n, _ in log], ["reserve", "finish_outcome"])
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("error", "server_error")])
        self.assertNoOpenRows()

    def test_the_end_write_after_88_9_s_keeps_the_stated_bound(self):
        add_provider("Other hosted", base_url=OTHER_URL)
        started = [self.clock()]
        send = FakeSend(gemini=[self.fail_at(88.9, started)],
                        llm_other=[compat(answer())])
        r = self.router(send)
        log = []
        with self.slow_writes(R.RESERVE_WAIT_S, log):
            self.assertUnavailable("all_failed", r.run, "fake_generic", {"text": "x"})
        self.assertEqual([n for n, _ in log], ["reserve", "finish_outcome"])
        self.assertAlmostEqual(self.clock() - started[0], 88.9 + R.RESERVE_WAIT_S)
        self.assertWithinBound(started[0], log)

    def test_the_reserve_threshold_is_5_s_plus_one_attempt_second(self):
        for offset, reserved in ((84.0, True), (84.1, False)):
            with self.subTest(offset=offset):
                reset_database()
                add_provider("Other hosted", base_url=OTHER_URL)
                started = [self.clock()]
                send = FakeSend(gemini=[self.fail_at(offset, started)],
                                llm_other=[compat(answer("o"))])
                r = self.router(send)
                if reserved:
                    self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"],
                                     "o")
                    self.assertEqual(send.hosts(), ["gemini", "llm_other"])
                    self.assertEqual(send.calls[1]["timeouts"].total, 6)
                else:
                    self.assertUnavailable("all_failed", r.run, "fake_generic",
                                           {"text": "x"})
                    self.assertEqual(send.hosts(), ["gemini"])
                self.assertNoOpenRows()

    def test_worst_cases_with_every_write_waiting_5_s(self):
        """Each write waits the full busy timeout; the run still ends by
        deadline + RESERVE_WAIT_S with one write at most after the deadline."""
        def answer_at_the_end(request, timeouts):
            self.clock.advance(timeouts.total)
            return compat(answer("late"))

        def fail_then_cap(started):
            def action(request, timeouts):
                add_ok_run("elsewhere", "fake_generic")  # took the last slot
                return self.fail_at(84, started)(request, timeouts)
            return action

        # name -> (send actions for gemini then b, c, d; task; expected; ends)
        scenarios = {
            "every provider hangs": (
                lambda s: [self.hang] * 4, fake_task(), "all_failed", 95, None),
            "an answer in the last second": (
                lambda s: [self.fail_at(84, s), answer_at_the_end], fake_task(),
                "late", 95, None),
            "the task cap after a failure": (
                lambda s: [fail_then_cap(s), compat(answer())],
                fake_task(daily_cap=1), "cap_reached", 94, None),
            "a locked database after a failure": (
                lambda s: [self.fail_at(84, s), compat(answer())], fake_task(),
                "all_failed", 94, 2),
        }
        for name, (actions, task, expected, ends, locked_from) in scenarios.items():
            with self.subTest(name):
                reset_database()
                started = [self.clock()]
                script = actions(started)
                hosts = ["llm_b", "llm_c", "llm_d"][:len(script) - 1]
                for i, host in enumerate(hosts):
                    add_provider(host, base_url=f"https://{host.replace('_', '-')}"
                                 ".example/v1", priority=20 + i)
                send = FakeSend(gemini=[script[0]],
                                **{h: [a] for h, a in zip(hosts, script[1:])})
                r = self.router(send, task)
                log = []
                with self.slow_writes(R.RESERVE_WAIT_S, log, locked_from=locked_from):
                    if expected == "late":
                        self.assertEqual(r.run("fake_generic", {"text": "x"})
                                         .data["answer"], "late")
                    else:
                        self.assertUnavailable(expected, r.run, "fake_generic",
                                               {"text": "x"})
                self.assertEqual(self.clock() - started[0], ends)
                self.assertWithinBound(started[0], log)
                self.assertNoOpenRows()

    def test_a_background_task_left_with_under_6_s_after_its_wait_is_busy(self):
        # Enough for an attempt (5 s) but not for a reservation's worst wait
        # plus an attempt: no reservation, the run is `busy` (it was kept
        # waiting), not all_failed.
        bg = fake_task("fake_background", interactive=False)
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, bg)
        for _ in range(R.MAX_IN_FLIGHT):
            self.assertTrue(r._global.acquire(blocking=False))
        t, out = in_thread(r.run, "fake_background", {"text": "x"})
        time.sleep(0.2)
        self.clock.advance(85)
        r._global.release()
        t.join(timeout=10)
        for _ in range(R.MAX_IN_FLIGHT - 1):
            r._global.release()
        self.assertIsInstance(out.get("error"), R.AIUnavailable)
        self.assertEqual(out["error"].reason, "busy")
        self.assertEqual(send.calls, [])
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("refused", "busy")])
        self.assertEqual(r._global._value, R.MAX_IN_FLIGHT)

    def test_a_provider_slot_wait_that_eats_the_budget_reserves_nothing(self):
        # The budget is checked again after the provider slot: a background
        # run that had 90 s at the top but waited until only 5 s were left
        # for the slot reserves nothing and sends nothing.
        bg = fake_task("fake_background", interactive=False)
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, bg)
        [c] = r._candidates(bg)
        slot = r._provider_slot(c)
        for _ in range(R.PER_PROVIDER_IN_FLIGHT["hosted"]):
            self.assertTrue(slot.acquire(blocking=False))
        t, out = in_thread(r.run, "fake_background", {"text": "x"})
        time.sleep(0.2)
        self.clock.advance(85)
        slot.release()
        t.join(timeout=10)
        slot.release()
        self.assertIsInstance(out.get("error"), R.AIUnavailable)
        self.assertEqual(send.calls, [])
        self.assertEqual(rows("status != 'refused'"), [])
        self.assertEqual(r._global._value, R.MAX_IN_FLIGHT)

    def test_a_refusal_after_a_failure_settles_in_the_refusal_write(self):
        task = fake_task(daily_cap=1)
        add_provider("Other hosted", base_url=OTHER_URL)

        def fail_then_cap(request, timeouts):
            add_ok_run("elsewhere", "fake_generic")  # another run took the cap
            raise ProviderError("server_error")
        send = FakeSend(gemini=[fail_then_cap], llm_other=[compat(answer())])
        r = self.router(send, task)
        with mock.patch.object(R.store, "record_refusal",
                               wraps=store.record_refusal) as refusal, \
                mock.patch.object(R.store, "finish_outcome",
                                  wraps=store.finish_outcome) as finish_outcome:
            self.assertUnavailable("cap_reached", r.run, "fake_generic", {"text": "x"})
        first = rows("status != 'refused' AND run_id != 'elsewhere'")[0]
        refusal.assert_called_once()
        self.assertEqual(refusal.call_args.kwargs["settle"],
                         store.Outcome(first["id"], "error", error_code="server_error",
                                       duration_ms=0))
        finish_outcome.assert_not_called()
        self.assertEqual((first["status"], first["error_code"]), ("error", "server_error"))
        [refused] = rows("status = 'refused'")
        self.assertEqual((refused["error_code"], refused["attempt"]), ("cap_reached", 2))
        self.assertNoOpenRows()

    def test_a_failed_refusal_write_is_not_retried(self):
        task = fake_task(daily_cap=1)

        def fail_then_cap(request, timeouts):
            add_ok_run("elsewhere", "fake_generic")
            raise ProviderError("server_error")
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(gemini=[fail_then_cap], llm_other=[compat(answer())])
        r = self.router(send, task)
        with mock.patch.object(R.store, "record_refusal",
                               side_effect=sqlite3.OperationalError("database is locked")), \
                mock.patch.object(R.store, "finish_outcome",
                                  wraps=store.finish_outcome) as finish_outcome, \
                self.assertLogs("king-of-meal-prep.ai.router", "WARNING"):
            self.assertUnavailable("cap_reached", r.run, "fake_generic", {"text": "x"})
        finish_outcome.assert_not_called()  # one write after the end, not two
        # The failed row is left for stale closing.
        self.assertEqual([x["status"] for x in rows("run_id != 'elsewhere'")],
                         ["started"])

    def test_an_adapter_parse_raising_invalid_output_is_recorded(self):
        # Review #14c, 6: no Reply yet, so the tokens stay NULL; the attempt
        # is invalid_output (one retry), never an AttributeError.
        from ai.schema import InvalidOutput

        def parse(body):
            raise InvalidOutput("no_json")
        adapter = R.Adapter(kind="openai_compat", needs_key=False,
                            build=self.compat.build, parse=parse)
        add_provider("Other hosted", base_url=OTHER_URL)
        send = FakeSend(llm_other=[compat(answer())])
        r = self.router(send, keys=lambda p: None,
                        adapters={"gemini": R.GEMINI, "openai_compat": adapter})
        self.assertUnavailable("invalid_output", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.hosts(), ["llm_other", "llm_other"])
        self.assertEqual(
            [(x["status"], x["error_code"], x["input_tokens"], x["output_tokens"])
             for x in rows()],
            [("invalid_output", "schema_no_json", None, None)] * 2)
        self.assertNoOpenRows()

    def test_the_budget_constants_come_from_the_registry(self):
        from ai import registry
        self.assertIs(R.RESERVE_WAIT_S, registry.RESERVE_WAIT_S)
        self.assertIs(R.MIN_ATTEMPT_S, registry.MIN_ATTEMPT_S)

    # -- keys (3, 4)

    def test_a_blank_key_is_not_configured(self):
        for blank in ("", "   ", "\n", " \t\r\n "):
            with self.subTest(repr(blank)):
                send = FakeSend(gemini=[gem(answer())])
                r = self.router(send, keys=lambda p, _b=blank: _b)
                self.assertEqual(r.available("fake_generic"),
                                 R.Availability("off", "not_configured"))
                self.assertUnavailable("not_configured", r.run, "fake_generic",
                                       {"text": "x"})
                self.assertEqual(send.calls, [])
        self.assertEqual(rows(), [])

    def test_a_key_with_stray_spaces_is_sent_stripped(self):
        for padded in (KEY + "\n", " " + KEY + " ", "\t" + KEY + "\r\n"):
            with self.subTest(repr(padded)):
                send = FakeSend(gemini=[gem(answer())])
                r = self.router(send, keys=lambda p, _k=padded: _k)
                self.assertEqual(r.run("fake_generic", {"text": "x"}).data["answer"], "ok")
                [call] = send.calls
                self.assertEqual(call["request"].headers[G.KEY_HEADER], KEY)
                [c] = r._candidates(r._get_task("fake_generic"))
                self.assertEqual(c.fingerprint, R._fingerprint(c.provider, KEY))

    def test_a_raising_key_source_is_no_key(self):
        def broken(provider):
            raise RuntimeError("vault down " + KEY)
        send = FakeSend(gemini=[gem(answer())])
        r = self.router(send, keys=broken)
        with self.assertLogs("king-of-meal-prep.ai.router", "WARNING") as logs:
            self.assertEqual(r.available("fake_generic"),
                             R.Availability("off", "not_configured"))
            self.assertUnavailable("not_configured", r.run, "fake_generic", {"text": "x"})
        self.assertEqual(send.calls, [])
        text = " ".join(logs.output)
        self.assertIn(f"provider {gemini_id()}", text)
        self.assertNotIn(KEY, text)
        self.assertNotIn("vault", text)
        self.assertNotIn("RuntimeError", text)
        self.assertIn('A source that raises is treated as "no key"',
                      " ".join(R.__doc__.split()))


# ------------------------------------------- 4.3.0: the nutrition model


class NutritionModelRoutingTests(RouterCase):
    """Task.model_setting == "nutrition": a private provider's optional
    nutrition model (settings_kv, store.nutrition_model_kv_key) replaces
    its fast model for that task only, with no fallback to the fast model;
    a provider without a fast model does not serve the task; a hosted
    provider ignores a stored value."""

    def tasks(self):
        return (dataclasses.replace(fake_task("fake_nutrition"), model_setting="nutrition"),
                fake_task("fake_plain"))

    def home(self, **kw) -> int:
        db._conn().execute("UPDATE ai_providers SET enabled = 0 WHERE kind = 'gemini'")
        kw.setdefault("base_url", PRIVATE_URL)
        kw.setdefault("address_class", "private")
        return add_provider("Home", priority=1, **kw)

    @staticmethod
    def models_sent(send, host=None) -> list[str]:
        return [json.loads(c["request"].body)["model"] for c in send.calls
                if host is None or c["host"] == host]

    @staticmethod
    def row_models(task) -> list[str]:
        return [r["model"] for r in rows("task = ?", (task,))]

    def test_a_nutrition_task_uses_the_nutrition_model(self):
        pid = self.home()
        db.kv_set(store.nutrition_model_kv_key(pid), "big-model")
        self.assertEqual(store.nutrition_model_kv_key(pid),
                         f"ai_provider_{pid}_nutrition_model")
        self.assertEqual(store.provider(pid).nutrition_model, "big-model")
        send = FakeSend(**{"10": [compat(answer())]})
        r = self.router(send, *self.tasks())
        r.run("fake_nutrition", {"text": "x"})
        self.assertEqual(self.models_sent(send), ["big-model"])
        self.assertEqual(self.row_models("fake_nutrition"), ["big-model"])
        r.run("fake_plain", {"text": "x"})
        self.assertEqual(self.models_sent(send), ["big-model", "m-fast"])
        self.assertEqual(self.row_models("fake_plain"), ["m-fast"])

    def test_without_a_nutrition_model_the_fast_model(self):
        pid = self.home()
        self.assertIsNone(store.provider(pid).nutrition_model)
        send = FakeSend(**{"10": [compat(answer())]})
        r = self.router(send, *self.tasks())
        r.run("fake_nutrition", {"text": "x"})
        self.assertEqual(self.models_sent(send), ["m-fast"])
        self.assertEqual(self.row_models("fake_nutrition"), ["m-fast"])

    def test_no_fast_model_no_nutrition_task(self):
        pid = self.home(models=(None, "m-quality", None))
        db.kv_set(store.nutrition_model_kv_key(pid), "big-model")
        send = FakeSend(**{"10": [compat(answer())]})
        r = self.router(send, *self.tasks())
        self.assertUnavailable("not_configured", r.run, "fake_nutrition", {"text": "x"})
        self.assertEqual(send.calls, [])

    def test_a_hosted_provider_ignores_a_stored_nutrition_model(self):
        # Defence in depth: the store refuses the value on a hosted
        # provider; a hand-written row is still never used.
        pid = self.home(base_url=OTHER_URL, address_class="hosted")
        db.kv_set(store.nutrition_model_kv_key(pid), "big-model")
        send = FakeSend(llm_other=[compat(answer())])
        r = self.router(send, *self.tasks())
        r.run("fake_nutrition", {"text": "x"})
        self.assertEqual(send.hosts(), ["llm_other"])
        self.assertEqual(self.models_sent(send), ["m-fast"])
        self.assertEqual(self.row_models("fake_nutrition"), ["m-fast"])

    def test_a_hand_edited_value_is_ignored(self):
        pid = self.home()
        for value in ("a b", 5, ["m"]):
            with self.subTest(value=value):
                db.kv_set(store.nutrition_model_kv_key(pid), value)
                self.assertIsNone(store.provider(pid).nutrition_model)
                send = FakeSend(**{"10": [compat(answer())]})
                r = self.router(send, *self.tasks())
                r.run("fake_nutrition", {"text": "x"})
                self.assertEqual(self.models_sent(send), ["m-fast"])

    def test_no_fallback_to_the_fast_model(self):
        pid = self.home()
        db.kv_set(store.nutrition_model_kv_key(pid), "big-model")
        add_provider("Other", base_url=OTHER_URL, priority=2,
                     models=("other-fast", None, None))
        send = FakeSend(**{"10": [ProviderError("misconfigured", http_status=404)],
                           "llm_other": [compat(answer("other"))]})
        r = self.router(send, *self.tasks())
        result = r.run("fake_nutrition", {"text": "x"})
        self.assertEqual(result.data["answer"], "other")
        self.assertNotIn("m-fast", self.models_sent(send))
        self.assertEqual(set(self.models_sent(send, "10")), {"big-model"})
        self.assertEqual(self.models_sent(send, "llm_other"), ["other-fast"])
        # The only provider: the run fails, still without the fast model.
        db._conn().execute("DELETE FROM ai_providers WHERE label = 'Other'")
        send = FakeSend(**{"10": [ProviderError("misconfigured", http_status=404)]})
        r = self.router(send, *self.tasks())
        with self.assertRaises(R.AIUnavailable):
            r.run("fake_nutrition", {"text": "x"})
        self.assertEqual(set(self.models_sent(send)), {"big-model"})


class GeminiRefusalTokenTests(unittest.TestCase):
    """ai/adapters/gemini.py: a refused reply carries its token counts."""

    def test_codes_carry_tokens(self):
        usage = {"usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 9}}
        cases = {
            "blocked": {"promptFeedback": {"blockReason": "SAFETY"}},
            "max_tokens": {"candidates": [{"finishReason": "MAX_TOKENS"}]},
            "unexpected_finish": {"candidates": [{"finishReason": "OTHER"}]},
            "empty_reply": {"candidates": []},
        }
        for code, body in cases.items():
            with self.subTest(code):
                with self.assertRaises(ProviderError) as caught:
                    G.parse_response({**body, **usage})
                e = caught.exception
                self.assertEqual((e.code, e.input_tokens, e.output_tokens), (code, 5, 9))
                with self.assertRaises(ProviderError) as caught:
                    G.parse_response(body)
                self.assertEqual((caught.exception.input_tokens,
                                  caught.exception.output_tokens), (None, None))
        with self.assertRaises(ProviderError) as caught:
            G.parse_response({"candidates": "x", **usage})
        self.assertIsNone(caught.exception.input_tokens)  # malformed: none

    def test_bad_token_values_are_refused(self):
        for bad in (-1, 1.5, True, "3"):
            with self.assertRaises(ValueError):
                ProviderError("max_tokens", input_tokens=bad)


# ------------------------------------------------------------ import fence


class ImportFenceTests(unittest.TestCase):
    HOUSEHOLD = {"db", "app", "settings", "config", "recipes", "pantry",
                 "planner", "i18n", "llm", "meal_service", "receipts",
                 "data_portability", "nutrition"}
    NET = {"httpx", "socket", "ssl", "urllib", "http", "requests", "httpcore",
           "aiohttp", "asyncio", "subprocess"}

    @staticmethod
    def imports(path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    yield a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                yield node.module.split(".")[0]

    def test_router_and_package_import_no_household_module(self):
        for name in ("ai/router.py", "ai/__init__.py"):
            with self.subTest(name):
                found = set(self.imports(REPO / name))
                self.assertFalse(found & self.HOUSEHOLD)
                self.assertFalse(found & self.NET)
        # The one import from outside ai/: errors.UserMessage (§3.1).
        self.assertEqual(set(self.imports(REPO / "ai/router.py")) - {
            "__future__", "ai", "hashlib", "json", "logging", "sqlite3",
            "threading", "time", "uuid", "dataclasses", "types", "typing"},
            {"errors"})

    def test_importing_the_package_does_not_import_the_store(self):
        import subprocess
        import sys
        code = ("import sys, ai, ai.schema, ai.registry, ai.tasks; "
                "ai.configure; ai.run; ai.available; "
                "print('ai.router' in sys.modules, 'ai.store' in sys.modules, "
                "'db' in sys.modules)")
        out = subprocess.run([sys.executable, "-c", code], cwd=REPO,
                             capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.split(), ["False", "False", "False"])


if __name__ == "__main__":
    unittest.main()
