"""R3.6: "Typed requests stay local" (final plan Release 3 step 6, §3.5,
owner H3).

The Check of Release 3 step 6, one test each (names start with test_check_):
- with the switch on and only Gemini configured, generation answers
  local_ai_required with zero hosted requests;
- with it off, generation behaves as in Release 1 (the generic task, sent
  to Gemini);
- the 5-per-day count is shared by recipe_generate and
  recipe_generate_local: 3 of one and 2 of the other, and the 6th of either
  is cap_reached (both orders), in the reservation, in available() and
  GET /api/ai/status, and in GET /api/ai/usage;
- the frozen generic manifest is unchanged: tests/test_z_ai_boundary.py
  (Manifest), which also drives the route with the switch on in every
  LocalCanary scenario.

Also: recipe_generate_local is recipe_generate registered as personal
(same builder, check, schema, inputs and limits; no needs); the shared
count's registration rules; the switch's settings_kv row (off by default,
a boolean, reset, in the portable export); the line under the Generate
field (GET /api/ai/status `generate_task`: a confirmed local provider or
"Local AI required", never a hosted one); the Settings switch (source
level, as the other card checks). The service worker cache (v16) is pinned
in tests/test_z_ai_settings_cards.py.

No network: Gemini through httpx.MockTransport, the local gateway through
the real transport over the fake network of test_z_ai_pinning.py, names
through FakeDns. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import config  # noqa: E402

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import httpx  # noqa: E402

import app as app_module  # noqa: E402
import data_portability  # noqa: E402
import db  # noqa: E402
import settings as app_settings  # noqa: E402
from _fake_dns import FakeDns  # noqa: E402
from ai import boundary as B  # noqa: E402
from ai import registry  # noqa: E402
from ai import router as R  # noqa: E402
from ai.registry import (GENERIC, PERSONAL, TYPED, UNLIMITED, Registry,  # noqa: E402
                         RegistrationError, Spec, Task)
from app import app as flask_app  # noqa: E402
from extensions import limiter  # noqa: E402
from test_z_ai_call_sites import GENERATED, FakeGemini  # noqa: E402
from test_z_ai_pinning import FakeNet, SendSpy, chat, http_reply  # noqa: E402
from test_z_ai_router import add_provider, gemini_id, reset_database, rows  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
KEY = "AIzaTEST-generate-local-key-0123456789"  # fake fixture  gitleaks:allow
SWITCH = "ai_generate_local_only"
GENERIC_TASK, LOCAL_TASK = "recipe_generate", "recipe_generate_local"
GW_HOST, GW_IP = "llm-gw.internal", "172.18.0.5"
GW_URL = f"http://{GW_HOST}:8080/v1"
HOME_URL = "http://10.0.0.1:8080/v1"
REQUEST = "a quick chickpea and spinach stew for two"


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def recipe_reply() -> bytes:
    return http_reply(200, chat(json.dumps(GENERATED)))


class Case(unittest.TestCase):
    """A fresh database (setup completed), a fresh limiter and the test
    client; subclasses replace the default router."""

    def setUp(self):
        reset_database()
        self.addCleanup(db.close_thread_conn)
        db.mark_setup_completed()
        limiter.reset()
        self.addCleanup(limiter.reset)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    def use_router(self, router: R.Router) -> None:
        patcher = mock.patch.object(R, "_default", router)
        patcher.start()
        self.addCleanup(patcher.stop)

    def switch(self, on: bool) -> None:
        response = self.client.patch(f"/api/settings/kv/{SWITCH}", json={"value": on},
                                     headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

    def generate(self, prompt: str = REQUEST):
        return self.client.post("/api/recipes/generate", json={"prompt": prompt},
                                headers=self.headers)

    def status(self) -> dict:
        response = self.client.get("/api/ai/status")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def usage_runs(self) -> dict:
        tasks = self.client.get("/api/ai/usage").get_json()["tasks"]
        return {t["task"]: (t["runs_today"], t["daily_cap"]) for t in tasks}


# ------------------------------------------------------------- only Gemini


class GeminiOnlyTests(Case):
    """Only the Gemini provider, keyed, behind a recording MockTransport:
    every request the AI layer makes to it is in self.gemini.bodies."""

    def setUp(self):
        super().setUp()
        app_settings.set_env({"GEMINI_API_KEY": KEY})
        self.addCleanup(app_settings.set_env, {"GEMINI_API_KEY": ""})
        self.gemini = FakeGemini()
        self.dns = FakeDns()
        self.use_router(R.Router(resolver=self.dns, keys=R._configured_key,
                                 http_transport=httpx.MockTransport(self.gemini)))

    def test_check_switch_on_and_only_gemini_is_local_ai_required_with_zero_hosted_requests(self):
        self.switch(True)
        response = self.generate()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": R.REASONS["local_ai_required"]})
        self.assertEqual(self.gemini.bodies, [])   # zero hosted requests
        self.assertEqual(self.dns.calls, [])       # not even a name looked up
        self.assertEqual([(r["task"], r["privacy"], r["locality"], r["status"],
                           r["error_code"], r["provider_id"]) for r in rows()],
                         [(LOCAL_TASK, PERSONAL, "none", "refused", "local_ai_required",
                           None)])

    def test_check_switch_off_behaves_as_release_1(self):
        self.assertIs(db.kv_get(SWITCH), False)  # off by default
        response = self.generate()
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json(), {"ok": True, "proposal": GENERATED})
        [body] = self.gemini.bodies
        self.assertEqual(body["contents"][0]["parts"][0]["text"], f"User request: {REQUEST}")
        self.assertEqual([(r["task"], r["privacy"], r["locality"], r["status"],
                           r["provider_id"]) for r in rows()],
                         [(GENERIC_TASK, GENERIC, "hosted", "ok", gemini_id())])

    def test_an_unreadable_switch_fails_closed_and_sends_nothing(self):
        # Review #62: the switch is on, then reading it fails (a locked
        # database): the route must not guess "off" and send to Gemini.
        import sqlite3
        self.switch(True)
        real = app_settings.kv_get

        def locked(key):
            if key == SWITCH:
                raise sqlite3.OperationalError("database is locked")
            return real(key)

        with mock.patch.object(app_settings, "kv_get", side_effect=locked):
            response = self.generate()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": app_module.GENERATE_UNAVAILABLE})
        self.assertEqual(self.gemini.bodies, [])   # nothing sent anywhere
        self.assertEqual(self.dns.calls, [])
        self.assertEqual(rows(), [])

    def test_switching_back_off_sends_to_gemini_again(self):
        self.switch(True)
        self.assertEqual(self.generate().status_code, 503)
        self.switch(False)
        self.assertEqual(self.generate().status_code, 200)
        self.assertEqual(len(self.gemini.bodies), 1)

    def test_the_status_names_the_task_the_route_runs(self):
        status = self.status()
        self.assertEqual(status["generate_task"], GENERIC_TASK)
        self.assertEqual((status["tasks"][GENERIC_TASK]["state"],
                          status["tasks"][GENERIC_TASK]["provider"]), ("ready", "Gemini"))
        self.switch(True)
        status = self.status()
        self.assertEqual(status["generate_task"], LOCAL_TASK)
        local = status["tasks"][LOCAL_TASK]
        # The line under the field: "Local AI required", never Gemini.
        self.assertEqual((local["state"], local["reason"], local["message"], local["provider"],
                          local["privacy"], local["role"], local["daily_cap"]),
                         ("off", "local_ai_required", R.REASONS["local_ai_required"], None,
                          PERSONAL, "quality", 5))
        # The generic task's own status is unchanged.
        self.assertEqual(status["tasks"][GENERIC_TASK]["provider"], "Gemini")
        self.assertEqual(self.gemini.bodies, [])


# ------------------------------------------------- a confirmed local gateway


class LocalGatewayTests(Case):
    """The real transport (SendSpy) on FakeNet; a gateway at GW_IP that
    answers every request with a recipe."""

    def setUp(self):
        super().setUp()
        self.dns = FakeDns({GW_HOST: [GW_IP]})
        self.net = FakeNet().serve(GW_IP, recipe_reply())
        self.spy = SendSpy(self.net)
        self.keys = {}
        self.use_router(R.Router(send=self.spy, resolver=self.dns,
                                 keys=lambda p: self.keys.get(p.kind)))

    def gateway(self, *, confirmed: bool = True, priority: int = 20) -> int:
        return add_provider("Gateway", base_url=GW_URL, address_class="private",
                            confirmed=confirmed, priority=priority)

    def test_switch_on_generation_goes_only_to_the_confirmed_local_gateway(self):
        pid = self.gateway()
        self.switch(True)
        response = self.generate()
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["proposal"], GENERATED)
        [(request, kw)] = self.spy.calls
        self.assertEqual(kw["privacy"], PERSONAL)
        self.assertIs(type(kw["endpoint"]), B.LocalEndpoint)
        self.assertEqual([h for h, _ in self.net.connects], [GW_IP])
        self.assertEqual(json.loads(request.body)["messages"][-1]["content"],
                         f"User request: {REQUEST}")
        self.assertEqual([(r["task"], r["privacy"], r["locality"], r["status"],
                           r["provider_id"]) for r in rows()],
                         [(LOCAL_TASK, PERSONAL, "local", "ok", pid)])

    def test_switch_on_never_reaches_an_unconfirmed_private_or_a_hosted_provider(self):
        self.keys["gemini"] = KEY
        db._conn().execute("UPDATE ai_providers SET priority = 1 WHERE kind = 'gemini'")
        add_provider("Home", base_url=HOME_URL, address_class="private", priority=2)
        self.gateway(confirmed=False, priority=3)
        self.switch(True)
        response = self.generate()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": R.REASONS["local_ai_required"]})
        self.assertEqual((self.spy.calls, self.net.connects, self.dns.calls), ([], [], []))

    def test_the_sent_to_line_names_the_local_provider_and_never_a_hosted_one(self):
        # Gemini first in the order: the generic task would go there; with
        # the switch on the line names the confirmed gateway.
        self.keys["gemini"] = KEY
        db._conn().execute("UPDATE ai_providers SET priority = 1 WHERE kind = 'gemini'")
        add_provider("Home", base_url=HOME_URL, address_class="private", priority=2)
        self.gateway(priority=30)
        status = self.status()
        self.assertEqual((status["generate_task"],
                          status["tasks"][GENERIC_TASK]["provider"]), (GENERIC_TASK, "Gemini"))
        self.switch(True)
        status = self.status()
        task = status["tasks"][status["generate_task"]]
        self.assertEqual((status["generate_task"], task["state"], task["provider"],
                          task["privacy"]), (LOCAL_TASK, "ready", "Gateway", PERSONAL))
        self.assertEqual((self.spy.calls, self.net.connects, self.dns.calls), ([], [], []))

    # -- the shared 5-per-day count

    def run_both(self, first: tuple[bool, int], second: tuple[bool, int]) -> None:
        """`first` then `second`: (switch on?, successful runs)."""
        for on, n in (first, second):
            self.switch(on)
            for i in range(n):
                with self.subTest(on=on, run=i):
                    self.assertEqual(self.generate().status_code, 200)

    def assertCapReachedForBoth(self) -> None:
        sent = len(self.net.connects)
        for on in (True, False):
            with self.subTest(on=on):
                self.switch(on)
                response = self.generate()
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.get_json(), {"error": R.REASONS["cap_reached"]})
        self.assertEqual(len(self.net.connects), sent)  # the 6th sends nothing
        tasks = self.status()["tasks"]
        for name in (GENERIC_TASK, LOCAL_TASK):
            with self.subTest(task=name):
                self.assertEqual((tasks[name]["state"], tasks[name]["reason"]),
                                 ("offline", "cap_reached"))
                self.assertEqual(R.available(name), R.Availability("offline", "cap_reached"))
        runs = self.usage_runs()
        self.assertEqual((runs[GENERIC_TASK], runs[LOCAL_TASK]), ((5, 5), (5, 5)))

    def test_check_three_generic_then_two_local_and_the_sixth_of_either_is_cap_reached(self):
        self.gateway()
        self.run_both((False, 3), (True, 2))
        self.assertCapReachedForBoth()
        self.assertEqual(sorted((r["task"], r["status"]) for r in rows()),
                         sorted([(GENERIC_TASK, "ok")] * 3 + [(LOCAL_TASK, "ok")] * 2
                                + [(LOCAL_TASK, "refused"), (GENERIC_TASK, "refused")]))

    def test_check_two_local_then_three_generic_and_the_sixth_of_either_is_cap_reached(self):
        self.gateway()
        self.run_both((True, 2), (False, 3))
        self.assertCapReachedForBoth()

    def test_available_and_usage_count_both_tasks_before_the_cap(self):
        self.gateway()
        self.run_both((False, 1), (True, 2))
        runs = self.usage_runs()
        self.assertEqual((runs[GENERIC_TASK], runs[LOCAL_TASK]), ((3, 5), (3, 5)))
        tasks = self.status()["tasks"]
        for name in (GENERIC_TASK, LOCAL_TASK):
            with self.subTest(task=name):
                self.assertEqual((tasks[name]["state"], tasks[name]["provider"]),
                                 ("ready", "Gateway"))


# ------------------------------------------------------------ the registry


class TaskDeclarationTests(unittest.TestCase):

    def test_recipe_generate_local_is_recipe_generate_registered_as_personal(self):
        generic, local = registry.get(GENERIC_TASK), registry.get(LOCAL_TASK)
        self.assertEqual((local.privacy, local.role, local.needs, local.daily_cap),
                         (PERSONAL, "quality", (), 5))
        self.assertEqual({f: s.origin for f, s in local.inputs.items()}, {"request": TYPED})
        self.assertIs(local.build, generic.build)
        self.assertIs(local.check, generic.check)
        differ = {"name", "privacy", "cap_shared_with"}
        for f in dataclasses.fields(Task):
            if f.name not in differ:
                with self.subTest(field=f.name):
                    self.assertEqual(getattr(local, f.name), getattr(generic, f.name))
        inputs = {"request": REQUEST}
        self.assertEqual(local.prompt(inputs), generic.prompt(inputs))
        self.assertEqual(local.schema_for(inputs), generic.schema_for(inputs))

    def test_both_tasks_share_one_count(self):
        self.assertEqual(registry.get(GENERIC_TASK).cap_tasks, (GENERIC_TASK, LOCAL_TASK))
        self.assertEqual(registry.get(LOCAL_TASK).cap_tasks, (LOCAL_TASK, GENERIC_TASK))
        # No other task shares a count.
        for task in registry.tasks():
            if task.name not in (GENERIC_TASK, LOCAL_TASK):
                with self.subTest(task=task.name):
                    self.assertEqual(task.cap_tasks, (task.name,))

    def test_the_reservation_gets_the_shared_count(self):
        seen = []
        real = R.store.reserve

        def spy(**kw):
            seen.append((kw["task"], tuple(kw.get("cap_tasks") or ())))
            return real(**kw)

        reset_database()
        self.addCleanup(db.close_thread_conn)
        add_provider("Gateway", base_url=GW_URL, address_class="private", confirmed=True)
        net = FakeNet().serve(GW_IP, recipe_reply())
        router = R.Router(send=SendSpy(net), resolver=FakeDns({GW_HOST: [GW_IP]}),
                          keys=lambda p: None)
        with mock.patch.object(R.store, "reserve", side_effect=spy):
            router.run(LOCAL_TASK, {"request": REQUEST})
            router.run(GENERIC_TASK, {"request": REQUEST})
        self.assertEqual(seen, [(LOCAL_TASK, (LOCAL_TASK, GENERIC_TASK)),
                                (GENERIC_TASK, (GENERIC_TASK, LOCAL_TASK))])


def make(name: str, **overrides) -> Task:
    fields = dict(
        name=name, privacy=GENERIC, role="fast",
        inputs={"q": Spec("text", max=100, origin=TYPED)},
        output_schema={"type": "object",
                       "properties": {"a": {"type": "string", "maxLength": 9}},
                       "required": ["a"]},
        build=lambda inputs: registry.Prompt("s", inputs["q"]),
        max_output_tokens=256, attempt_timeout_s=10, total_timeout_s=30, daily_cap=5)
    fields.update(overrides)
    return Task(**fields)


class SharedCountRegistrationTests(unittest.TestCase):

    def rejects(self, pattern: str, *tasks: Task) -> None:
        reg = Registry()
        for task in tasks[:-1]:
            reg.register(task)
        with self.assertRaisesRegex(RegistrationError, pattern):
            reg.register(tasks[-1])

    def test_a_consistent_pair_registers_in_either_order(self):
        a = make("a", cap_shared_with=("b",))
        b = make("b", privacy=PERSONAL, cap_shared_with=("a",))
        for order in ((a, b), (b, a)):
            reg = Registry()
            for task in order:
                reg.register(task)
            self.assertEqual(reg.get("a").cap_tasks, ("a", "b"))

    def test_bad_declarations(self):
        self.rejects("must be a tuple", make("a", cap_shared_with=["b"]))
        self.rejects("bad cap_shared_with entry", make("a", cap_shared_with=("a",)))
        self.rejects("bad cap_shared_with entry", make("a", cap_shared_with=("B-1",)))
        self.rejects("repeated cap_shared_with", make("a", cap_shared_with=("b", "b")))
        self.rejects("a shared count needs a daily_cap",
                     make("a", daily_cap=UNLIMITED, cap_shared_with=("b",)))

    def test_a_group_that_disagrees_is_refused(self):
        a = make("a", cap_shared_with=("b",))
        self.rejects("disagrees with task a", a, make("b", cap_shared_with=("a",), daily_cap=6))
        self.rejects("disagrees with task a", a, make("b"))  # b does not name a
        self.rejects("disagrees with task a", a, make("b", cap_shared_with=("a", "c")))
        self.rejects("disagrees with task b", make("b"), a)  # b registered alone first


# ------------------------------------------------------------- the switch


class SwitchSettingTests(Case):

    def test_off_by_default_and_a_boolean(self):
        self.assertIs(db.KV_DEFAULTS[SWITCH], False)
        self.assertEqual(db.kv_all()[SWITCH], {"value": False, "is_default": True})
        for bad in ("yes", 1, None, [True]):
            with self.subTest(value=bad):
                response = self.client.patch(f"/api/settings/kv/{SWITCH}",
                                             json={"value": bad}, headers=self.headers)
                self.assertEqual(response.status_code, 422)  # ValidationError
        self.assertIs(db.kv_get(SWITCH), False)
        self.switch(True)
        self.assertEqual(db.kv_all()[SWITCH], {"value": True, "is_default": False})
        reset = self.client.post(f"/api/settings/kv/{SWITCH}/reset", json={},
                                 headers=self.headers)
        self.assertEqual(reset.get_json(), {"ok": True, "value": False})
        self.assertEqual(db.kv_all()[SWITCH], {"value": False, "is_default": True})

    def test_in_the_portable_export_as_a_plain_preference(self):
        # Exported like every other knob (not a provider setting, no key, no
        # household data): restored on another install it only keeps typed
        # requests local there too.
        def exported():
            rows_ = data_portability.portable_payload()["tables"]["settings_kv"]
            return [json.loads(r["value_json"]) for r in rows_ if r["key"] == SWITCH]
        self.assertEqual(exported(), [False])
        self.switch(True)
        self.assertEqual(exported(), [True])
        body = self.client.get("/api/data/export.json").get_data(as_text=True)
        self.assertIn(f'"key": "{SWITCH}"', body)

    def test_an_unreadable_switch_answers_the_status_sentence(self):
        import sqlite3
        with mock.patch.object(app_settings, "kv_get",
                               side_effect=sqlite3.OperationalError("locked")):
            response = self.client.get("/api/ai/status")
        self.assertEqual((response.status_code, response.get_json()),
                         (503, {"error": app_module.AI_STATUS_UNAVAILABLE}))


# ------------------------------------------------------------- the pages


class PageSourceTests(unittest.TestCase):

    def function(self, name: str) -> str:
        body = re.search(rf"\n  function {name}\(\) \{{\n(.*?)\n  \}}\n",
                         source("static/js/settings.js"), re.S)
        self.assertIsNotNone(body, f"{name}() is gone from settings.js")
        return body.group(1)

    def test_the_settings_switch(self):
        text = source("static/js/settings.js")
        self.assertIn('const GENERATE_LOCAL_ONLY_LABEL = "Typed recipe requests stay on '
                      'your local AI";', text)
        self.assertIn("body.appendChild(generateLocalOnlySwitch());", text)
        self.assertIn('recipe_generate_local: "Recipe generation (local AI only)"', text)
        body = self.function("generateLocalOnlySwitch")
        for needle in ('el("input", { type: "checkbox", id, switch: "", role: "switch",',
                       '"aria-describedby": `${id}-hint` });',
                       'el("label", { for: id }, [el("strong", { text: GENERATE_LOCAL_ONLY_LABEL })])',
                       'el("small", { id: `${id}-hint`, text: GENERATE_LOCAL_ONLY_HINT })',
                       "input.checked = data.kv[GENERATE_LOCAL_ONLY_KEY]?.value === true;",
                       "`/api/settings/kv/${GENERATE_LOCAL_ONLY_KEY}`",
                       'el("p", { className: "result", role: "status" })'):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        # Review #58: the switch keeps focus, so it is never disabled; only
        # text is set.
        for banned in ("disabled", "innerHTML", "insertAdjacentHTML", "busy("):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, body)

    def test_the_switch_shows_the_server_value(self):
        # Review #62: with saves queued, a refused first one must not leave
        # the switch or its status showing a value the server does not have.
        body = self.function("generateLocalOnlySwitch")
        ok, _, failed = body.partition("} catch (e) {")
        self.assertIn("input.checked = r.value === true;\n"
                      "          showResult(out, true, generateLocalOnlyState(input.checked));",
                      ok)
        self.assertIn("input.checked = data.kv[GENERATE_LOCAL_ONLY_KEY]?.value === true;\n"
                      "          showResult(out, false, `${e.message} "
                      "${generateLocalOnlyState(input.checked)}`);", failed)
        state = re.search(r"\n  function generateLocalOnlyState\(on\) \{\n(.*?)\n  \}\n",
                          source("static/js/settings.js"), re.S)
        self.assertIsNotNone(state)
        self.assertIn('on ? "On: typed recipe requests stay on your local AI."', state.group(1))

    def test_the_generate_button_is_never_disabled_while_it_runs(self):
        # Review #62 (as #58): disabling the focused button drops focus to
        # the body for the whole run (up to 90 s for a local one); a flag
        # guards a second press instead. Not ready is still `disabled`.
        recipes = source("static/js/recipes.js")
        body = re.search(r"\n  let generating = false;\n  async function generateRecipe\(\) \{\n"
                         r"(.*?)\n  \}\n", recipes, re.S)
        self.assertIsNotNone(body, "generateRecipe() or its flag is gone")
        body = body.group(1)
        self.assertNotRegex(body, r"\.disabled\b")
        for needle in ("    if (generating) return;\n", "generating = true;",
                       'go.setAttribute("aria-disabled", "true");', "generating = false;",
                       'go.removeAttribute("aria-disabled");'):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        self.assertIn('$("genGoBtn").disabled = !ready;', recipes)  # the not-ready state
        self.assertIn('<div class="result" id="genResult" role="status"></div>',
                      source("templates/recipes.html"))
        self.assertIn('.btn[aria-disabled="true"] { opacity: .6; cursor: progress; }',
                      source("static/css/app.css"))

    def test_generate_entry_points_ask_for_the_task_the_route_runs(self):
        shared = source("static/js/app.js")
        self.assertIn("return (status && status.tasks && status.tasks[status.generate_task]) "
                      "|| null;", shared)
        recipes, today = source("static/js/recipes.js"), source("static/js/today.js")
        self.assertEqual(recipes.count("king.generateTask()"), 2)  # option and Sent to
        self.assertEqual(today.count("king.generateTask()"), 1)
        for text in (recipes, today):
            self.assertNotIn('king.aiTask("recipe_generate")', text)
        self.assertIn('const LOCAL_AI_REQUIRED = "Local AI required.";', recipes)
        self.assertIn('local && task.reason === "local_ai_required" ? '
                      '`${LOCAL_AI_REQUIRED} ${why}` : why;', recipes)


if __name__ == "__main__":
    unittest.main()
