"""R3.4: the household context preview and "Test with household data"
(final plan Release 3 step 4; §3.3, §3.4).

- GET /api/ai/context-preview: the blocks of every need by default (the
  receipt only with a receipt_id), or the needs asked, in that order, with
  their parameters checked (personal.check_params; a fixed sentence naming
  the field, never the value); it needs no provider, sends nothing,
  resolves no name, writes no row; 60 an hour; closed during setup. The
  byte-for-byte Check against the local body is in test_z_ai_boundary.py
  (LocalCanary), over the real transport and the canary's sentinels.
- POST /api/ai/providers/<id>/self-test: the pantry list goes through the
  normal personal path (verify_local, LocalEndpoint, the pinned transport)
  to that one confirmed provider; the counted answer is compared with the
  true count of the block sent: passed, wrong_count, empty_pantry, or the
  fixed code of the run's failure. The answer is a fixed sentence (never
  the model's text); one ai_calls row with privacy 'personal' and locality
  'local'. Refused, with nothing read or sent, for a provider that is not
  confirmed as local (unconfirmed, hosted, Gemini, in boundary violation);
  404 for none. 10 an hour; a daily cap of 20 runs; closed during setup.
- Settings (source-level, as the other card checks): the button only for a
  confirmed provider; the preview is a native modal <dialog> with one
  named <pre><code> region per block, every value set as text.

No network: names resolve through FakeDns, sockets are the fake network of
test_z_ai_pinning.py under the real transport. Generic example data only
(docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import config  # noqa: E402

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import app as app_module  # noqa: E402
import clock  # noqa: E402
import db  # noqa: E402
from _fake_dns import FakeDns  # noqa: E402
from ai import boundary as B  # noqa: E402
from ai import personal as P  # noqa: E402  (tests are outside the fence)
from ai import registry  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402
from ai.registry import NEEDS, PERSONAL  # noqa: E402
from app import app as flask_app  # noqa: E402
from extensions import limiter  # noqa: E402
from test_z_ai_pinning import FakeNet, SendSpy, chat, http_reply  # noqa: E402
from test_z_ai_router import (FakeClock, add_provider, gemini_id,  # noqa: E402
                              gemini_key, reset_database, rows)

REPO = Path(__file__).resolve().parents[1]
GW_HOST, GW_IP = "llm-gw.internal", "172.18.0.5"
GW_URL = f"http://{GW_HOST}:8080/v1"
HOME_IP = "10.0.0.1"
HOME_URL = f"http://{HOME_IP}:8080/v1"
HOSTED_URL = "https://llm-other.example/v1"
ECHO = "zqechoSENTINELfromthemodel"
PANTRY = ("Oat flakes", "Red lentils", "Tinned tomatoes")
PREVIEW = "/api/ai/context-preview"


def self_test_path(provider_id: int) -> str:
    return f"/api/ai/providers/{provider_id}/self-test"


def pantry(name: str, expires: str | None = None) -> None:
    db._conn().execute(
        "INSERT INTO pantry_items (ingredient_key, display_name, quantity, unit, "
        "expires_on, source, added_at) VALUES (?, ?, 1.0, 'g', ?, 'manual', "
        "'2026-12-01T10:00:00+00:00')", ("k-" + name.lower(), name, expires))


def meal(day, *, status: str, name: str) -> None:
    """A recipe `name` in the plan on `day` (a date), with `status`."""
    rid = db._conn().execute(
        "INSERT INTO recipes (name, source, created_at) VALUES (?, 'manual', "
        "'2026-12-01T10:00:00+00:00')", (name,)).lastrowid
    db._conn().execute(
        "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, is_training_day) "
        "VALUES (?, 'dinner', ?, 1.0, ?, 0)", (day.isoformat(), rid, status))


def count_reply(value) -> bytes:
    return http_reply(200, chat(json.dumps({"count": value})))


class Case(unittest.TestCase):
    """A fresh database with three pantry items; the app's default router
    replaced by one over the real transport (SendSpy) on FakeNet, names
    through FakeDns, a fake clock."""

    def setUp(self):
        reset_database()
        self.addCleanup(db.close_thread_conn)
        db.mark_setup_completed()
        limiter.reset()
        self.addCleanup(limiter.reset)
        for name in PANTRY:
            pantry(name)
        self.dns = FakeDns({GW_HOST: [GW_IP]})
        self.net = FakeNet()
        self.spy = SendSpy(self.net)
        self.router = R.Router(send=self.spy, clock=FakeClock(), resolver=self.dns,
                               keys=gemini_key)
        patcher = mock.patch.object(R, "_default", self.router)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    def gateway(self, *, confirmed=True, url=GW_URL, priority=1) -> int:
        return add_provider("Gateway", base_url=url, address_class="private",
                            confirmed=confirmed, priority=priority)

    def assertNothingSent(self):
        self.assertEqual((self.spy.calls, self.net.connects, self.dns.calls), ([], [], []))


# ------------------------------------------------------------------ preview


class PreviewRouteTests(Case):

    def get(self, expect=200, **query):
        response = self.client.get(PREVIEW, query_string=query)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response.get_json()

    def test_by_default_every_block_but_the_receipt(self):
        body = self.get()
        self.assertEqual(set(body), {"blocks", "note"})
        self.assertEqual(body["note"], app_module.AI_PREVIEW_NOTE)
        self.assertEqual([b["need"] for b in body["blocks"]],
                         [n for n in NEEDS if n != "receipt_text"])
        self.assertEqual({tuple(b) for b in body["blocks"]}, {("need", "text")})
        pantry_text = body["blocks"][0]["text"]
        self.assertEqual(pantry_text, P.pantry_snapshot())
        self.assertEqual([json.loads(line)["name"] for line in pantry_text.split("\n")],
                         sorted(PANTRY))
        self.assertEqual([b["need"] for b in self.get(receipt_id="1")["blocks"]], list(NEEDS))
        self.assertNothingSent()
        self.assertEqual(rows(), [])

    def test_check_the_defaults_are_the_last_7_days_and_this_week(self):
        # Review #58: what Settings labels "Recent meals (last 7 days)" and
        # "This week's plan". Meals cooked 6 and 7 days ago (the 7 days end
        # today, so the first is the oldest kept and the second the newest
        # dropped), a plan for today and for next week: each default keeps
        # one and drops one. Review #60: both clocks (the test's and the
        # blocks') are pinned for the whole test to 1 ms before midnight in
        # Europe/Dublin (UTC+0 in December), a Sunday, so the home date
        # cannot change between the seed and the GET.
        instant = datetime(2026, 12, 6, 23, 59, 59, 999000, tzinfo=timezone.utc)
        for module in (clock, P):
            patcher = mock.patch.object(module, "_utcnow", return_value=instant)
            patcher.start()
            self.addCleanup(patcher.stop)
        today = clock.today()
        self.assertEqual((today.isoformat(), today.weekday()), ("2026-12-06", 6))
        monday = today - timedelta(days=today.weekday())
        meal(today - timedelta(days=6), status="cooked", name="Lentil soup")
        meal(today - timedelta(days=7), status="cooked", name="Bean chili")
        meal(today, status="planned", name="Oat porridge")
        meal(monday + timedelta(days=8), status="planned", name="Leek risotto")
        blocks = {b["need"]: b["text"] for b in self.get()["blocks"]}
        expected = P.build(tuple(blocks), {"days": "7", "week_start": monday.isoformat()})
        self.assertEqual(blocks, expected)
        self.assertIn("Lentil soup", blocks["recent_meals"])
        self.assertNotIn("Bean chili", blocks["recent_meals"])
        self.assertIn("Oat porridge", blocks["plan_week"])
        self.assertNotEqual(blocks["recent_meals"], P.recent_meals(14))
        self.assertNotEqual(blocks["plan_week"],
                            P.plan_week((monday + timedelta(days=7)).isoformat()))
        self.assertNotEqual(blocks["plan_week"],
                            P.plan_week((monday - timedelta(days=7)).isoformat()))

    def test_the_needs_asked_in_their_order(self):
        body = self.get(needs="targets,pantry_snapshot,recent_meals", days="3")
        self.assertEqual([b["need"] for b in body["blocks"]],
                         ["targets", "pantry_snapshot", "recent_meals"])
        self.assertEqual({b["need"]: b["text"] for b in body["blocks"]},
                         P.build(("targets", "pantry_snapshot", "recent_meals"),
                                 {"days": "3"}))

    def test_check_the_parameters_are_validated(self):
        bad = {
            "needs": [dict(needs="pantry"), dict(needs=""), dict(needs="targets,targets"),
                      dict(needs="pantry_snapshot,"), dict(needs=" targets")],
            "days": [dict(needs="recent_meals", days=d) for d in
                     ("0", "15", "7.5", "-1", "seven", "", "１")],
            "week_start": [*(dict(needs="plan_week", week_start=w) for w in
                             ("2026-13-01", "2026-02-30", "21/12/2026", "x", "")),
                           dict(week_start="")],  # empty: a 400, as days=""
            "receipt_id": [dict(needs="receipt_text"),
                           *(dict(needs="receipt_text", receipt_id=r) for r in
                             ("0", "abc", "1.0", "99999999999999999999"))],
        }
        for field, cases in bad.items():
            for query in cases:
                with self.subTest(query=query):
                    body = self.get(expect=400, **query)
                    self.assertEqual(body, {"error": app_module.AI_PREVIEW_INVALID[field],
                                            "field": field})
        # The sentence for days names RECENT_DAYS_MAX.
        self.assertIn(f"from 1 to {P.RECENT_DAYS_MAX}.", app_module.AI_PREVIEW_INVALID["days"])
        self.assertNothingSent()

    def test_unknown_or_repeated_arguments_are_refused_without_echo(self):
        for query in ("?task=pantry_snapshot", f"?needs=targets&needs=targets",
                      f"?days=3&days={ECHO}", f"?{ECHO}=1"):
            with self.subTest(query=query):
                response = self.client.get(PREVIEW + query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(),
                                 {"error": app_module.AI_PREVIEW_FIELDS})
        response = self.client.get(PREVIEW, query_string={"needs": ECHO})
        self.assertNotIn(ECHO, response.get_data(as_text=True))
        response = self.client.get(PREVIEW, query_string={"needs": "recent_meals",
                                                          "days": ECHO})
        self.assertNotIn(ECHO, response.get_data(as_text=True))

    def test_no_provider_is_needed(self):
        db._conn().execute("DELETE FROM ai_providers")
        self.assertEqual(store.providers(enabled_only=False), [])
        body = self.get(needs="pantry_snapshot")
        self.assertEqual(body["blocks"][0]["text"], P.pantry_snapshot())
        self.assertNothingSent()

    def test_the_router_method_refuses_bad_needs_and_transactions(self):
        for needs in ((), ("pantry",), ("targets", "targets"), (None,)):
            with self.subTest(needs=needs), self.assertRaises(registry.InputError) as cm:
                self.router.context_preview(needs, {})
            self.assertEqual(cm.exception.field, "needs")
        with db.tx(), self.assertRaises(RuntimeError):
            self.router.context_preview(("targets",), {})

    def test_limited_to_60_an_hour(self):
        for _ in range(60):
            self.get(needs="targets")
        response = self.client.get(PREVIEW, query_string={"needs": "targets"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})

    def test_closed_during_setup(self):
        db._conn().execute("DELETE FROM settings_kv WHERE key = 'setup_completed_at'")
        self.assertFalse(app_module._setup_api_allowed("GET", PREVIEW))
        response = self.client.get(PREVIEW)
        self.assertEqual((response.status_code, response.get_json()),
                         (409, {"error": "setup_required"}))


# ---------------------------------------------------------------- self-test


class SelfTestTests(Case):

    def post(self, provider_id, expect=200, body=None):
        response = self.client.post(self_test_path(provider_id), json=body or {},
                                    headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response.get_json()

    def sentence(self, code: str, ok: bool = False) -> dict:
        return {"ok": ok, "code": code, "message": app_module.AI_SELF_TEST_SENTENCES[code]}

    def test_check_passes_through_the_local_path_with_one_personal_local_row(self):
        pid = self.gateway()
        self.net.serve(GW_IP, count_reply(len(PANTRY)))
        self.assertEqual(self.post(pid), self.sentence("passed", ok=True))
        [(request, kw)] = self.spy.calls
        self.assertEqual(kw["privacy"], PERSONAL)
        self.assertIs(type(kw["endpoint"]), B.LocalEndpoint)
        self.assertEqual([h for h, _ in self.net.connects], [GW_IP])
        self.assertEqual(self.dns.calls, [GW_HOST])
        # The prompt's user text is the pantry block, nothing added.
        self.assertEqual(json.loads(request.body)["messages"][-1]["content"],
                         P.pantry_snapshot())
        [row] = rows()
        self.assertEqual((row["task"], row["privacy"], row["locality"], row["status"],
                          row["provider_id"]),
                         (R.SELF_TEST_TASK, "personal", "local", "ok", pid))

    def test_check_a_wrong_count_fails_with_a_fixed_sentence(self):
        pid = self.gateway()
        for count in (len(PANTRY) - 1, len(PANTRY) + 1, 0):
            with self.subTest(count=count):
                self.net.serve(GW_IP, count_reply(count))
                self.assertEqual(self.post(pid), self.sentence("wrong_count"))

    def test_check_the_model_text_is_never_returned_or_logged(self):
        pid = self.gateway()
        replies = {
            "passed": http_reply(200, chat(json.dumps({"count": len(PANTRY),
                                                       "note": ECHO}))),
            "wrong_count": http_reply(200, chat(json.dumps({"count": 2, "why": ECHO}))),
            "no_count": http_reply(200, chat(f"There are {ECHO} items.")),
        }
        for code, reply in replies.items():
            with self.subTest(code=code):
                self.net.serve(GW_IP, reply)
                with self.assertLogs("king-of-meal-prep", level="DEBUG") as logs:
                    response = self.client.post(self_test_path(pid), json={},
                                                headers=self.headers)
                    logging.getLogger("king-of-meal-prep").info("end")  # never empty
                text = response.get_data(as_text=True)
                self.assertEqual(response.get_json(), self.sentence(code, code == "passed"))
                self.assertNotIn(ECHO, text)
                self.assertNotIn(ECHO, "\n".join(logs.output))
        self.assertEqual(len(self.spy.calls), 4)  # the model answered each (no_count twice)

    def test_check_an_empty_pantry_is_not_a_pass_and_sends_nothing(self):
        # Review #58: read as the preview reads it; nothing reserved or sent,
        # so a server that is down still reads "the pantry is empty".
        pid = self.gateway()
        db._conn().execute("DELETE FROM pantry_items")
        self.net.serve(GW_IP, "refuse")
        self.assertEqual(self.post(pid), self.sentence("empty_pantry"))
        self.assertNothingSent()
        self.assertEqual(rows(), [])

    def test_a_pantry_emptied_during_the_run_is_not_a_pass(self):
        # The check after the run stays: the pre-read saw an item, the
        # attempt's own block is empty.
        pid = self.gateway()
        real = R.Router._blocks
        reads = []

        def blocks(needs, inputs):
            reads.append(needs)
            if len(reads) == 1:
                return {"pantry_snapshot": '{"name":"Oat flakes"}'}
            db._conn().execute("DELETE FROM pantry_items")
            return real(needs, inputs)
        patcher = mock.patch.object(R.Router, "_blocks", staticmethod(blocks))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.net.serve(GW_IP, count_reply(0))
        self.assertEqual(self.post(pid), self.sentence("empty_pantry"))
        [(request, _)] = self.spy.calls
        self.assertEqual(json.loads(request.body)["messages"][-1]["content"], "")
        self.assertEqual(len(reads), 2)  # the pre-read, then the attempt's

    def test_busy_too_long_and_unavailable_answer_their_sentences(self):
        # busy: no free slot and no wait.
        pid = self.gateway()
        self.net.serve(GW_IP, count_reply(len(PANTRY)))
        busy = R.Router(send=self.spy, clock=FakeClock(), resolver=self.dns,
                        keys=gemini_key, max_in_flight=1, busy_wait_s=0)
        busy._global.acquire()
        with mock.patch.object(R, "_default", busy):
            self.assertEqual(self.post(pid), self.sentence("busy"))
        # too_long: a pantry longer than the smallest context figure.
        store.update_provider(pid, {"context_tokens": store.MIN_CONTEXT_TOKENS},
                              resolver=self.dns)
        for i in range(100):
            pantry(f"Item {i:03d} with a name long enough to fill the context")
        self.assertEqual(self.post(pid), self.sentence("too_long"))
        # unavailable: confirmed, but no model for the task's role (fast).
        db._conn().execute("UPDATE ai_providers SET model_fast = NULL WHERE id = ?", (pid,))
        self.assertEqual(self.post(pid), self.sentence("unavailable"))
        self.assertEqual(self.spy.calls, [])  # none of the three sent anything

    def test_a_server_that_does_not_answer(self):
        pid = self.gateway()
        self.net.serve(GW_IP, "refuse")
        self.assertEqual(self.post(pid), self.sentence("no_answer"))
        self.assertEqual([h for h, _ in self.net.connects], [GW_IP])

    def test_check_refused_when_not_confirmed_and_nothing_read_or_sent(self):
        read = []
        wrapped = {n: (lambda fn, n: lambda *a: read.append(n) or fn(*a))(fn, n)
                   for n, fn in P.BLOCKS.items()}
        patcher = mock.patch.object(P, "BLOCKS", wrapped)
        patcher.start()
        self.addCleanup(patcher.stop)
        unconfirmed = self.gateway(confirmed=False)
        other_url = self.gateway(url=HOME_URL)
        db._conn().execute("UPDATE ai_providers SET local_confirmed_url = ? WHERE id = ?",
                           ("http://10.0.0.1:9090/v1", other_url))
        violated = self.gateway(url="http://10.0.0.1:9191/v1")
        db._conn().execute("UPDATE ai_providers SET boundary_violation_at = "
                           "'2026-12-21T09:00:00+00:00' WHERE id = ?", (violated,))
        hosted = add_provider("Internet", base_url=HOSTED_URL)
        self.net.serve(GW_IP, count_reply(len(PANTRY)))
        self.net.serve(HOME_IP, count_reply(len(PANTRY)))
        self.net.serve("8.8.8.8", count_reply(len(PANTRY)))
        for label, pid in (("unconfirmed", unconfirmed), ("confirmed for another URL",
                           other_url), ("boundary violation", violated),
                           ("hosted", hosted), ("gemini", gemini_id())):
            with self.subTest(label):
                self.assertEqual(self.post(pid, expect=409),
                                 {"error": app_module.AI_SELF_TEST_NOT_LOCAL})
                self.assertEqual(self.router.self_test(pid), R.SelfTestOutcome("not_local"))
        self.assertNothingSent()
        self.assertEqual((read, rows()), ([], []))

    def test_only_the_provider_tested_is_tried(self):
        first = self.gateway(url=HOME_URL, priority=0)   # tried first by any run
        second = self.gateway(priority=5)
        self.net.serve(HOME_IP, count_reply(len(PANTRY)))
        self.net.serve(GW_IP, "refuse")
        self.assertEqual(self.post(second), self.sentence("no_answer"))
        self.assertEqual([h for h, _ in self.net.connects], [GW_IP])
        self.assertEqual(self.post(first), self.sentence("passed", ok=True))
        self.assertEqual([h for h, _ in self.net.connects], [GW_IP, HOME_IP])

    def test_unknown_provider_bodies_and_csrf(self):
        pid = self.gateway()
        self.assertEqual(self.post(9999, expect=404), {"error": app_module.AI_PROVIDER_NOT_FOUND})
        self.assertEqual(self.post(pid, expect=400, body={"x": 1}),
                         {"error": app_module.AI_SELF_TEST_NO_BODY})
        for headers in ({"X-CSRF-Token": self.headers["X-CSRF-Token"]},
                        {"X-Requested-With": "XMLHttpRequest"}):
            response = self.client.post(self_test_path(pid), json={}, headers=headers)
            self.assertEqual(response.status_code, 403)
        self.assertNothingSent()

    def test_the_daily_cap(self):
        pid = self.gateway()
        self.net.serve(GW_IP, count_reply(len(PANTRY)))
        task = registry.get(R.SELF_TEST_TASK)
        self.assertEqual(task.daily_cap, 20)
        for _ in range(20):
            self.assertEqual(self.router.self_test(pid).code, "passed")
        self.assertEqual(self.router.self_test(pid).code, "cap_reached")
        self.assertEqual(len(self.spy.calls), 20)

    def test_limited_to_10_an_hour(self):
        pid = self.gateway(confirmed=False)
        for _ in range(10):
            self.post(pid, expect=409)
        response = self.client.post(self_test_path(pid), json={}, headers=self.headers)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})

    def test_closed_during_setup(self):
        pid = self.gateway()
        db._conn().execute("DELETE FROM settings_kv WHERE key = 'setup_completed_at'")
        self.assertFalse(app_module._setup_api_allowed("POST", self_test_path(pid)))
        self.assertEqual(self.post(pid, expect=409), {"error": "setup_required"})
        self.assertNothingSent()

    def test_every_code_has_one_fixed_sentence(self):
        self.assertEqual(set(app_module.AI_SELF_TEST_SENTENCES),
                         R.SELF_TEST_CODES - {"not_found", "not_local"})
        self.assertEqual(set(R.SELF_TEST_REASONS), set(R.REASONS))
        for sentence in app_module.AI_SELF_TEST_SENTENCES.values():
            self.assertNotRegex(sentence, r"\d")
        with self.assertRaises(ValueError):
            R.SelfTestOutcome("ok")


class ItemCountTests(unittest.TestCase):

    def test_rows_without_the_truncation_line(self):
        self.assertEqual(P.item_count(""), 0)
        self.assertEqual(P.item_count('{"name":"a"}'), 1)
        self.assertEqual(P.item_count('{"name":"a"}\n{"name":"b\\nc"}'), 2)
        self.assertEqual(P.item_count('{"name":"a"}\n' + P.TRUNCATED), 1)

    def test_a_cut_pantry_block(self):
        reset_database()
        self.addCleanup(db.close_thread_conn)
        for i in range(150):
            pantry(f"Item {i:03d} with a long enough name to fill the block")
        text = P.pantry_snapshot()
        lines = text.split("\n")
        self.assertEqual(lines[-1], P.TRUNCATED)
        self.assertEqual(P.item_count(text), len(lines) - 1)


# ---------------------------------------------------------------- Settings


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


class SettingsSourceTests(unittest.TestCase):

    def function(self, name: str, args: str) -> str:
        body = re.search(rf"\n  function {name}\({args}\) \{{\n(.*?)\n  \}}\n",
                         source("static/js/settings.js"), re.S)
        self.assertIsNotNone(body, f"{name}() is gone from settings.js")
        return body.group(1)

    def test_check_the_button_is_offered_only_for_a_confirmed_provider(self):
        text = source("static/js/settings.js")
        self.assertIn('\n    if (p.local_confirmed) actions.push(button("provider-self-test", '
                      '"Test with household data"));\n', text)
        self.assertEqual(text.count('"provider-self-test"'), 2)  # button, handler
        self.assertEqual(text.count("/self-test`"), 1)
        self.assertIn('`/api/ai/providers/${p.id}/self-test`, {\n          method: "POST", '
                      'body: "{}" });\n        showResult(out, r.ok, r.message);', text)
        self.assertIn('household_self_test: "Household data test"', text)

    def test_the_preview_is_a_native_modal_dialog_of_text_only(self):
        body = self.function("contextPreviewDialog", "preview")
        for needle in ('el("dialog"', "dialog.showModal();",
                       '"aria-labelledby": "context-preview-title"',
                       'el("h1", { id: "context-preview-title"', 'method: "dialog"',
                       'autofocus: ""', 'el("pre", { role: "region", "aria-labelledby": id, '
                       'tabindex: "0" }', 'el("code", { text: block.text })',
                       'el("figcaption", { id, text:', "text: preview.note",
                       'dialog.addEventListener("close", () => dialog.remove());'):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        for banned in ("innerHTML", "aria-modal", ".show()", "inert", "keydown",
                       'role: "dialog"', "insertAdjacentHTML"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, body)
        control = self.function("contextPreviewControl", "")
        self.assertIn('king.fetchJSON("/api/ai/context-preview")', control)
        self.assertNotIn("innerHTML", control)
        self.assertIn("body.appendChild(contextPreviewControl());",
                      source("static/js/settings.js"))

    def test_check_the_invokers_are_never_disabled(self):
        # Review #58 (Modern Web Guidance dialog.md, copy-button.md): a
        # disabled button loses keyboard focus, so the dialog could not
        # return it. Each guards a second click with a flag instead.
        text = source("static/js/settings.js")
        control = self.function("contextPreviewControl", "")
        handler = re.search(r"\n    let selfTesting = false;\n(.*?)\n    \}\);\n", text, re.S)
        self.assertIsNotNone(handler, "the self-test handler is gone")
        for label, body, flag in (("preview", control, "loading"),
                                  ("self-test", handler.group(1), "selfTesting")):
            with self.subTest(label):
                self.assertNotIn("disabled", body)
                self.assertNotIn("busy(", body)
                self.assertIn(f"if ({flag}) return;\n", body)
                self.assertIn(f"{flag} = true;", body)
                self.assertIn(f"{flag} = false;", body)
        self.assertIn('"provider-self-test"', handler.group(1))

    def test_the_preview_css(self):
        css = re.sub(r"\s+", " ", source("static/css/app.css"))
        self.assertIn("dialog.context-preview { width: min(720px,", css)
        self.assertRegex(css, r"\.context-preview pre \{[^}]*white-space: pre-wrap;")
        self.assertRegex(css, r"\.context-preview pre \{[^}]*overflow: auto;")


if __name__ == "__main__":
    unittest.main()
