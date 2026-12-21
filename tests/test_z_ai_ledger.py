"""R3.5: the privacy ledger in AI activity (final plan Release 3 step 5;
§3.3 locality vocabulary: local, private, hosted, none).

- the Check: with seeded generic/hosted, generic/private and personal/local
  rows, GET /api/ai/usage returns exactly those three ledger groups with
  the seeded counts, in every window;
- personal refusals and skips (locality none) are their own group,
  "nothing sent", never merged into personal/local; a `started` row counts
  as sent;
- the windows' edges (today, 7 days, 30 days, UTC, as activity());
- a deleted provider's rows keep their recorded locality;
- a combination the code never writes is shown, labelled as unexpected,
  never merged: a storable one through SQL, and personal/hosted (refused
  by the schema CHECK) with the CHECK switched off for one insert;
- a try the transport refused before sending (a peer mismatch, driven
  through the router, the real transport and the fake network of
  tests/test_z_ai_pinning.py) is an expected "nothing sent" group of its
  destination, never "Unexpected" (R3.8a review); the only unexpected
  pairs left are those the schema or the store cannot write;
- the labels are the fixed sentences, one per expected group;
- Settings draws the ledger first, as a captioned table, every value as
  text, with a help text that counts tries, not requests.

Every route test pins the route's clock (app.datetime) to NOW, a millisecond
before a UTC midnight on a day far from the real one, and seeds from NOW:
no test depends on the real clock or on when it runs (review #60).

No network: nothing is sent to a provider (the peer-mismatch tests use
the fake sockets, and their streams receive no byte). Generic example data only
(docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import re
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The CRUD module's fixture: a fresh database and app.env per test, a
# router with FakeDns whose transport refuses every request.
from test_z_ai_provider_crud import CrudCase  # noqa: E402
# The router over the real transport and fake sockets (R2.3 pinning).
from test_z_ai_pinning import (  # noqa: E402  (shared fixtures)
    COMPAT,
    PRIVATE_V4,
    DriftCase,
    chat,
    http_reply,
)
from test_z_ai_router import (  # noqa: E402  (shared fixtures)
    answer,
    fake_task,
    gem,
    gemini_key,
    make_registry,
    rows,
)
from _fake_dns import GLOBAL  # noqa: E402  (tests/_fake_dns.py)

import app as app_module  # noqa: E402
import db  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402
from ai.registry import PERSONAL  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
# 1 ms before a UTC midnight, weeks away from the real clock.
NOW = datetime(2026, 11, 30, 23, 59, 59, 999000, tzinfo=timezone.utc)

LOCAL = "Household data → local AI you confirmed"
PERSONAL_NONE = "Household data → nothing sent (refused or skipped)"
GENERIC_LOCAL = "General request → local AI you confirmed"
PRIVATE = "General request → your network (not confirmed as local)"
HOSTED = "General request → internet"
GENERIC_NONE = "General request → nothing sent (refused or skipped)"
# A try ai/transport.py refused before any byte (refused, peer_mismatch).
STOPPED = ": stopped at the connection check, nothing sent"
LOCAL_STOPPED = LOCAL + STOPPED
GENERIC_LOCAL_STOPPED = GENERIC_LOCAL + STOPPED
PRIVATE_STOPPED = PRIVATE + STOPPED
HOSTED_STOPPED = HOSTED + STOPPED
# The pairs the code cannot write (ai/store.py, after LEDGER_LABELS).
IMPOSSIBLE = {
    ("personal", "private", True), ("personal", "private", False),
    ("personal", "hosted", True), ("personal", "hosted", False),  # schema CHECK
    ("personal", "none", True), ("generic", "none", True),  # 'none' rows are refused
}


def pinned_datetime(at: datetime) -> type:
    """A datetime class whose now() is always `at` (to patch a module's
    `datetime`); everything else is the real class."""
    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz is not None else at.replace(tzinfo=None)
    return Pinned


def seed(*, privacy="generic", locality="hosted", status="ok", provider_id=None,
         provider_kind="openai_compat", error_code=None, ts=None, run_id="r") -> None:
    at = ts or NOW
    db._conn().execute(
        "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
        "provider_id, provider_kind, locality, model, status, error_code) "
        "VALUES (?, ?, 1, 'recipe_generate', 'quality', ?, ?, ?, ?, 'm', ?, ?)",
        (at.isoformat(timespec="microseconds"), run_id, privacy, provider_id,
         provider_kind, locality, status, error_code))


def group(privacy, locality, attempted, label, n, expected=True) -> dict:
    return {"privacy": privacy, "locality": locality, "attempted": attempted,
            "label": label, "expected": expected, "n": n}


class LedgerRouteTests(CrudCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(app_module, "datetime", pinned_datetime(NOW))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ledger(self) -> dict:
        response = self.client.get("/api/ai/usage")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["ledger"]

    def test_check_exactly_the_three_seeded_groups_with_their_counts(self):
        home = self.private(label="Home server")["id"]
        box = self.private(label="Box")["id"]
        store.confirm_local(box, resolver=self.dns)
        for i in range(3):
            seed(provider_id=self.gemini.id, provider_kind="gemini", run_id=f"h{i}")
        for i in range(2):
            seed(locality="private", provider_id=home, run_id=f"p{i}")
        seed(privacy="personal", locality="local", provider_id=box, run_id="l0",
             status="error", error_code="server_error")
        expected = [group("personal", "local", True, LOCAL, 1),
                    group("generic", "private", True, PRIVATE, 2),
                    group("generic", "hosted", True, HOSTED, 3)]
        self.assertEqual(self.ledger(), {"today": expected, "week": expected,
                                         "month": expected})

    def test_personal_refusals_are_nothing_sent_and_kept_apart(self):
        box = self.private(label="Box")["id"]
        store.confirm_local(box, resolver=self.dns)
        seed(privacy="personal", locality="local", provider_id=box, run_id="l0")
        seed(privacy="personal", locality="local", provider_id=box, run_id="l1",
             status="started")  # in flight: it may already have arrived
        for i in range(2):
            store.record_refusal(run_id=f"x{i}", attempt=1, task="recipe_generate",
                                 role="quality", privacy="personal",
                                 error_code="local_ai_required", now=NOW)
        store.record_skip(run_id="s0", attempt=1, task="recipe_generate",
                          role="quality", privacy="personal", provider_id=box,
                          provider_kind="openai_compat", model="assistant",
                          error_code="context_truncated", now=NOW)
        store.record_refusal(run_id="b0", attempt=1, task="recipe_generate",
                             role="quality", privacy="generic", error_code="busy",
                             now=NOW)
        self.assertEqual(self.ledger()["today"], [
            group("personal", "local", True, LOCAL, 2),
            group("personal", "none", False, PERSONAL_NONE, 3),
            group("generic", "none", False, GENERIC_NONE, 1),
        ])

    def test_a_deleted_providers_rows_keep_their_locality(self):
        gone = self.private(label="Box")["id"]
        store.confirm_local(gone, resolver=self.dns)
        seed(privacy="personal", locality="local", provider_id=gone, run_id="l0")
        seed(locality="local", provider_id=gone, run_id="g0")
        seed(locality="hosted", provider_id=gone + 100, run_id="h0")  # long gone
        self.delete(gone)
        self.assertIsNone(store.provider(gone))
        self.assertEqual(self.ledger()["month"], [
            group("personal", "local", True, LOCAL, 1),
            group("generic", "local", True, GENERIC_LOCAL, 1),
            group("generic", "hosted", True, HOSTED, 1),
        ])

    def test_an_unexpected_record_is_shown_first_and_never_merged(self):
        seed(locality="none", status="ok", provider_kind="none", run_id="u0")
        store.record_refusal(run_id="b0", attempt=1, task="recipe_generate",
                             role="quality", privacy="generic", error_code="busy",
                             now=NOW)
        self.assertEqual(self.ledger()["today"], [
            group("generic", "none", True,
                  "Unexpected record: generic data, locality none, sent to a "
                  "provider. Please report it.", 1, expected=False),
            group("generic", "none", False, GENERIC_NONE, 1),
        ])

    def test_an_impossible_personal_hosted_row_is_labelled_not_hidden(self):
        with self.assertRaises(sqlite3.IntegrityError):
            seed(privacy="personal", locality="hosted", run_id="x")
        # A database without the CHECK (or a hand edit) could hold one: the
        # ledger must show it, not file it under an expected sentence.
        conn = db._conn()
        conn.execute("PRAGMA ignore_check_constraints = ON")
        try:
            seed(privacy="personal", locality="hosted", run_id="x")
        finally:
            conn.execute("PRAGMA ignore_check_constraints = OFF")
        seed(privacy="personal", locality="local", run_id="l0")
        self.assertEqual(self.ledger()["today"], [
            group("personal", "hosted", True,
                  "Unexpected record: personal data, locality hosted, sent to a "
                  "provider. Please report it.", 1, expected=False),
            group("personal", "local", True, LOCAL, 1),
        ])

    def test_the_route_keeps_the_existing_groups(self):
        seed(provider_id=self.gemini.id, provider_kind="gemini")
        body = self.client.get("/api/ai/usage").get_json()
        self.assertEqual(set(body), {"today", "week", "month", "ledger", "tasks",
                                     "providers"})
        self.assertEqual([(g["locality"], g["privacy"], g["n"]) for g in body["today"]],
                         [("hosted", "generic", 1)])


class LedgerImpossiblePairsTests(unittest.TestCase):

    def setUp(self):
        from test_z_ai_router import reset_database
        reset_database()

    def test_the_schema_refuses_a_personal_row_bound_anywhere_but_local(self):
        for locality in ("private", "hosted"):
            for status in ("ok", "refused", "started"):
                with self.subTest(locality=locality, status=status):
                    with self.assertRaises(sqlite3.IntegrityError):
                        seed(privacy="personal", locality=locality, status=status)
        self.assertEqual(rows(), [])


class LedgerTransportRefusalTests(DriftCase):
    """A try the transport refused before any byte of the request (here a
    peer mismatch: the connected peer is not the pinned address) through
    the router: one `refused` row of its destination, shown as stopped at
    the connection check, never as an unexpected record."""

    WRONG_PEER = "192.0.2.9"  # documentation address (docs/PUBLIC-GIT.md)

    def router(self, **kw) -> R.Router:
        return R.Router(send=self.spy, clock=self.clock, resolver=self.dns,
                        keys=gemini_key,
                        adapters={"gemini": R.GEMINI, "openai_compat": COMPAT},
                        registry=make_registry(
                            fake_task(), fake_task("fake_personal", privacy=PERSONAL)))

    def ledger_today(self) -> list[dict]:
        # The rows' own time: no dependence on the real clock (review #60).
        [row] = rows()
        return store.ledger(now=datetime.fromisoformat(row["ts"]))["today"]

    def run_stopped(self, task: str, reason: str) -> None:
        with self.assertRaises(R.AIUnavailable) as cm:
            self.router().run(task, {"text": "x"})
        self.assertEqual(cm.exception.reason, reason)
        [stream] = self.net.streams
        self.assertEqual(stream.written, b"")  # nothing of the request left
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("refused", "peer_mismatch")])

    def assertStopped(self, privacy, locality, label):
        today = self.ledger_today()
        self.assertEqual(today, [group(privacy, locality, False, label, 1)])
        self.assertNotIn("Unexpected", today[0]["label"])

    def test_a_generic_try_to_an_unconfirmed_private_provider(self):
        self.private_only()
        self.net.serve(PRIVATE_V4, (http_reply(200, chat(answer())), self.WRONG_PEER))
        self.run_stopped("fake_generic", "local_ai_offline")
        self.assertStopped("generic", "private", PRIVATE_STOPPED)

    def test_a_generic_try_to_a_confirmed_provider(self):
        pid = self.private_only()
        self.assertTrue(store.confirm_local(pid, resolver=self.dns).confirmed)
        self.net.serve(PRIVATE_V4, (http_reply(200, chat(answer())), self.WRONG_PEER))
        self.run_stopped("fake_generic", "local_ai_offline")
        self.assertStopped("generic", "local", GENERIC_LOCAL_STOPPED)

    def test_a_household_try_to_a_confirmed_provider(self):
        pid = self.private_only()
        self.assertTrue(store.confirm_local(pid, resolver=self.dns).confirmed)
        self.net.serve(PRIVATE_V4, (http_reply(200, chat(answer())), self.WRONG_PEER))
        self.run_stopped("fake_personal", "local_ai_offline")
        [(_, kw)] = self.spy.calls
        self.assertEqual(kw["privacy"], PERSONAL)  # through the personal path
        self.assertStopped("personal", "local", LOCAL_STOPPED)

    def test_a_generic_try_to_an_internet_provider(self):
        self.net.serve(GLOBAL, (http_reply(200, gem(answer())), self.WRONG_PEER))
        self.run_stopped("fake_generic", "all_failed")
        self.assertStopped("generic", "hosted", HOSTED_STOPPED)


class LedgerWindowTests(unittest.TestCase):

    NOW = datetime(2026, 12, 21, 10, 30, 0, 250000, tzinfo=timezone.utc)

    def setUp(self):
        from test_z_ai_router import reset_database
        reset_database()

    def test_the_windows_edges_as_activity(self):
        at = self.NOW
        edges = {
            "today_start": datetime(2026, 12, 21, tzinfo=timezone.utc),
            "yesterday_end": datetime(2026, 12, 21, tzinfo=timezone.utc)
                             - timedelta(microseconds=1),
            "week_edge": at - timedelta(days=7),
            "before_week": at - timedelta(days=7, seconds=1),
            "month_edge": at - timedelta(days=30),
            "before_month": at - timedelta(days=30, seconds=1),
            "tomorrow": datetime(2026, 12, 22, tzinfo=timezone.utc),
        }
        for name, ts in edges.items():
            seed(ts=ts, run_id=name)
            seed(privacy="personal", locality="local", ts=ts, run_id=name)
        ledger = store.ledger(now=at)
        counts = {w: {(g["privacy"], g["locality"]): g["n"] for g in groups}
                  for w, groups in ledger.items()}
        # today: its start; 7 days: + yesterday's end and the 7-day edge;
        # 30 days: + the second before the 7-day edge and the 30-day edge.
        for privacy, locality in (("generic", "hosted"), ("personal", "local")):
            self.assertEqual({w: counts[w][(privacy, locality)] for w in counts},
                             {"today": 1, "week": 3, "month": 5})
        activity = {w: sum(g["n"] for g in groups)
                    for w, groups in store.activity(now=at).items()}
        self.assertEqual(activity, {"today": 2, "week": 6, "month": 10})

    def test_an_empty_ledger(self):
        self.assertEqual(store.ledger(now=self.NOW),
                         {"today": [], "week": [], "month": []})


class LedgerLabelTests(unittest.TestCase):

    def test_the_fixed_sentences(self):
        self.assertEqual(dict(store.LEDGER_LABELS), {
            ("personal", "local", True): LOCAL,
            ("personal", "local", False): LOCAL_STOPPED,
            ("personal", "none", False): PERSONAL_NONE,
            ("generic", "local", True): GENERIC_LOCAL,
            ("generic", "local", False): GENERIC_LOCAL_STOPPED,
            ("generic", "private", True): PRIVATE,
            ("generic", "private", False): PRIVATE_STOPPED,
            ("generic", "hosted", True): HOSTED,
            ("generic", "hosted", False): HOSTED_STOPPED,
            ("generic", "none", False): GENERIC_NONE,
        })
        self.assertEqual(len(set(store.LEDGER_LABELS.values())), 10)

    def test_only_the_pairs_the_code_cannot_write_are_unexpected(self):
        every = {(p, l, a) for p in ("generic", "personal")
                 for l in ("local", "private", "hosted", "none") for a in (True, False)}
        self.assertEqual(every - set(store.LEDGER_LABELS), IMPOSSIBLE)

    def test_every_other_combination_is_labelled_unexpected(self):
        for privacy in ("generic", "personal"):
            for locality in ("local", "private", "hosted", "none"):
                for attempted in (True, False):
                    label, expected = store.ledger_label(privacy, locality, attempted)
                    with self.subTest(key=(privacy, locality, attempted)):
                        if (privacy, locality, attempted) in store.LEDGER_LABELS:
                            self.assertTrue(expected)
                            self.assertNotIn("Unexpected", label)
                        else:
                            self.assertFalse(expected)
                            self.assertEqual(label, (
                                f"Unexpected record: {privacy} data, locality "
                                f"{locality}, "
                                f"{'sent to a provider' if attempted else 'nothing sent'}"
                                ". Please report it."))

    def test_an_unknown_word_is_not_repeated(self):
        label, expected = store.ledger_label("<b>x</b>", None, True)
        self.assertFalse(expected)
        self.assertEqual(label, "Unexpected record: unknown data, locality unknown, "
                                "sent to a provider. Please report it.")


class LedgerSettingsSourceTests(unittest.TestCase):

    def function(self, name: str, args: str) -> str:
        text = (REPO / "static/js/settings.js").read_text(encoding="utf-8")
        body = re.search(rf"\n  (?:async )?function {name}\({args}\) \{{\n(.*?)\n  \}}\n",
                         text, re.S)
        self.assertIsNotNone(body, f"{name}() is gone from settings.js")
        return body.group(1)

    def test_the_ledger_is_a_captioned_table_drawn_first_as_text(self):
        table = self.function("ledgerTable", "ledger")
        for needle in ('el("caption"', '"Where your data went"', 'scope: "col"',
                       'scope: "row"', "text: g.label", "String(found ? found.n : 0)",
                       '["month", "week", "today"]', "g.expected"):
            self.assertIn(needle, table)
        for forbidden in ("innerHTML", "insertAdjacentHTML", "outerHTML"):
            self.assertNotIn(forbidden, table)
        render = self.function("renderAIActivity", "body")
        # Review #60: the ledger counts tries (rows), not requests.
        # The string literals between the ledger and the tables, joined.
        hint = "".join(re.findall(r'"([^"]*)"', render[render.index("ledgerTable(d.ledger"):
                                                       render.index("activityTable(rows)")]))
        self.assertIn("Each try at a provider counts once, even if it failed or is still "
                      "running: part of it may have arrived. ", hint)
        self.assertIn("Nothing sent: a request refused, or a provider skipped, before "
                      "anything left King.", hint)
        self.assertNotIn("request counts once", hint)
        first = render.index("ledgerTable(d.ledger")
        self.assertLess(first, render.index("activityTable(rows)"))
        self.assertLess(render.index("body.replaceChildren();"), first)


if __name__ == "__main__":
    unittest.main()
