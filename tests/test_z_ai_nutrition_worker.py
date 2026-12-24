"""The AI nutrition triggers (4.2.0, Task 4): the private-only form of
ai.available, nutrition/ai_worker.py (mark_pending, kick, run_once, the
back-off and the thread), the recipe save that marks a recipe pending, and
the carry-over that keeps the provenance of a line the owner did not change
(nutrition.ai_fill.keep_provenance).

Everything is driven through ai_worker.run_once(); the tests that start the
thread stop and join it, and the module ends with no worker thread alive.
`ai.run` is FakeAI (tests/test_z_ai_nutrition_fill.py) or a real Router
whose `send` is a fake Gemini; `ai.available` is FakeAvailable or that real
Router. No provider, no network. Test data is invented (docs/PUBLIC-GIT.md).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns  # noqa: E402  (tests/_fake_dns.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest import mock  # noqa: E402

os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import config  # noqa: E402

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import ai  # noqa: E402
import app as app_module  # noqa: E402
import db  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402
from ai.adapters import ProviderError  # noqa: E402
from app import app as flask_app  # noqa: E402
from extensions import limiter  # noqa: E402
from nutrition import ai_fill, ai_worker  # noqa: E402
from nutrition import resolve  # noqa: E402

# The module, not its classes: a TestCase imported by name would run here
# a second time.
import test_z_ai_nutrition_fill as F  # noqa: E402

MARKER, VALUES, FakeAI = F.MARKER, F.VALUES, F.FakeAI
insert_line, line, lines_of = F.insert_line, F.line, F.lines_of
make_recipe, recipe = F.make_recipe, F.recipe

T0 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
REPO = Path(__file__).resolve().parents[1]
PROVENANCE = ("nutrition_source", "nutrition_confidence", "nutrition_basis",
              "nutrition_key", "nutrition_grams", "grams_estimated", "nutrition_picked")
NEW_LINE = {"nutrition_key": None, "nutrition_grams": None, "grams_estimated": 0,
            "nutrition_picked": 0}
KEY = "AIzaTEST-worker-key-0123456789"  # fake fixture  gitleaks:allow
# What maybeOpenEdit (static/js/recipes.js) keeps of a GET line.
FORM_FIELDS = ("quantity", "unit", "display_name", "ingredient_key", "kcal", "protein_g",
               "carbs_g", "fat_g", "fiber_g", "nutrition_source",
               "nutrition_confidence", "nutrition_basis")


def tearDownModule():
    alive = [t for t in threading.enumerate() if t.name == ai_worker.THREAD_NAME]
    for thread in alive:  # do not leave it running for the next module
        ai_worker.stop()
    assert not alive, "a test left the AI nutrition worker thread running"


class FakeAvailable:
    """ai.available's signature: ready for a hosted provider (`hosted`)
    only when allow_hosted is True, for a private one (`private`) always."""

    def __init__(self, *, hosted=False, private=False):
        self.hosted, self.private = hosted, private
        self.calls: list[tuple[str, object]] = []

    def __call__(self, task, *, allow_hosted=True):
        self.calls.append((task, allow_hosted))
        ready = self.private or (allow_hosted is True and self.hosted)
        return R.Availability("ready" if ready else "off",
                              None if ready else "not_configured")


class Recorder:
    """A stand-in for ai_fill.fill_recipe: records (rid, allow_hosted,
    force) and does what `result` says: "done" clears the marker."""

    def __init__(self, result="done", *, raise_for=()):
        self.result = result
        self.raise_for = set(raise_for)
        self.calls: list[tuple[int, object, bool]] = []

    def __call__(self, rid, *, allow_hosted, force=False):
        self.calls.append((rid, allow_hosted, force))
        if rid in self.raise_for:
            raise RuntimeError("zorblax paste 200 g")  # recipe content: never logged
        if self.result == "done":
            db._conn().execute(
                "UPDATE recipes SET nutrition_ai_pending_at = NULL WHERE id = ?", (rid,))
        return self.result

    def ids(self):
        return [c[0] for c in self.calls]


class WorkerCase(F.FillCase):
    """A clean worker state, a fixed clock (self.now) and no thread."""

    def setUp(self):
        super().setUp()
        db.mark_setup_completed()
        ai_worker.reset()
        self.addCleanup(ai_worker.reset)
        self.now = T0
        # One clock for the worker and the fill pass (which records
        # attempted_at): a back-off driven through the real fill_recipe
        # is measured on the same time line.
        for patcher in (mock.patch.object(ai_worker, "_clock", lambda: self.now),
                        mock.patch.object(ai_fill, "_now", lambda: self.now.isoformat())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def available(self, **kw) -> FakeAvailable:
        fake = FakeAvailable(**kw)
        patcher = mock.patch.object(ai, "available", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def recorder(self, *args, **kw) -> Recorder:
        rec = Recorder(*args, **kw)
        patcher = mock.patch.object(ai_fill, "fill_recipe", rec)
        patcher.start()
        self.addCleanup(patcher.stop)
        return rec

    def set_row(self, rid, **cols):
        db._conn().execute(
            f"UPDATE recipes SET {', '.join(k + ' = ?' for k in cols)} WHERE id = ?",
            (*cols.values(), rid))


# ------------------------------------------------- 1. ai.available, private only


class AvailablePrivateOnlyTests(unittest.TestCase):
    """Router.available(task, allow_hosted=...) filters as the run does
    (the router set-up of test_z_ai_nutrition_fill.AllowHostedTests)."""

    setUp = F.AllowHostedTests.setUp
    tearDown = F.AllowHostedTests.tearDown
    send = F.AllowHostedTests.send
    router = F.AllowHostedTests.router
    add_private = F.AllowHostedTests.add_private
    add_compat = staticmethod(F.AllowHostedTests.add_compat)

    def test_only_hosted_is_ready_by_default_and_off_without_hosted(self):
        r = self.router()
        self.assertEqual(r.available("fake_generic").state, "ready")
        for value in (False, None, 0, "false", 1, "true", ""):
            with self.subTest(value=value):
                got = r.available("fake_generic", allow_hosted=value)
                self.assertEqual((got.state, got.reason), ("off", "not_configured"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.dns.calls, [])

    def test_a_private_provider_is_ready_both_ways(self):
        self.add_private(priority=60)  # after Gemini in the owner's order
        r = self.router()
        self.assertEqual(r.available("fake_generic").provider_label, "Gemini")
        got = r.available("fake_generic", allow_hosted=False)
        self.assertEqual((got.state, got.provider_label), ("ready", "Home server"))
        self.assertEqual(self.sent, [])

    def test_the_module_functions_take_the_option(self):
        r = self.router()
        with mock.patch.object(R, "_default", r):
            self.assertEqual(ai.available("fake_generic").state, "ready")
            self.assertEqual(ai.available("fake_generic", allow_hosted=False).state, "off")
            self.assertEqual(R.available("fake_generic", allow_hosted=False).state, "off")


# ---------------------------------------------------------- 2. the back-off


class BackoffTests(unittest.TestCase):

    def test_schedule_and_cap(self):
        expected = {1: 60, 2: 120, 3: 240, 4: 480, 5: 960, 6: 1920, 7: 3840,
                    8: 7680, 9: 15360, 10: 21600, 11: 21600, 7353: 21600,
                    10 ** 30: 21600}
        for attempts, seconds in expected.items():
            with self.subTest(attempts=attempts):
                self.assertEqual(ai_worker.backoff_seconds(attempts), seconds)
        self.assertEqual(ai_worker.BACKOFF_CAP_S, 6 * 3600)
        self.assertEqual((ai_worker.BACKOFF_BASE_S, ai_worker.RETRY_WAIT_S,
                          ai_worker.IDLE_WAIT_S), (60, 60, 300))

    def test_due_exactly_at_the_bound(self):
        for attempts, seconds in ((1, 60), (2, 120), (3, 240), (40, 21600)):
            last = T0 - timedelta(seconds=seconds)
            with self.subTest(attempts=attempts):
                self.assertTrue(ai_worker.is_due(attempts, last.isoformat(), T0))
                self.assertFalse(ai_worker.is_due(
                    attempts, (last + timedelta(microseconds=1)).isoformat(), T0))

    def test_due_without_an_attempt(self):
        self.assertTrue(ai_worker.is_due(0, T0.isoformat(), T0))
        self.assertTrue(ai_worker.is_due(None, None, T0))
        self.assertTrue(ai_worker.is_due(3, None, T0))

    def test_backoff_survives_canary_values(self):
        # attempts 7353 (and larger) and timestamps that are not ISO text:
        # nothing raises; an unparseable time is "no previous attempt".
        for attempts in (7353, 10 ** 18, 2 ** 63 - 1, -5, "7353", "abc", 1.5e300):
            for attempted in ("zq-canary-text", "", "2026-13-45T99:99", 42, None,
                              (T0 - timedelta(seconds=1)).isoformat()):
                with self.subTest(attempts=attempts, attempted=attempted):
                    ai_worker.is_due(attempts, attempted, T0)
        self.assertTrue(ai_worker.is_due(7353, "zq-canary-text", T0))
        self.assertFalse(ai_worker.is_due(7353, (T0 - timedelta(hours=5)).isoformat(), T0))
        self.assertTrue(ai_worker.is_due(7353, (T0 - timedelta(hours=6)).isoformat(), T0))

    def test_bool_and_infinite_attempts(self):
        # True is not one attempt; an infinite count stays capped (never
        # "always due").
        self.assertEqual(ai_worker.backoff_seconds(True), 0)
        self.assertEqual(ai_worker.backoff_seconds(False), 0)
        recent = (T0 - timedelta(seconds=1)).isoformat()
        self.assertTrue(ai_worker.is_due(True, recent, T0))
        self.assertEqual(ai_worker.backoff_seconds(float("inf")), 21600)
        self.assertFalse(ai_worker.is_due(float("inf"), (T0 - timedelta(hours=1)).isoformat(),
                                          T0))
        self.assertEqual(ai_worker.backoff_seconds(float("-inf")), 0)
        self.assertEqual(ai_worker.backoff_seconds(float("nan")), 0)

    def test_naive_and_future_times(self):
        naive = (T0 - timedelta(seconds=60)).replace(tzinfo=None).isoformat()
        self.assertTrue(ai_worker.is_due(1, naive, T0))  # read as UTC
        # A time ahead of the clock (the clock went back) does not hold a
        # recipe back for that long.
        self.assertTrue(ai_worker.is_due(1, (T0 + timedelta(days=400)).isoformat(), T0))


# ------------------------------------------------------- 2. the worker queue


class WorkerTests(WorkerCase):

    def test_worker_processes_oldest_first_one_at_a_time(self):
        self.available(private=True)
        newest = make_recipe([line("zorblax paste", 100.0, "g")],
                             pending="2026-12-22T12:00:00+00:00")
        oldest = make_recipe([line("zorblax paste", 100.0, "g")],
                             pending="2026-12-22T09:00:00+00:00")
        middle = make_recipe([line("zorblax paste", 100.0, "g")],
                             pending="2026-12-22T10:00:00+00:00")
        fake = FakeAI(normalize={"100 g zorblax paste": ("zorblax paste", 100.0, False)})
        with mock.patch.object(ai, "run", fake):
            done = []
            for _ in range(3):
                before = len(fake.calls)
                self.assertEqual(ai_worker.run_once(), "done")
                # one recipe per call: one normalize and one estimate call
                self.assertEqual(len(fake.calls) - before, 2)
                done.append([rid for rid in (oldest, middle, newest)
                             if recipe(rid)["nutrition_ai_pending_at"] is None])
            self.assertIsNone(ai_worker.run_once())
        self.assertEqual(done, [[oldest], [oldest, middle], [oldest, middle, newest]])
        self.assertEqual({c[2] for c in fake.calls}, {False})  # never hosted
        self.assertNotIn(True, fake.in_tx)

    def test_order_by_attempts_then_pending_then_id(self):
        self.available(private=True)
        rec = self.recorder()
        long_ago = (T0 - timedelta(days=2)).isoformat()
        a = make_recipe(pending="2026-12-22T09:00:00+00:00")
        b = make_recipe(pending="2026-12-22T08:00:00+00:00")
        c = make_recipe(pending="2026-12-22T08:00:00+00:00")
        d = make_recipe(pending="2026-12-22T07:00:00+00:00")
        self.set_row(d, nutrition_ai_attempts=2, nutrition_ai_attempted_at=long_ago)
        e = make_recipe(pending="2026-12-22T06:00:00+00:00")
        self.set_row(e, nutrition_ai_attempts=1, nutrition_ai_attempted_at=long_ago)
        while ai_worker.run_once() is not None:
            pass
        self.assertEqual(rec.ids(), [b, c, a, e, d])
        self.assertEqual({c[1] for c in rec.calls}, {False})

    def test_a_recipe_not_due_is_skipped(self):
        self.available(private=True)
        rec = self.recorder()
        waiting = make_recipe(pending="2026-12-22T06:00:00+00:00")
        self.set_row(waiting, nutrition_ai_attempts=3,
                     nutrition_ai_attempted_at=(T0 - timedelta(seconds=239)).isoformat())
        due = make_recipe(pending="2026-12-22T09:00:00+00:00")
        self.set_row(due, nutrition_ai_attempts=3,
                     nutrition_ai_attempted_at=(T0 - timedelta(seconds=240)).isoformat())
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertIsNone(ai_worker.run_once())
        self.assertEqual(rec.ids(), [due])
        self.now = T0 + timedelta(seconds=1)
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.ids(), [due, waiting])

    def test_archived_and_not_pending_recipes_are_skipped(self):
        self.available(private=True)
        rec = self.recorder()
        archived = make_recipe()
        self.set_row(archived, archived_at="2026-12-20T10:00:00+00:00")
        make_recipe(pending=None)
        self.assertIsNone(ai_worker.run_once())
        self.assertEqual(rec.calls, [])
        live = make_recipe()
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.ids(), [live])

    def test_backoff_survives_canary_values(self):
        # The canary's values in the database: attempts 7353 and timestamps
        # that are not ISO text. run_once neither raises nor skips it.
        self.available(private=True)
        rec = self.recorder()
        rid = make_recipe(pending="zq-canary-pending-text")
        self.set_row(rid, nutrition_ai_attempts=7353,
                     nutrition_ai_attempted_at="zq-canary-attempted-text")
        held = make_recipe(pending="zq-canary-pending-text")
        self.set_row(held, nutrition_ai_attempts=10 ** 18,
                     nutrition_ai_attempted_at=(T0 - timedelta(hours=1)).isoformat())
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertIsNone(ai_worker.run_once())
        self.assertEqual(rec.ids(), [rid])

    def test_attempts_not_counted_when_only_a_hosted_provider_exists(self):
        avail = self.available(hosted=True)
        rid = make_recipe([line("zorblax paste", 100.0, "g")])
        fake = FakeAI()
        with mock.patch.object(ai, "run", fake):
            for _ in range(25):
                self.assertIsNone(ai_worker.run_once())
        self.assertEqual(fake.calls, [])
        row = recipe(rid)
        self.assertEqual((row["nutrition_ai_attempts"], row["nutrition_ai_attempted_at"],
                          row["nutrition_ai_error"], row["nutrition_ai_pending_at"]),
                         (0, None, None, MARKER))
        self.assertIn(("ingredient_normalize", False), avail.calls)

    def test_a_kicked_recipe_goes_first_and_its_hosted_permission_is_consumed(self):
        self.available(hosted=True, private=True)
        rec = self.recorder("pending")
        older = make_recipe(pending="2026-12-01T09:00:00+00:00")
        kicked = make_recipe(pending="2026-12-22T09:00:00+00:00")
        ai_worker.kick(kicked)
        self.assertEqual(ai_worker.run_once(), "pending")
        self.assertEqual(rec.calls, [(kicked, True, False)])
        # The recorder counts no attempt: both stay due; the kicked one is
        # now an ordinary pending recipe, tried without a hosted provider.
        ai_worker.run_once()
        ai_worker.run_once()
        self.assertEqual(rec.calls[1:], [(older, False, False), (older, False, False)])
        self.set_row(older, nutrition_ai_pending_at=None)
        ai_worker.run_once()
        self.assertEqual(rec.calls[-1], (kicked, False, False))

    def test_kicks_are_first_in_first_out(self):
        self.available(hosted=True)
        rec = self.recorder()
        first, second = make_recipe(), make_recipe()
        ai_worker.kick(second)
        ai_worker.kick(first)
        ai_worker.kick(second)  # already waiting: keeps its place
        ai_worker.kick()  # no recipe: only a wake-up
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertIsNone(ai_worker.run_once())
        self.assertEqual(rec.calls, [(second, True, False), (first, True, False)])

    def test_a_kick_with_ai_not_ready_is_dropped_and_counts_nothing(self):
        avail = self.available()
        rec = self.recorder()
        rid = make_recipe()
        ai_worker.kick(rid)
        self.assertIsNone(ai_worker.run_once())
        self.assertEqual(rec.calls, [])
        self.assertEqual(recipe(rid)["nutrition_ai_attempts"], 0)
        # It stays pending for the normal loop, which never uses hosted.
        avail.hosted = avail.private = True
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, False, False)])

    def test_force_is_consumed_by_one_pass(self):
        self.available(private=True)
        rec = self.recorder()
        rid = make_recipe(pending=None)
        ai_worker.mark_pending(rid, force=True)
        self.assertEqual(ai_worker.run_once(), "done")
        ai_worker.mark_pending(rid)
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, False, True), (rid, False, False)])
        # force with a kick: the kicked pass takes both
        ai_worker.mark_pending(rid, force=True)
        ai_worker.kick(rid)
        ai_worker.run_once()
        self.assertEqual(rec.calls[-1], (rid, True, True))
        # a missing recipe does not remember a force: a recipe that gets
        # that id later runs without it
        ai_worker.mark_pending(9999, force=True)
        db._conn().execute(
            "INSERT INTO recipes (id, name, source, servings, created_at, "
            "nutrition_ai_pending_at) VALUES (9999, 'Later', 'manual', 1, ?, ?)",
            ("2026-12-01T09:00:00+00:00", MARKER))
        ai_worker.run_once()
        self.assertEqual(rec.calls[-1], (9999, False, False))

    def test_an_exception_records_an_attempt_and_the_next_call_moves_on(self):
        self.available(private=True)
        first = make_recipe(pending="2026-12-22T08:00:00+00:00")
        second = make_recipe(pending="2026-12-22T09:00:00+00:00")
        rec = self.recorder(raise_for={first})
        with self.assertLogs("king-of-meal-prep.nutrition.ai_worker", "ERROR") as logs:
            self.assertEqual(ai_worker.run_once(), "pending")
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("zorblax", "\n".join(logs.output))
        row = recipe(first)
        self.assertEqual((row["nutrition_ai_attempts"], row["nutrition_ai_attempted_at"],
                          row["nutrition_ai_error"], row["nutrition_ai_pending_at"]),
                         (1, T0.isoformat(), "unavailable", "2026-12-22T08:00:00+00:00"))
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.ids(), [first, second])
        self.assertIsNone(ai_worker.run_once())  # first waits for its back-off
        self.now = T0 + timedelta(seconds=60)
        self.assertEqual(ai_worker.run_once(), "pending")
        self.assertEqual(recipe(first)["nutrition_ai_attempts"], 2)

    def test_an_exception_in_a_kicked_pass_drops_the_hosted_permission(self):
        self.available(hosted=True, private=True)
        rid = make_recipe()
        rec = self.recorder(raise_for={rid})
        ai_worker.kick(rid)
        with self.assertLogs("king-of-meal-prep.nutrition.ai_worker", "ERROR"):
            self.assertEqual(ai_worker.run_once(), "pending")
        self.now = T0 + timedelta(seconds=60)
        with self.assertLogs("king-of-meal-prep.nutrition.ai_worker", "ERROR"):
            ai_worker.run_once()
        self.assertEqual(rec.calls, [(rid, True, False), (rid, False, False)])
        self.assertEqual(recipe(rid)["nutrition_ai_attempts"], 2)

    def test_force_is_consumed_by_a_kicked_pass_too(self):
        self.available(hosted=True, private=True)
        rec = self.recorder()
        rid = make_recipe(pending=None)
        ai_worker.mark_pending(rid, force=True)
        ai_worker.kick(rid)
        self.assertEqual(ai_worker.run_once(), "done")
        ai_worker.mark_pending(rid)
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, True, True), (rid, False, False)])

    def test_a_kick_survives_available_raising(self):
        self.available(hosted=True)
        rec = self.recorder()
        rid = make_recipe()
        later = make_recipe()
        ai_worker.kick(rid)
        ai_worker.kick(later)

        def down_for_the_kicked_check(task, *, allow_hosted=True):
            # Only the kicked check raises: the error cannot come from the
            # normal loop's own check.
            if allow_hosted is True:
                raise RuntimeError("down")
            return R.Availability("off", "not_configured")

        with mock.patch.object(ai, "available", down_for_the_kicked_check):
            with self.assertRaises(RuntimeError):
                ai_worker.run_once()
        # Back where it was: still ahead of the recipe kicked after it.
        self.assertEqual(list(ai_worker._front), [rid, later])
        self.assertEqual(rec.calls, [])
        # The next calls run them as kicked passes (hosted allowed), in order.
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, True, False), (later, True, False)])

    def test_a_kicked_recipe_without_a_marker_is_marked_first(self):
        # mark_pending failed during the save: the kicked pass marks it, so
        # a pass that ends "pending" leaves it pending and counted, and the
        # normal loop retries it.
        self.available(hosted=True, private=True)
        rid = make_recipe([line("zorblax paste", 100.0, "g")], pending=None)
        fake = FakeAI(fail={1: "busy", 2: "busy"})
        ai_worker.kick(rid)
        with mock.patch.object(ai, "run", fake):
            self.assertEqual(ai_worker.run_once(), "pending")
            row = recipe(rid)
            self.assertEqual((row["nutrition_ai_pending_at"], row["nutrition_ai_attempts"],
                              row["nutrition_ai_error"]),
                             (T0.isoformat(), 1, "unavailable"))
            self.now = T0 + timedelta(seconds=60)
            self.assertEqual(ai_worker.run_once(), "pending")
        self.assertEqual([c[2] for c in fake.calls], [True, False])
        # The worker's own marking asks for no forced pass.
        rec = self.recorder()
        unforced = make_recipe(pending=None)
        ai_worker.kick(unforced)
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(unforced, True, False)])
        self.assertEqual(ai_worker._force, set())
        # A recipe that is not kicked is never marked by the worker.
        other = make_recipe(pending=None)
        with mock.patch.object(ai, "run", FakeAI()):
            ai_worker.run_once()
        self.assertIsNone(recipe(other)["nutrition_ai_pending_at"])

    def test_a_kick_survives_the_workers_marking_failing(self):
        # The save's mark_pending failed and the worker's fails too: the
        # kick and its permission wait at the front for the next round.
        self.available(hosted=True)
        rec = self.recorder()
        rid = make_recipe(pending=None)
        later = make_recipe()
        ai_worker.kick(rid)
        ai_worker.kick(later)
        with mock.patch.object(ai_worker, "mark_pending",
                               side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                ai_worker.run_once()
        self.assertEqual(list(ai_worker._front), [rid, later])
        self.assertEqual(rec.calls, [])
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, True, False)])

    def test_backoff_through_the_real_fill_pass(self):
        self.available(private=True)
        rid = make_recipe([line("zorblax paste", 100.0, "g")])
        fake = FakeAI(fail={1: "busy", 2: "busy", 3: "busy"})
        with mock.patch.object(ai, "run", fake):
            self.assertEqual(ai_worker.run_once(), "pending")
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(recipe(rid)["nutrition_ai_attempted_at"], T0.isoformat())
            self.now = T0 + timedelta(seconds=59)
            self.assertIsNone(ai_worker.run_once())
            self.assertEqual(len(fake.calls), 1)
            self.now = T0 + timedelta(seconds=60)
            self.assertEqual(ai_worker.run_once(), "pending")
            self.assertEqual(len(fake.calls), 2)
            self.now = T0 + timedelta(seconds=60 + 119)  # attempt 2: 120 s
            self.assertIsNone(ai_worker.run_once())
            self.assertEqual(len(fake.calls), 2)

    def test_mark_pending_resets_the_counters(self):
        rid = make_recipe(pending=None)
        self.set_row(rid, nutrition_ai_attempts=5, nutrition_ai_error="invalid_answer",
                     nutrition_ai_attempted_at="2026-12-22T10:00:00+00:00",
                     nutrition_ai_done_at="2026-12-21T10:00:00+00:00")
        ai_worker.mark_pending(rid)
        row = recipe(rid)
        self.assertEqual((row["nutrition_ai_pending_at"], row["nutrition_ai_attempts"],
                          row["nutrition_ai_attempted_at"], row["nutrition_ai_error"],
                          row["nutrition_ai_done_at"]),
                         (T0.isoformat(), 0, None, None, "2026-12-21T10:00:00+00:00"))
        before = [dict(r) for r in db._conn().execute("SELECT * FROM recipes")]
        ai_worker.mark_pending(9999)  # a missing recipe: nothing happens
        self.assertEqual([dict(r) for r in db._conn().execute("SELECT * FROM recipes")],
                         before)

    def test_kick_never_raises(self):
        with mock.patch.object(ai_worker, "_wake", None):  # anything breaking inside
            ai_worker.kick(1)
            ai_worker.kick()


# -------------------------------------------------------------- the thread


class FakeEvent:
    """Records wait timeouts; after `limit` waits it asks the loop to stop."""

    def __init__(self, limit):
        self.limit = limit
        self.waits: list[float] = []

    def set(self):
        pass

    def clear(self):
        pass

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if len(self.waits) >= self.limit:
            ai_worker._stop.set()
        return False


class ThreadTests(unittest.TestCase):

    def setUp(self):
        ai_worker.reset()
        self.addCleanup(ai_worker.reset)
        self.addCleanup(ai_worker.stop)

    def test_start_is_idempotent_and_the_loop_wakes_on_kick(self):
        calls = []
        ran = threading.Event()

        def run_once():
            calls.append(time.monotonic())
            ran.set()
            return None  # idle: the next wait is IDLE_WAIT_S (300 s)
        closed = []
        with mock.patch.object(ai_worker, "run_once", run_once), \
                mock.patch.object(ai_worker.db, "close_thread_conn",
                                  lambda: closed.append("db")), \
                mock.patch.object(ai_worker.resolve, "close_thread_conn",
                                  lambda: closed.append("nutrition")):
            with self.assertLogs("king-of-meal-prep.nutrition.ai_worker", "INFO") as logs:
                ai_worker.start()
            self.assertEqual(logs.output, ["INFO:king-of-meal-prep.nutrition.ai_worker:"
                                           "ai nutrition: worker started"])
            with self.assertNoLogs("king-of-meal-prep.nutrition.ai_worker", "INFO"):
                ai_worker.start()  # already running: nothing new
            self.assertTrue(ran.wait(5))
            named = [t for t in threading.enumerate() if t.name == ai_worker.THREAD_NAME]
            self.assertEqual(len(named), 1)
            self.assertTrue(named[0].daemon)
            ran.clear()
            ai_worker.kick(7)
            self.assertTrue(ran.wait(5), "a kick did not wake the idle loop")
            self.assertEqual(len(calls), 2)
            ai_worker.stop()
            named[0].join(5)
            self.assertFalse(named[0].is_alive())
        self.assertEqual(sorted(closed), ["db", "nutrition"])
        self.assertFalse([t for t in threading.enumerate()
                          if t.name == ai_worker.THREAD_NAME])

    def test_the_waits_follow_the_result(self):
        results = iter(["done", "nothing_to_do", "pending", "stale", None, "done", None])
        event = FakeEvent(limit=4)
        with mock.patch.object(ai_worker, "run_once", lambda: next(results)), \
                mock.patch.object(ai_worker, "_wake", event):
            ai_worker._loop()
        self.assertEqual(event.waits, [60, 60, 300, 300])

    def test_an_exception_escaping_run_once_does_not_end_the_loop(self):
        results = iter([RuntimeError("boom"), "done", None])

        def run_once():
            value = next(results)
            if isinstance(value, Exception):
                raise value
            return value
        event = FakeEvent(limit=2)
        with mock.patch.object(ai_worker, "run_once", run_once), \
                mock.patch.object(ai_worker, "_wake", event), \
                self.assertLogs("king-of-meal-prep.nutrition.ai_worker", "ERROR"):
            ai_worker._loop()
        self.assertEqual(event.waits, [60, 300])

    def test_start_after_stop_runs_again(self):
        ran = threading.Event()

        def run_once():
            ran.set()
            return None
        with mock.patch.object(ai_worker, "run_once", run_once):
            ai_worker.start()
            self.assertTrue(ran.wait(5))
            ai_worker.stop()
            self.assertFalse([t for t in threading.enumerate()
                              if t.name == ai_worker.THREAD_NAME])
            ran.clear()
            ai_worker.start()
            ai_worker.kick(3)
            self.assertTrue(ran.wait(5), "a start after stop left no live loop")
            ai_worker.stop()

    def test_a_kick_during_a_pass_cuts_the_next_wait(self):
        calls = []

        def run_once():
            calls.append(time.monotonic())
            if len(calls) == 1:
                ai_worker.kick(5)  # a save while this pass runs
                return "pending"
            ai_worker._stop.set()
            return "done"
        with mock.patch.object(ai_worker, "run_once", run_once), \
                mock.patch.object(ai_worker, "RETRY_WAIT_S", 5):
            ai_worker._loop()
        self.assertEqual(len(calls), 2)
        self.assertLess(calls[1] - calls[0], 2, "the kick did not cut the wait")

    def test_importing_the_app_starts_no_thread(self):
        # In a fresh interpreter: independent of what earlier tests started
        # and stopped in this one.
        code = ("import threading, app\n"
                "from nutrition import ai_worker\n"
                "alive = [t.name for t in threading.enumerate()\n"
                "         if t.name == ai_worker.THREAD_NAME]\n"
                "assert not alive, alive\n"
                "print('no worker thread')\n")
        done = subprocess.run([sys.executable, "-c", code], cwd=str(REPO),
                              env=dict(os.environ), capture_output=True, text=True,
                              timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn("no worker thread", done.stdout)

    def test_gunicorn_hooks_start_and_stop_the_worker(self):
        import runpy
        conf = runpy.run_path(str(Path(__file__).resolve().parents[1] / "gunicorn.conf.py"))
        with mock.patch.object(ai_worker, "start") as start, \
                mock.patch.object(ai_worker, "stop") as stop:
            conf["post_worker_init"](mock.Mock())
            conf["worker_exit"](mock.Mock(), mock.Mock())
        start.assert_called_once_with()
        stop.assert_called_once_with()


# ---------------------------------------------------------- 3. the routes


def pick_answer(user: str) -> list[dict]:
    """A valid nutrition_pick reply: entry 0 (none) for each "Food i:"
    block of the user text (as tests/test_z_ai_boundary.py picked)."""
    count = sum(1 for text in user.split("\n") if re.match(r"Food \d+: ", text))
    return [{"food": i, "entry": 0} for i in range(1, count + 1)]


class GeminiSend:
    """A Router `send` standing in for Gemini: valid answers for the three
    nutrition tasks (as tests/test_z_ai_boundary.py HostedGemini)."""

    def __init__(self):
        self.sent: list[str] = []

    def __call__(self, request, **kw):
        self.sent.append(request.url)
        payload = json.loads(request.body)
        schema = payload["generationConfig"]["responseSchema"]
        text = payload["contents"][0]["parts"][0]["text"]
        if "entry" in schema["items"].get("properties", {}):
            value = pick_answer(text)
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]},
                                    "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}
        listed = json.loads(text.rsplit("\n", 1)[1])
        if "food_en" in schema["items"].get("properties", {}):
            value = [{"line": e["line"], "food_en": "zorblax paste", "grams": 150,
                      "grams_estimated": True} for e in listed]
        else:
            value = [{"item": e["item"], "kcal": 120, "protein_g": 7, "carbs_g": 20,
                      "fat_g": 2, "fiber_g": 6} for e in listed]
        return {"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]},
                                "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}


class RouteCase(WorkerCase):

    def setUp(self):
        super().setUp()
        limiter.reset()
        self.addCleanup(limiter.reset)
        # The background translation writes display_name_it from its own
        # thread (and may call the patched ai.run): it is replaced, to keep
        # these tests off a background thread. The staleness guard does not
        # compare that column (ai_fill.NOT_COMPARED); the one test that runs
        # the real thread is
        # test_the_saves_own_translation_does_not_make_its_pass_stale.
        patcher = mock.patch.object(app_module, "_translate_recipe_in_background",
                                    lambda rid: None)
        patcher.start()
        self.real_translation = patcher
        self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    def post(self, path, body, expect=200):
        response = self.client.post(path, json=body, headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response.get_json()

    def patch(self, path, body, expect=200):
        response = self.client.patch(path, json=body, headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response.get_json()

    def create(self, lines, **extra) -> int:
        return self.post("/api/recipes", {"name": "Test dish", "servings": 2,
                                          "accept_incomplete_nutrition": True,
                                          "ingredients": lines, **extra}, 201)["id"]

    def real_router(self, *, key=None):
        send = GeminiSend()
        router = R.Router(send=send, resolver=FakeDns(),
                          keys=lambda p: key if p.kind == "gemini" else None)
        patcher = mock.patch.object(R, "_default", router)
        patcher.start()
        self.addCleanup(patcher.stop)
        return send


class SaveTriggerTests(RouteCase):

    def test_save_marks_pending_and_returns_without_waiting(self):
        self.available(hosted=True, private=True)
        slow_calls = []

        def slow_ai(task, /, *, allow_hosted=True, **inputs):
            slow_calls.append(task)
            time.sleep(3)
            raise ai.AIUnavailable("busy")
        with mock.patch.object(ai, "run", slow_ai):
            started = time.monotonic()
            response = self.client.post("/api/recipes", json={
                "name": "Test dish", "servings": 2, "accept_incomplete_nutrition": True,
                "ingredients": ["200 g zorblax paste"]}, headers=self.headers)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(response.status_code, 201)
            rid = response.get_json()["id"]
            self.assertEqual(set(response.get_json()), {"ok", "id"})
            self.assertEqual(recipe(rid)["nutrition_ai_pending_at"], T0.isoformat())
            self.assertEqual(slow_calls, [])  # nothing on the request thread
            # PATCH with ingredients: a new marker, counters reset, kicked.
            self.set_row(rid, nutrition_ai_pending_at=None, nutrition_ai_attempts=4)
            self.now = T0 + timedelta(minutes=5)
            started = time.monotonic()
            reply = self.patch(f"/api/recipes/{rid}", {
                "ingredients": ["300 g zorblax paste"], "accept_incomplete_nutrition": True})
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(set(reply), {"ok", "recipe"})
            row = recipe(rid)
            self.assertEqual((row["nutrition_ai_pending_at"], row["nutrition_ai_attempts"]),
                             (self.now.isoformat(), 0))
            self.assertEqual(slow_calls, [])
            # PATCH without ingredients: no new marker, no kick.
            self.set_row(rid, nutrition_ai_pending_at=None)
            ai_worker.reset()
            self.patch(f"/api/recipes/{rid}", {"notes": "Edited."})
            self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])
        rec = self.recorder()
        self.assertIsNone(ai_worker.run_once())
        self.assertEqual(rec.calls, [])

    def test_a_failing_mark_pending_does_not_fail_the_save(self):
        broken = mock.patch.object(ai_worker, "mark_pending",
                                   side_effect=sqlite3.OperationalError("database is locked"))
        with broken, self.assertLogs("king-of-meal-prep", "WARNING") as logs:
            rid = self.create(["200 g zorblax paste"])
            self.assertEqual(list(ai_worker._front), [rid])  # still kicked
            ai_worker.reset()
            self.patch(f"/api/recipes/{rid}", {"ingredients": ["300 g zorblax paste"],
                                               "accept_incomplete_nutrition": True})
            self.assertEqual(list(ai_worker._front), [rid])
        self.assertIn("OperationalError", "\n".join(logs.output))
        self.assertNotIn("database is locked", "\n".join(logs.output))

    def test_the_marker_is_set_before_the_kick(self):
        seen = []
        real_kick = ai_worker.kick

        def kick(rid=None):
            seen.append(recipe(rid)["nutrition_ai_pending_at"])
            real_kick(rid)
        with mock.patch.object(ai_worker, "kick", kick):
            rid = self.create(["200 g zorblax paste"])
            self.set_row(rid, nutrition_ai_pending_at=None)
            self.now = T0 + timedelta(minutes=1)
            self.patch(f"/api/recipes/{rid}", {"ingredients": ["300 g zorblax paste"],
                                               "accept_incomplete_nutrition": True})
        self.assertEqual(seen, [T0.isoformat(), self.now.isoformat()])

    def test_the_saves_own_translation_does_not_make_its_pass_stale(self):
        # The REAL _translate_recipe_in_background (RouteCase replaces it),
        # interleaved deterministically: it writes display_name_it while
        # the kicked pass waits on its ingredient_normalize call. Hosted only.
        self.real_translation.stop()
        send = self.real_router(key=KEY)
        in_pass = threading.Event()
        threads = []
        real_thread = threading.Thread

        def recorded_thread(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            threads.append(thread)
            return thread

        def translate_many(names):
            self.assertTrue(in_pass.wait(10))
            return {name: f"voce {i}" for i, name in enumerate(names)}
        real_call = send.__call__

        def normalize_waits_for_the_translation(request, **kw):
            if not in_pass.is_set():
                in_pass.set()
                for thread in threads:
                    thread.join(10)
            return real_call(request, **kw)
        send.__call__ = normalize_waits_for_the_translation
        router = R._default
        router._send = normalize_waits_for_the_translation
        with mock.patch.object(app_module.i18n_translate, "translate_many", translate_many), \
                mock.patch.object(threading, "Thread", recorded_thread):
            rid = self.create(["200 g zorblax paste"])
            self.assertEqual(len(threads), 1)
            self.assertEqual(ai_worker.run_once(), "done")
        self.assertFalse(threads[0].is_alive())
        filled = lines_of(rid)[0]
        self.assertEqual((filled["nutrition_source"], filled["display_name_it"]),
                         ("ai", "voce 1"))
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])

    def test_post_and_patch_kick_the_saved_recipe(self):
        self.available(hosted=True)
        rec = self.recorder()
        rid = self.create(["200 g zorblax paste"])
        self.assertEqual(ai_worker.run_once(), "done")
        self.patch(f"/api/recipes/{rid}", {"ingredients": ["300 g zorblax paste"],
                                           "accept_incomplete_nutrition": True})
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, True, False), (rid, True, False)])

    def test_post_save_may_use_hosted(self):
        send = self.real_router(key=KEY)
        rid = self.create(["200 g zorblax paste"])
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertTrue(send.sent)
        self.assertTrue(all("generativelanguage" in url for url in send.sent))
        filled = lines_of(rid)[0]
        self.assertEqual((filled["nutrition_source"], filled["nutrition_basis"]),
                         ("ai", "ai_estimate"))
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])
        # The same recipe marked pending again without a save: the normal
        # loop does not use the hosted provider.
        sent = len(send.sent)
        ai_worker.mark_pending(rid, force=True)
        for _ in range(5):
            self.assertIsNone(ai_worker.run_once())
        self.assertEqual(len(send.sent), sent)

    def test_backfill_skips_hosted(self):
        send = self.real_router(key=KEY)  # only Gemini, keyed
        rids = [make_recipe([line("zorblax paste", 100.0, "g")]) for _ in range(3)]
        for _ in range(20):
            self.assertIsNone(ai_worker.run_once())
        self.assertEqual(send.sent, [])
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM ai_calls").fetchone()[0], 0)
        for rid in rids:
            row = recipe(rid)
            self.assertEqual((row["nutrition_ai_pending_at"], row["nutrition_ai_attempts"],
                              row["nutrition_ai_attempted_at"]), (MARKER, 0, None))

    def test_no_ai_configured_nothing_fails(self):
        send = self.real_router(key=None)
        logger = logging.getLogger("king-of-meal-prep.nutrition.ai_worker")
        with self.assertNoLogs(logger, "WARNING"):
            response = self.client.post("/api/recipes", json={
                "name": "Test dish", "servings": 2, "accept_incomplete_nutrition": True,
                "ingredients": ["200 g zorblax paste", "100 g potatoes"]},
                headers=self.headers)
            self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
            self.assertEqual(set(response.get_json()), {"ok", "id"})
            rid = response.get_json()["id"]
            for _ in range(10):
                self.assertIsNone(ai_worker.run_once())
            self.patch(f"/api/recipes/{rid}", {"ingredients": ["300 g zorblax paste"],
                                               "accept_incomplete_nutrition": True})
            self.assertIsNone(ai_worker.run_once())
        self.assertEqual(send.sent, [])
        row = recipe(rid)
        self.assertEqual((row["nutrition_ai_pending_at"], row["nutrition_ai_attempts"],
                          row["nutrition_ai_error"]), (T0.isoformat(), 0, None))
        self.assertEqual(lines_of(rid)[0]["nutrition_source"], "manual")


# ------------------------------------------------- 4. keeping the provenance


# The normalize script: the AI-estimate line, and a USDA line the AI maps to
# an exact name the deterministic resolver does not pick ("potatoes" alone
# resolves to the skin row; the AI says the whole potato).
SCRIPT = {"200 g zorblax paste": ("zorblax paste", 200.0, False),
          "100 g potatoes": ("Potatoes, flesh and skin, raw", 100.0, False)}


class ProvenanceTests(RouteCase):

    def filled_recipe(self) -> int:
        """Three lines: an AI estimate, a USDA line mapped by AI, and a line
        the owner picked (nutrition_picked set in the database)."""
        rid = self.create(["200 g zorblax paste", "100 g potatoes", "50 g onions"])
        db._conn().execute(
            "UPDATE recipe_ingredients SET nutrition_picked = 1 "
            "WHERE recipe_id = ? AND display_name = 'onions'", (rid,))
        fake = FakeAI(normalize=SCRIPT)
        with mock.patch.object(ai, "run", fake):
            self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True), "done")
        stored = lines_of(rid)
        self.assertEqual([(r["nutrition_source"], r["nutrition_basis"]) for r in stored[:2]],
                         [("ai", "ai_estimate"), ("usda", "ai_mapped_exact_name")])
        self.assertEqual(stored[1]["nutrition_key"], "usda:potato")
        self.assertNotEqual(stored[1]["ingredient_key"], "usda:potato")
        self.assertEqual(stored[2]["nutrition_picked"], 1)
        return rid

    def form_save(self, rid, rows=None, *, expect=200, accept=False, edit=None):
        """What static/js/recipes.js does on Save: the rows' fields only
        (collectIngredientRows), the preview, then PATCH preview.items
        (`edit`: changes them first)."""
        if rows is None:
            rows = self.form_rows(rid)
        preview = self.post("/api/nutrition/ingredients/preview", {"ingredients": rows})
        if edit is not None:
            edit(preview["items"])
        return self.patch(f"/api/recipes/{rid}", {
            "name": "Test dish", "servings": 2, "ingredients": preview["items"],
            "accept_incomplete_nutrition": accept}, expect=expect)

    def form_rows(self, rid) -> list[dict]:
        got = self.client.get(f"/api/recipes/{rid}").get_json()
        # maybeOpenEdit -> fillFromProposal -> the first preview draws the rows
        mapped = [{**{k: i[k] for k in FORM_FIELDS}, "optional": bool(i["optional"])}
                  for i in got["ingredients"]]
        drafts = self.post("/api/nutrition/ingredients/preview",
                           {"ingredients": mapped})["items"]
        return [{"display_name": d["display_name"],
                 "quantity": None if d["quantity"] is None else float(str(d["quantity"])),
                 "unit": d["unit"] or None, "ingredient_key": d["ingredient_key"] or None,
                 "optional": bool(d.get("optional"))} for d in drafts]

    def get_lines(self, rid) -> list[dict]:
        """The lines as an API client sends back what GET returned."""
        got = self.client.get(f"/api/recipes/{rid}").get_json()
        return [{**{k: i[k] for k in FORM_FIELDS}, "optional": bool(i["optional"])}
                for i in got["ingredients"]]

    @staticmethod
    def kept(rows) -> list[dict]:
        return [{k: r[k] for k in (*VALUES, *PROVENANCE)} for r in rows]

    def test_unchanged_save_keeps_ai_provenance(self):
        for way in ("form", "get"):
            with self.subTest(way=way):
                rid = self.filled_recipe()
                before = lines_of(rid)
                totals = {k: recipe(rid)[k] for k in VALUES}
                if way == "form":
                    # Without accept_incomplete_nutrition: the AI estimate
                    # counts once it is carried over.
                    self.form_save(rid)
                else:
                    self.patch(f"/api/recipes/{rid}", {"ingredients": self.get_lines(rid)})
                after = lines_of(rid)
                self.assertEqual(self.kept(after), self.kept(before))
                self.assertEqual([(r["display_name"], r["quantity"], r["unit"],
                                   r["ingredient_key"]) for r in after],
                                 [(r["display_name"], r["quantity"], r["unit"],
                                   r["ingredient_key"]) for r in before])
                self.assertEqual({k: recipe(rid)[k] for k in VALUES}, totals)
                self.assertEqual(recipe(rid)["nutrition_ai_pending_at"], T0.isoformat())
                # The next pass has nothing to send: the owner's numbers stay.
                fake = FakeAI(normalize=SCRIPT)
                with mock.patch.object(ai, "run", fake):
                    self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True),
                                     "nothing_to_do")
                self.assertEqual(fake.calls, [])

    def test_the_form_save_needs_accept_incomplete_without_the_carry_over(self):
        # The same request on a recipe that was never filled: the gap is
        # real and the server still asks for the confirmation.
        rid = self.create(["200 g zorblax paste", "100 g potatoes"])
        self.form_save(rid, expect=422)

    def test_changed_line_loses_ai_fields(self):
        changes = {
            "quantity": lambda row: {**row, "quantity": 250.0},
            "name": lambda row: {**row, "display_name": "zorblax spread"},
            "unit": lambda row: {**row, "unit": "ml"},
            "ingredient_key": lambda row: {**row, "ingredient_key": "usda:honey"},
        }
        for what, change in changes.items():
            with self.subTest(change=what):
                rid = self.filled_recipe()
                before = lines_of(rid)
                rows = self.form_rows(rid)
                rows[0] = change(rows[0])
                self.form_save(rid, rows, accept=True)
                after = lines_of(rid)
                changed = after[0]
                self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)
                self.assertNotEqual(changed["nutrition_source"], "ai")
                self.assertFalse((changed["nutrition_basis"] or "").startswith("ai_"))
                self.assertTrue(ai_fill.eligible(changed))
                self.assertFalse(ai_fill.already_done(changed))
                self.assertEqual(self.kept(after[1:]), self.kept(before[1:]))
                self.assertEqual(recipe(rid)["nutrition_ai_pending_at"], T0.isoformat())
        with self.subTest(change="typed macros"):
            rid = self.filled_recipe()
            lines = self.get_lines(rid)
            lines[0] = {**lines[0], "kcal": 999.0}
            self.patch(f"/api/recipes/{rid}", {"ingredients": lines})
            changed = lines_of(rid)[0]
            self.assertEqual((changed["kcal"], changed["nutrition_source"],
                              changed["nutrition_basis"]), (999.0, "user", "user_entered"))
            self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)
            self.assertFalse(ai_fill.eligible(changed))  # owner-typed now

    def test_ai_source_from_a_payload_is_not_trusted(self):
        claimed = {"display_name": "zorblax paste", "quantity": 200.0, "unit": "g",
                   "kcal": 300.0, "protein_g": 1.0, "carbs_g": 2.0, "fat_g": 3.0,
                   "fiber_g": 0.0, "nutrition_source": "ai",
                   "nutrition_confidence": "low", "nutrition_basis": "ai_estimate"}
        rid = self.create([claimed])
        stored = lines_of(rid)[0]
        self.assertEqual((stored["nutrition_source"], stored["kcal"]), ("user", 300.0))
        self.assertEqual({k: stored[k] for k in NEW_LINE}, NEW_LINE)
        # An update with no stored line of that identity.
        other = self.filled_recipe()
        lines = self.get_lines(other)
        lines.append({**claimed, "display_name": "zorblax jam"})
        self.patch(f"/api/recipes/{other}", {"ingredients": lines})
        self.assertEqual(lines_of(other)[3]["nutrition_source"], "user")
        # The identity of a stored AI line, other numbers, still "ai".
        lines = self.get_lines(other)[:3]
        lines[0] = {**lines[0], "kcal": lines[0]["kcal"] + 1}
        self.assertEqual(lines[0]["nutrition_source"], "ai")
        self.patch(f"/api/recipes/{other}", {"ingredients": lines})
        self.assertEqual(lines_of(other)[0]["nutrition_source"], "user")
        self.assertEqual(db._conn().execute(
            "SELECT COUNT(*) FROM recipe_ingredients WHERE nutrition_source = 'ai' "
            "AND recipe_id = ?", (rid,)).fetchone()[0], 0)

    def ai_line(self, rid, position, kcal):
        """An AI-filled 'zorblax paste' line written straight to the db."""
        insert_line(rid, position, {
            "display_name": "zorblax paste", "quantity": 200.0, "unit": "g",
            "ingredient_key": "zorblax_paste", "kcal": kcal, "protein_g": 1.0,
            "carbs_g": 2.0, "fat_g": 3.0, "fiber_g": 0.5, "nutrition_source": "ai",
            "nutrition_confidence": "low", "nutrition_basis": "ai_estimate",
            "nutrition_grams": 200.0, "grams_estimated": position})

    def twin_recipe(self) -> int:
        rid = make_recipe(pending=None)
        self.ai_line(rid, 0, 100.0)
        self.ai_line(rid, 1, 200.0)
        return rid

    def test_two_identical_lines_keep_their_own_provenance(self):
        rid = self.twin_recipe()
        before = lines_of(rid)
        self.assertEqual(before[0]["ingredient_key"], before[1]["ingredient_key"])
        self.form_save(rid, accept=True)
        self.assertEqual(self.kept(lines_of(rid)), self.kept(before))
        # One of the two changed: the unchanged one keeps the first stored
        # line's provenance (position order), the changed one is new.
        rows = self.form_rows(rid)
        rows[1] = {**rows[1], "quantity": 250.0}
        self.form_save(rid, rows, accept=True)
        after = lines_of(rid)
        self.assertEqual(self.kept(after[:1]), self.kept(before[:1]))
        self.assertEqual({k: after[1][k] for k in NEW_LINE}, NEW_LINE)
        self.assertEqual(after[1]["nutrition_source"], "manual")

    def test_one_more_identical_line_than_stored_is_new(self):
        rid = self.twin_recipe()
        before = lines_of(rid)
        rows = self.form_rows(rid)
        self.form_save(rid, rows + [dict(rows[0])], accept=True)
        after = lines_of(rid)
        self.assertEqual(self.kept(after[:2]), self.kept(before))
        self.assertEqual({k: after[2][k] for k in NEW_LINE}, NEW_LINE)
        self.assertEqual((after[2]["nutrition_source"], after[2]["kcal"]), ("manual", None))

    def test_a_plain_dataset_line_is_resolved_again(self):
        # Neither AI-filled nor picked: today's rules, no carry-over (here a
        # stored number the dataset no longer gives is replaced).
        rid = self.create(["50 g onions"])
        db._conn().execute("UPDATE recipe_ingredients SET kcal = 999.0, nutrition_key = "
                           "'usda:onion' WHERE recipe_id = ?", (rid,))
        self.form_save(rid)
        stored = lines_of(rid)[0]
        self.assertEqual((stored["nutrition_source"], stored["kcal"]), ("usda", 20.0))
        self.assertEqual({k: stored[k] for k in NEW_LINE}, NEW_LINE)

    OWNER = {"kcal": 300.0, "protein_g": 10.0, "carbs_g": 20.0, "fat_g": 5.0,
             "fiber_g": 1.0}

    def owner_typed_recipe(self, source) -> int:
        """One owner-typed 'zorblax paste' line (no dataset match): 'user'
        as an API create stores it, or 'manual' with values."""
        if source == "user":
            return self.create([{"display_name": "zorblax paste", "quantity": 200,
                                 "unit": "g", **self.OWNER}])
        rid = self.create(["200 g zorblax paste"])
        db._conn().execute(
            "UPDATE recipe_ingredients SET kcal = ?, protein_g = ?, carbs_g = ?, "
            "fat_g = ?, fiber_g = ?, nutrition_confidence = 'low', "
            "nutrition_basis = 'manual_entry' WHERE recipe_id = ?",
            (*self.OWNER.values(), rid))
        return rid

    def test_unchanged_form_save_keeps_owner_typed_values(self):
        for source in ("user", "manual"):
            with self.subTest(source=source):
                rid = self.owner_typed_recipe(source)
                before = lines_of(rid)
                self.assertEqual((before[0]["nutrition_source"], before[0]["kcal"]),
                                 (source, 300.0))
                # No accept_incomplete_nutrition: the kept values count.
                self.form_save(rid)
                after = lines_of(rid)
                self.assertEqual(self.kept(after), self.kept(before))
                self.assertEqual(recipe(rid)["kcal"], 150.0)  # 300 kcal / 2 servings
                fake = FakeAI()
                with mock.patch.object(ai, "run", fake):
                    self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True),
                                     "nothing_to_do")
                self.assertEqual(fake.calls, [])
                self.assertEqual(self.kept(lines_of(rid)), self.kept(before))

    def test_a_changed_owner_typed_line_takes_the_new_line(self):
        for source in ("user", "manual"):
            with self.subTest(source=source, change="quantity"):
                rid = self.owner_typed_recipe(source)
                rows = self.form_rows(rid)
                rows[0] = {**rows[0], "quantity": 250.0}
                self.form_save(rid, rows, accept=True)
                changed = lines_of(rid)[0]
                self.assertEqual((changed["nutrition_source"], changed["kcal"],
                                  changed["nutrition_basis"]),
                                 ("manual", None, "no_dataset_match"))
                self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)
            with self.subTest(source=source, change="explicit values"):
                rid = self.owner_typed_recipe(source)
                lines = self.get_lines(rid)
                lines[0] = {**lines[0], "kcal": 301.0}
                self.patch(f"/api/recipes/{rid}", {"ingredients": lines})
                changed = lines_of(rid)[0]
                self.assertEqual((changed["nutrition_source"], changed["kcal"]),
                                 ("user", 301.0))

    def test_a_different_source_is_not_the_stored_line(self):
        rid = self.filled_recipe()
        stored = lines_of(rid)[0]
        lines = self.get_lines(rid)
        lines[0] = {**lines[0], "nutrition_source": "user"}  # same numbers
        self.patch(f"/api/recipes/{rid}", {"ingredients": lines})
        changed = lines_of(rid)[0]
        self.assertEqual((changed["nutrition_source"], changed["kcal"]),
                         ("user", stored["kcal"]))
        self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)

    def test_a_different_basis_is_not_what_the_resolver_gives(self):
        # The USDA line comes back with the resolver's numbers and source but
        # an import's basis: neither way holds, it is a new line.
        rid = self.filled_recipe()

        def imported_basis(items):
            items[1]["nutrition_basis"] = "imported_profile"
        self.form_save(rid, accept=True, edit=imported_basis)
        changed = lines_of(rid)[1]
        self.assertEqual((changed["nutrition_source"], changed["nutrition_basis"],
                          changed["kcal"]), ("usda", "imported_profile", 58.0))
        self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)

    def test_a_renamed_picked_line_is_new(self):
        rid = self.filled_recipe()
        rows = self.form_rows(rid)
        self.assertEqual(rows[2]["ingredient_key"], "usda:onion")
        rows[2] = {**rows[2], "display_name": "red onions"}  # same dataset key
        self.form_save(rid, rows, accept=True)
        changed = lines_of(rid)[2]
        self.assertEqual((changed["display_name"], changed["nutrition_basis"]),
                         ("red onions", "user_selected"))
        self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)

    def test_plain_string_lines_keep_ai_provenance(self):
        rid = self.filled_recipe()
        before = lines_of(rid)
        self.patch(f"/api/recipes/{rid}", {"ingredients": [
            "200 g zorblax paste", "100 g potatoes", "50 g onions"]})
        self.assertEqual(self.kept(lines_of(rid)), self.kept(before))

    def test_dao_writes_the_four_columns_when_a_line_carries_them(self):
        from recipes import dao
        carried = {"display_name": "zorblax paste", "quantity": 1.0, "unit": "g",
                   "nutrition_key": "usda:onion", "nutrition_grams": 12.5,
                   "grams_estimated": True, "nutrition_picked": True}
        rid = dao.create(name="X", name_it=None, source="manual", source_url=None,
                         servings=1, total_time_min=None, active_time_min=None,
                         difficulty=None, cuisine=None, meal_slot=None, equipment=[],
                         steps=[], notes=None,
                         ingredients=[carried, {"display_name": "plain"}])
        rows = lines_of(rid)
        self.assertEqual({k: rows[0][k] for k in NEW_LINE},
                         {"nutrition_key": "usda:onion", "nutrition_grams": 12.5,
                          "grams_estimated": 1, "nutrition_picked": 1})
        self.assertEqual({k: rows[1][k] for k in NEW_LINE}, NEW_LINE)
        dao.update(rid, fields={}, ingredients=[{"display_name": "plain"}, carried])
        rows = lines_of(rid)
        self.assertEqual({k: rows[0][k] for k in NEW_LINE}, NEW_LINE)
        self.assertEqual(rows[1]["nutrition_picked"], 1)
        self.assertEqual(rows[1]["nutrition_grams"], 12.5)



# ------------------------------------------------- real-router coverage


class Net:
    """A Router `send` for Gemini and OpenAI-compatible providers: valid
    answers for the three nutrition tasks; a host in `down` fails to
    connect."""

    def __init__(self):
        self.sent: list[str] = []
        self.down: set[str] = set()

    @staticmethod
    def answer(task, text):
        if task == "nutrition_pick":
            return pick_answer(text)
        listed = json.loads(text.rsplit("\n", 1)[1])
        if task == "ingredient_normalize":
            return [{"line": e["line"], "food_en": "zorblax paste", "grams": 150,
                     "grams_estimated": True} for e in listed]
        return [{"item": e["item"], "kcal": 120, "protein_g": 7, "carbs_g": 20,
                 "fat_g": 2, "fiber_g": 6} for e in listed]

    def __call__(self, request, **kw):
        self.sent.append(request.url)
        if any(host in request.url for host in self.down):
            raise ProviderError("connect_failed")
        payload = json.loads(request.body)
        if "generationConfig" in payload:
            schema = payload["generationConfig"]["responseSchema"]
            props = schema["items"].get("properties", {})
            task = ("ingredient_normalize" if "food_en" in props
                    else "nutrition_pick" if "entry" in props else "nutrition_estimate")
            text = payload["contents"][0]["parts"][0]["text"]
            value = self.answer(task, text)
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]},
                                    "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}
        task = payload["response_format"]["json_schema"]["name"]
        value = {"result": self.answer(task, payload["messages"][-1]["content"])}
        return {"choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(value)}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 22}}


PRIVATE_URL = "http://10.0.0.1:8080/v1"
HOSTED_URL = "https://llm-gw.example/v1"
MODELS = {"fast": "m-fast", "quality": "m-quality"}


class RealRouterTests(RouteCase):
    """The worker over the real Router (only `send` is fake)."""

    def setUp(self):
        super().setUp()
        self.net = Net()
        self.dns = FakeDns({"10.0.0.1": ["10.0.0.1"]})
        self.gemini_key = KEY
        self.router = R.Router(send=self.net, resolver=self.dns,
                               keys=lambda p: self.gemini_key if p.kind == "gemini" else None)
        patcher = mock.patch.object(R, "_default", self.router)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gemini = next(p for p in store.providers(enabled_only=False)
                           if p.kind == "gemini")

    def add(self, label, url, **extra):
        return store.create_provider({"kind": "openai_compat", "label": label,
                                      "base_url": url, "models": MODELS, **extra},
                                     resolver=self.dns)

    def advance_past_every_backoff(self, rounds=12):
        for _ in range(rounds):
            self.now += timedelta(hours=7)
            self.assertIsNone(ai_worker.run_once())

    def test_hosted_only_failed_kick_is_never_retried_hosted(self):
        self.net.down.add("generativelanguage")
        rid = self.create(["200 g zorblax paste"])
        self.assertEqual(ai_worker.run_once(), "pending")
        sent = len(self.net.sent)
        self.assertGreater(sent, 0)
        self.advance_past_every_backoff()
        self.assertEqual(len(self.net.sent), sent)
        self.assertEqual(recipe(rid)["nutrition_ai_attempts"], 1)

    def test_hosted_openai_compat_only_behaves_the_same(self):
        self.gemini_key = None  # Gemini without a key: not a candidate
        hosted = self.add("Internet AI", HOSTED_URL, daily_caps={"fast": 100, "quality": 100})
        self.assertEqual(hosted.address_class, "hosted")
        self.net.down.add("llm-gw.example")
        self.create(["200 g zorblax paste"])
        self.assertEqual(ai_worker.run_once(), "pending")
        sent = len(self.net.sent)
        self.assertTrue(sent and all("llm-gw.example" in u for u in self.net.sent))
        self.advance_past_every_backoff()
        self.assertEqual(len(self.net.sent), sent)

    def test_private_offline_never_falls_back_to_hosted(self):
        home = self.add("Home server", PRIVATE_URL, priority=1)
        self.assertEqual(home.address_class, "private")
        rid = make_recipe([line("zorblax paste", 100.0, "g")])
        # Breaker open on the private provider: not ready, nothing sent.
        real_peek = self.router.breaker.peek
        with mock.patch.object(self.router.breaker, "peek",
                               lambda pid, fp: "open" if pid == home.id
                               else real_peek(pid, fp)):
            self.assertEqual(self.router.available(
                "ingredient_normalize", allow_hosted=False).state, "offline")
            self.advance_past_every_backoff(3)
        self.assertEqual(self.net.sent, [])
        # Reachable on paper, failing on the wire: retries go to it only.
        self.net.down.add("10.0.0.1")
        for _ in range(4):
            ai_worker.run_once()
            self.now += timedelta(hours=7)
        self.assertTrue(self.net.sent)
        self.assertEqual({u.split("/")[2] for u in self.net.sent}, {"10.0.0.1:8080"})
        self.assertGreater(recipe(rid)["nutrition_ai_attempts"], 0)

    def test_gemini_over_its_cap_with_a_private_provider_ready(self):
        self.add("Home server", PRIVATE_URL)  # after Gemini in the order
        rid = make_recipe([line("zorblax paste", 100.0, "g")])
        with mock.patch.object(store, "provider_attempts_today", return_value=10 ** 6):
            got = self.router.available("ingredient_normalize", allow_hosted=False)
            self.assertEqual((got.state, got.provider_label), ("ready", "Home server"))
            self.assertEqual(ai_worker.run_once(), "done")
        self.assertTrue(self.net.sent)
        self.assertEqual({u.split("/")[2] for u in self.net.sent}, {"10.0.0.1:8080"})
        self.assertEqual(lines_of(rid)[0]["nutrition_source"], "ai")

    def test_a_personal_task_without_hosted_needs_a_local_ai(self):
        for value in (True, False):
            got = self.router.available("household_self_test", allow_hosted=value)
            self.assertEqual((got.state, got.reason), ("off", "local_ai_required"))
        self.assertEqual(self.net.sent, [])


if __name__ == "__main__":
    unittest.main()
