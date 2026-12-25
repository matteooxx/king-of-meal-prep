"""R2.6: Settings and wizard cards; removals (final plan §3.2, §3.4, §3.8,
Release 2 step 6 and its Check; owner rule of 2026-12-10: no AI is
mandatory, nothing may fail without it).

- removed in 4.0.0 [owner H7]: GET /api/llm/budget, PATCH
  /api/settings/secrets, POST /api/settings/test/gemini answer 404; GET
  /api/settings has no `env` key;
- the setup allow-list holds exactly the routes the wizard's AI card needs
  (listed here), a provider is added during setup without a 409, and every
  other AI route stays behind the gate;
- rate limits on PATCH / DELETE /api/ai/providers/<id> and POST
  /api/ai/providers/order;
- a key written while its provider is deleted never outlives it (both
  orders of the race);
- AI activity groups by provider id and names deleted providers;
- the context figure cannot be set below what the shortest request of
  every task needs (review #37b: "ready" in Settings must be sendable);
- the URL import's own too_long sentence;
- provider names: a ZWJ is refused, even inside an emoji sequence;
- the provider view's `rung`, the Test sentences of a keyless provider;
- the scripts and templates: no use of the removed routes, the wizard's
  wording, no "Network error:" prefix, the service-worker cache name.

No network: names resolve through FakeDns; nothing is sent to a provider.
Generic example hosts and addresses only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import dataclasses
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The CRUD module's fixture: a fresh database and app.env per test, a
# router with FakeDns whose transport refuses every request.
from test_z_ai_provider_crud import (  # noqa: E402
    KEY, PRIVATE_URL, CrudCase, env_lines)

import ai  # noqa: E402
import app as app_module  # noqa: E402
import db  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402
from app import app as flask_app  # noqa: E402
from extensions import limiter  # noqa: E402
from recipes import ai_import  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
REMOVED = (("GET", "/api/llm/budget"), ("PATCH", "/api/settings/secrets"),
           ("POST", "/api/settings/test/gemini"))


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------- removals


class RemovedRoutesTests(CrudCase):

    def test_check_the_removed_routes_answer_404(self):
        for method, path in REMOVED:
            with self.subTest(path=path):
                response = self.client.open(path, method=method, json={},
                                            headers=self.headers)
                self.assertEqual(response.status_code, 404)
        rules = {rule.rule for rule in flask_app.url_map.iter_rules()}
        for _, path in REMOVED:
            self.assertNotIn(path, rules)

    def test_check_get_settings_has_no_env_key(self):
        self.patch(self.gemini.id, {"key": "AIzaTEST-cards-key-0123456789abcdef"})  # fake fixture  gitleaks:allow
        body = self.client.get("/api/settings").get_json()
        self.assertNotIn("env", body)
        self.assertEqual(set(body), {"profile", "preferences", "kv", "setup_completed"})

    def test_settings_py_has_no_env_view_left(self):
        import settings as app_settings
        for name in ("public_view", "MANAGED_ENV_KEYS", "SECRET_ENV_KEYS"):
            self.assertFalse(hasattr(app_settings, name), name)

    def test_no_script_or_template_uses_them(self):
        for rel in ("static/js/settings.js", "static/js/wizard.js", "static/js/app.js",
                    "static/js/recipes.js", "static/js/today.js", "templates/setup.html",
                    "templates/settings.html", "scripts/smoke-api.py"):
            text = source(rel)
            for _, path in REMOVED:
                if rel == "scripts/smoke-api.py":
                    continue  # it checks they answer 404
                with self.subTest(rel=rel, path=path):
                    self.assertNotIn(path, text)
            with self.subTest(rel=rel, what="env"):
                self.assertNotRegex(text, r"\b(?:data|state|d)\.env\b")


# ------------------------------------------------------------- setup mode


class SetupModeTests(CrudCase):

    # The routes the wizard's AI card needs during setup, and nothing else
    # under /api/ai (R2.6).
    EXPECTED_AI = {
        ("GET", "/api/ai/providers"),
        ("POST", "/api/ai/providers"),
        ("PATCH", "/api/ai/providers/<int:provider_id>"),
        ("POST", "/api/ai/providers/<int:provider_id>/test"),
    }

    def setUp(self):
        super().setUp()
        db._conn().execute("DELETE FROM settings_kv WHERE key = 'setup_completed_at'")
        self.assertFalse(db.setup_completed())

    def test_check_the_allow_list_is_exactly_the_intended_routes(self):
        self.assertEqual(app_module._SETUP_API_ALLOWED, (
            "/api/settings", "/api/settings/profile", "/api/settings/preferences",
            "/api/settings/recompute-targets", "/api/setup/finish"))
        self.assertEqual([(m, p.pattern) for m, p in app_module._SETUP_AI_ALLOWED], [
            ("GET", r"/api/ai/providers\Z"),
            ("POST", r"/api/ai/providers\Z"),
            ("PATCH", r"/api/ai/providers/[0-9]+\Z"),
            ("POST", r"/api/ai/providers/[0-9]+/test\Z"),
        ])
        # Every app route under /api/ai, every method: open during setup
        # exactly when it is one of EXPECTED_AI.
        open_ = set()
        for rule in flask_app.url_map.iter_rules():
            if not rule.rule.startswith("/api/ai"):
                continue
            path = rule.rule.replace("<int:provider_id>", "7")
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                if app_module._setup_api_allowed(method, path):
                    open_.add((method, rule.rule))
        self.assertEqual(open_, self.EXPECTED_AI)
        for method, path in (("PATCH", "/api/ai/providers/7/test"),
                             ("PATCH", "/api/ai/providers/"),
                             ("POST", "/api/ai/providers/order"),
                             ("DELETE", "/api/ai/providers/7"),
                             ("POST", "/api/ai/providers/7/test/x"),
                             ("POST", "/api/ai/providers/١/test"),
                             ("GET", "/api/ai/status")):
            with self.subTest(method=method, path=path):
                self.assertFalse(app_module._setup_api_allowed(method, path))

    def test_check_a_provider_is_added_during_setup_without_a_409(self):
        listed = self.client.get("/api/ai/providers")
        self.assertEqual(listed.status_code, 200)
        created = self.create({"kind": "openai_compat", "label": "Local AI server",
                               "base_url": PRIVATE_URL, "enabled": True,
                               "models": {"fast": "assistant", "quality": "assistant"}})
        pid = created.get_json()["provider"]["id"]
        self.patch(pid, {"key": KEY})
        self.assertEqual(env_lines()[f"AI_PROVIDER_{pid}_API_KEY"], KEY)
        tested = self.client.post(f"/api/ai/providers/{self.gemini.id}/test", json={},
                                  headers=self.headers)
        self.assertEqual(tested.get_json(), {"ok": False, "message": "No key set."})
        # The Gemini key of the "hosted key" choice.
        self.patch(self.gemini.id, {"key": "AIzaTEST-cards-key-0123456789abcdef"})  # fake fixture  gitleaks:allow
        self.assertFalse(db.setup_completed())
        self.assertEqual(self.sent, [])

    def test_check_the_wizard_can_turn_gemini_off_during_setup(self):
        # The wizard's "Local server" choice turns an enabled Gemini off with
        # PATCH {"enabled": false} (owner rule, R2.6 fix round): that route is
        # open during setup, and the provider and its key stay.
        gemini_key = "AIzaTEST-cards-key-0123456789abcdef"  # fake fixture  gitleaks:allow
        self.patch(self.gemini.id, {"key": gemini_key})
        self.assertTrue(store.provider(self.gemini.id).enabled)
        response = self.patch(self.gemini.id, {"enabled": False})
        self.assertFalse(response.get_json()["provider"]["enabled"])
        kept = store.provider(self.gemini.id)
        self.assertIsNotNone(kept)
        self.assertFalse(kept.enabled)
        self.assertEqual(env_lines()["GEMINI_API_KEY"], gemini_key)
        self.assertFalse(db.setup_completed())
        self.assertEqual(self.sent, [])

    def test_the_rest_stays_behind_the_gate(self):
        pid = self.private()["id"]
        for method, path, body in (
                ("DELETE", f"/api/ai/providers/{pid}", None),
                ("POST", "/api/ai/providers/order", {"ids": [self.gemini.id, pid]}),
                ("GET", "/api/ai/status", None), ("GET", "/api/ai/usage", None),
                ("POST", "/api/recipes/generate", {"prompt": "soup"}),
                ("GET", "/api/recipes", None),
                ("GET", "/api/llm/budget", None)):
            with self.subTest(method=method, path=path):
                response = self.client.open(path, method=method, json=body,
                                            headers=self.headers)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json(), {"error": "setup_required"})
        self.assertIsNotNone(store.provider(pid))


# -------------------------------------------------------------- rate limits


class RateLimitTests(CrudCase):

    def assert_limited(self, send, n):
        limiter.reset()
        for i in range(n):
            self.assertNotEqual(send(i).status_code, 429, i)
        response = send(n)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})

    def test_patch_is_limited_to_60_an_hour(self):
        self.assert_limited(lambda i: self.client.patch(
            f"/api/ai/providers/{self.gemini.id}", json={"label": f"G{i}"},
            headers=self.headers), 60)

    def test_order_is_limited_to_60_an_hour(self):
        self.assert_limited(lambda i: self.client.post(
            "/api/ai/providers/order", json={"ids": [self.gemini.id]},
            headers=self.headers), 60)

    def test_delete_is_limited_to_30_an_hour(self):
        # Unknown ids answer 404 and still count: the limit is per request.
        self.assert_limited(lambda i: self.client.delete(
            f"/api/ai/providers/{900 + i}", headers=self.headers), 30)


# ------------------------------------------------------- key and delete race


class KeyDeleteRaceTests(CrudCase):

    def test_check_a_key_patch_racing_a_delete_leaves_an_empty_line(self):
        # The DELETE lands between the PATCH's update and its key write
        # (it empties the line, then removes the row); the PATCH's key is
        # written afterwards and must not stay.
        pid = self.private()["id"]
        name = f"AI_PROVIDER_{pid}_API_KEY"
        real = app_module._save_provider_key
        calls = []

        def save(p, value):
            if not calls and value is not None:
                self.delete(pid)  # the concurrent DELETE, complete
            calls.append(value)
            return real(p, value)
        with mock.patch.object(app_module, "_save_provider_key", save):
            response = self.patch(pid, {"key": KEY, "label": "Renamed"}, expect=404)
        self.assertEqual(response.get_json(), {"error": app_module.AI_PROVIDER_NOT_FOUND})
        self.assertEqual(env_lines()[name], "")
        self.assertIsNone(store.provider(pid))
        self.assertEqual(calls[-1], None)

    def test_check_a_delete_racing_a_key_patch_empties_the_line_again(self):
        # The other order: the PATCH writes its key after the DELETE emptied
        # the line, and checks before the row is gone. The DELETE's second
        # write, after the row went, removes it.
        pid = self.private()["id"]
        name = f"AI_PROVIDER_{pid}_API_KEY"
        real = store.delete_provider

        def delete(provider_id):
            app_module._save_provider_key(store.provider(provider_id), KEY)
            return real(provider_id)
        with mock.patch.object(app_module.ai_store, "delete_provider", delete):
            self.delete(pid)
        self.assertEqual(env_lines()[name], "")

    def test_a_plain_key_patch_still_works(self):
        pid = self.private()["id"]
        self.patch(pid, {"key": KEY})
        self.assertEqual(env_lines()[f"AI_PROVIDER_{pid}_API_KEY"], KEY)


# ------------------------------------------------------------- AI activity


def add_row(provider_id, *, label_kind="openai_compat", status="ok", task="translate_terms"):
    db._conn().execute(
        "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, provider_id, "
        "provider_kind, locality, model, status, input_tokens, output_tokens) VALUES "
        "(strftime('%Y-%m-%dT%H:%M:%f', 'now'), ?, 1, ?, 'fast', 'generic', ?, ?, "
        "'private', 'assistant', ?, 3, 4)",
        (f"run-{provider_id}-{status}", task, provider_id, label_kind, status))


class UsageLabelTests(CrudCase):

    def usage_today(self):
        response = self.client.get("/api/ai/usage")
        self.assertEqual(response.status_code, 200)
        return response.get_json()["today"]

    def test_check_a_deleted_providers_rows_are_named_as_deleted(self):
        kept = self.private(label="Box")["id"]
        gone = self.private(label="Box")["id"]   # the same label
        add_row(kept)
        add_row(gone)
        db._conn().execute(
            "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
            "provider_kind, locality, model, status, error_code) VALUES "
            "(strftime('%Y-%m-%dT%H:%M:%f', 'now'), 'refused-1', 1, 'translate_terms', "
            "'fast', 'generic', 'none', 'none', '', 'refused', 'busy')")
        self.delete(gone)
        rows = {(g["provider_id"], g["provider"], g["provider_deleted"], g["status"], g["n"])
                for g in self.usage_today()}
        self.assertEqual(rows, {
            (kept, "Box", False, "ok", 1),
            (gone, None, True, "ok", 1),       # not merged into "Box"
            (None, None, False, "refused", 1),  # no provider reached: not "deleted"
        })
        self.assertIn('"deleted provider"', source("static/js/settings.js"))

    def test_two_providers_with_one_label_stay_apart(self):
        first = self.private(label="Twin")["id"]
        second = self.private(label="Twin")["id"]
        add_row(first)
        add_row(second)
        groups = [g for g in self.usage_today() if g["provider"] == "Twin"]
        self.assertEqual(sorted(g["provider_id"] for g in groups), [first, second])


# ----------------------------------------------------------- context figure


class ContextFloorTests(CrudCase):

    def candidate(self, provider):
        return R._Candidate(provider, R.OPENAI_COMPAT, "assistant", None, b"")

    def smallest(self, task):
        return task.check_inputs({
            name: (["x"] if spec.type == "text_list" else "x")
            for name, spec in task.inputs.items()})

    def fits(self, figure) -> bool:
        """Whether every task's shortest request fits a private
        openai_compat provider with context figure `figure`, on every rung
        (the router's own size check, R2.5)."""
        p = dataclasses.replace(store.provider(self.private()["id"]),
                                context_tokens_set=figure)
        c = self.candidate(p)
        for task in ai.registered_tasks():
            if task.needs:  # the shortest blocks are empty (Router.context_floor)
                task = task.with_context({n: "" for n in task.needs})
            for rung in R.OPENAI_COMPAT.rungs:
                run = R._Run(task, self.smallest(task), 0.0, 2.0)
                if self.router._output_budget(run, c, rung) is None:
                    return False
        return True

    def test_check_the_floor_is_exactly_what_the_size_check_needs(self):
        floor = app_module._context_floor("openai_compat")
        self.assertGreater(floor, store.MIN_CONTEXT_TOKENS)
        self.assertLess(floor, store.DEFAULT_PRIVATE_CONTEXT_TOKENS)  # the default fits
        self.assertTrue(self.fits(floor))
        self.assertFalse(self.fits(floor - 1))  # tight: one less cannot hold them all

    def test_check_a_figure_below_the_floor_is_refused_on_save(self):
        floor = app_module._context_floor("openai_compat")
        pid = self.private()["id"]
        sentence = (f"Must be at least {floor}: the shortest request of every AI "
                    "feature needs that much. Leave it empty for the default.")
        for bad in (store.MIN_CONTEXT_TOKENS, floor - 1):
            with self.subTest(bad=bad):
                before = self.snapshot()
                response = self.patch(pid, {"context_tokens": bad}, expect=400)
                self.assertRefused(response, sentence, "context_tokens")
                self.assertNothingStored(*before)
                response = self.create({"kind": "openai_compat", "label": "Small",
                                        "base_url": PRIVATE_URL, "context_tokens": bad},
                                       expect=400)
                self.assertRefused(response, sentence, "context_tokens")
                self.assertNothingStored(*before)
        self.patch(pid, {"context_tokens": floor})
        self.assertEqual(store.provider(pid).context_tokens, floor)
        self.patch(pid, {"context_tokens": None})  # the default is always fine
        # Gemini sends its whole output limit: a higher floor of its own.
        gemini_floor = app_module._context_floor("gemini")
        self.assertGreater(gemini_floor, floor)
        self.patch(self.gemini.id, {"context_tokens": gemini_floor - 1}, expect=400)
        self.patch(self.gemini.id, {"context_tokens": gemini_floor})
        # The store's own bounds and types still answer first.
        self.assertRefused(self.patch(pid, {"context_tokens": 100}, expect=400),
                           store.CONTEXT_SENTENCE, "context_tokens")
        self.assertRefused(self.patch(pid, {"context_tokens": "2000"}, expect=400),
                           store.CONTEXT_SENTENCE, "context_tokens")
        self.patch(999, {"context_tokens": floor}, expect=404)

    def test_the_form_gets_the_floor_per_kind(self):
        body = self.client.get("/api/ai/providers").get_json()
        self.assertEqual(body["context_tokens_min"], {
            "gemini": app_module._context_floor("gemini"),
            "openai_compat": app_module._context_floor("openai_compat")})

    def test_a_floor_that_cannot_be_computed_falls_back_to_the_store_bound(self):
        with mock.patch.object(self.router, "context_floor", side_effect=RuntimeError("x")):
            self.assertEqual(app_module._context_floor("openai_compat"),
                             store.MIN_CONTEXT_TOKENS)
            self.assertEqual(self.client.get("/api/ai/providers").status_code, 200)

    def test_a_kind_without_an_adapter_has_no_floor(self):
        self.assertIsNone(self.router.context_floor("ollama"))


# ---------------------------------------------------------- URL import


class UrlImportTooLongTests(CrudCase):

    def test_check_the_url_import_has_its_own_too_long_sentence(self):
        with mock.patch.object(ai, "run", side_effect=ai.AIUnavailable("too_long")), \
                mock.patch("app.recipes_scrape.scrape", return_value=None), \
                mock.patch.object(ai_import, "_fetch_main", return_value="A long page"):
            imported = self.client.post("/api/recipes/from-url",
                                        json={"url": "https://example.com/x"},
                                        headers=self.headers)
            generated = self.client.post("/api/recipes/generate", json={"prompt": "soup"},
                                         headers=self.headers)
        self.assertEqual(imported.status_code, 422)
        self.assertEqual(imported.get_json(), {"error": app_module.URL_IMPORT_TOO_LONG})
        self.assertIn("Paste raw text", app_module.URL_IMPORT_TOO_LONG)
        self.assertNotIn("shorter text", app_module.URL_IMPORT_TOO_LONG)
        self.assertEqual((generated.status_code, generated.get_json()),
                         (422, {"error": R.REASONS["too_long"]}))


# -------------------------------------------------------------- labels


class LabelTests(CrudCase):

    def test_a_zwj_is_refused_everywhere_plain_emoji_are_not(self):
        # Owner decision (R2.6 fix round): a zero-width joiner is refused
        # even inside an emoji sequence; two names that look the same must
        # not differ by an invisible character.
        pid = self.private()["id"]
        for label in ("\U0001F373 Kitchen", "Chef \U0001F468\U0001F3FD",
                      "Flag \U0001F3F3\uFE0F"):  # plain, skin tone, VS16
            with self.subTest(label=ascii(label)):
                self.assertEqual(self.patch(pid, {"label": label}).get_json()
                                 ["provider"]["label"], label)
        for label in ("\U0001F468\u200d\U0001F373",        # man + ZWJ + pan
                      "\U0001F468\u200d\U0001F373 Chef",
                      "Pride \U0001F3F3\uFE0F\u200d\U0001F308",
                      "Gem\u200dini", "\u200dGemini x", "Gemini\u200d x",
                      "rtl\u202eoverride", "zero\u200bwidth",
                      "\U0001F468\u200c\U0001F373"):
            with self.subTest(label=ascii(label)):
                self.assertRefused(self.patch(pid, {"label": label}, expect=400),
                                   store.LABEL_SENTENCE, "label")
        self.assertIn("without invisible formatting characters", store.LABEL_SENTENCE)


# --------------------------------------------- provider view and Test


class ViewAndTestSentenceTests(CrudCase):

    def test_the_view_shows_the_rung_and_the_owner_figure(self):
        pid = self.private(context_tokens=8192)["id"]
        view = self.view(pid)
        self.assertEqual(view["rung"], "json_schema")
        self.assertEqual(view["context_tokens_set"], 8192)
        self.assertIsNone(self.view(self.gemini.id)["rung"])
        self.assertIsNone(self.view(self.gemini.id)["context_tokens_set"])

    def test_keyless_sentences_never_speak_of_a_valid_key(self):
        ok = R.TestOutcome("ok")
        self.assertEqual(app_module._test_sentence(ok, False),
                         "Test passed. The server answered and the models exist.")
        self.assertNotIn("key", app_module._test_sentence(ok, False).lower())
        self.assertEqual(app_module._test_sentence(ok, True),
                         "Test passed. The key is valid and the models exist.")
        for status in (401, 403):
            refused = R.TestOutcome("misconfigured", status)
            self.assertEqual(app_module._test_sentence(refused, False),
                             app_module._TEST_NEEDS_KEY)
        self.assertEqual(app_module._test_sentence(R.TestOutcome("odd"), False),
                         "Test failed. Check the provider's settings and try again.")


# ----------------------------------------------------- scripts and pages


class PagesAndScriptsTests(unittest.TestCase):

    def test_the_settings_card_has_every_action(self):
        text = source("static/js/settings.js")
        for needle in ('"/api/ai/providers/order"', 'JSON.stringify({ key: null })',
                       'method: "DELETE"', "confirm(", '"/api/ai/providers"',
                       "suggested_daily_cap", "context_tokens_min",
                       "ends in /v1", "AI_STATE_HELP", "boundary_violation:",
                       "Adding Gemini without a key here", "context_truncated",
                       "UTC days"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_the_add_form_prefills_the_suggested_cap_for_an_https_address(self):
        # The figure (50) is the server's (test_z_ai_provider_crud); this
        # checks the add form writes it into the empty caps inputs of the
        # roles with a model, for an https address, and again after a
        # daily_caps refusal.
        text = source("static/js/settings.js")
        body = re.search(r"const suggestCaps = \(\) => \{(.*?)\n    \};", text, re.S)
        self.assertIsNotNone(body, "suggestCaps() is gone from the add form")
        self.assertRegex(body.group(1), r'if \(models\[role\]\.value\.trim\(\) '
                                        r'&& caps\[role\]\.value === ""\)')
        self.assertIn("caps[role].value = String(listing.suggested_daily_cap);",
                      body.group(1))
        maybe = re.search(r"const maybeSuggest = \(\) => \{(.*?)\n    \};", text, re.S)
        self.assertIsNotNone(maybe)
        self.assertIn(r'/^https:\/\//i.test(baseUrl.value.trim())) suggestCaps();',
                      maybe.group(1))
        self.assertIn('baseUrl.addEventListener("change", maybeSuggest);', text)
        self.assertIn('models[role].addEventListener("change", maybeSuggest)', text)
        self.assertRegex(text, r'e\.data\?\.field === "daily_caps"\) \{\s*suggestCaps\(\);')

    def test_the_wizard_offers_none_local_and_hosted(self):
        page = source("templates/setup.html")
        for value in ("none", "local", "hosted"):
            self.assertIn(f'name="ai_choice" value="{value}"', page)
        self.assertNotIn("only used for translations and recipe parsing", page)
        self.assertIn("generates recipes on request", page)
        self.assertNotIn("GEMINI_API_KEY", page)
        script = source("static/js/wizard.js")
        self.assertIn('"/api/ai/providers"', script)
        self.assertIn("/test`", script)
        self.assertNotIn("Network error", script)
        self.assertNotIn("Network error", source("static/js/settings.js"))

    def test_the_wizard_local_choice_turns_an_enabled_gemini_off(self):
        # Owner rule (R2.6 fix round): "Local server" leaves only the local
        # server enabled. An enabled Gemini is disabled with PATCH
        # {"enabled": false} (an allow-listed setup route), never deleted and
        # its key never touched; a failure shows a fixed sentence and the
        # step does not succeed. "No AI" still writes nothing.
        script = source("static/js/wizard.js")
        save = re.search(r"async function saveAI\(\) \{(.*?)\n  \}\n", script, re.S)
        self.assertIsNotNone(save, "saveAI() is gone from the wizard")
        body = save.group(1)
        local = re.search(r'if \(choice === "local"\) \{(.*?)\} else if \(choice === "hosted"\) \{',
                          body, re.S)
        self.assertIsNotNone(local)
        branch = local.group(1)
        turn_off = re.search(
            r"const gemini = geminiProvider\(\);\s*if \(gemini\?\.enabled\) \{\s*try \{\s*"
            r"const g = await king\.fetchJSON\(`/api/ai/providers/\$\{gemini\.id\}`, \{\s*"
            r'method: "PATCH", body: JSON\.stringify\(\{ enabled: false \}\) \}\);\s*'
            r"rememberProvider\(g\.provider\);\s*\} catch \(e\) \{\s*"
            r"throw new Error\(GEMINI_OFF_FAILED\);\s*\}\s*\}", branch)
        self.assertIsNotNone(turn_off, "the local choice must turn an enabled Gemini off")
        # The local provider is remembered before, so a retry edits it.
        self.assertLess(branch.index("rememberProvider(saved);"), turn_off.start())
        self.assertRegex(script, r'const GEMINI_OFF_FAILED =\s*"The local server is saved, '
                                 r'but Gemini could not be turned off')
        self.assertNotIn('method: "DELETE"', script)
        self.assertNotIn("key: null", script)
        # "No AI" writes nothing: only the local and hosted branches save.
        self.assertNotRegex(body, r'choice === "none"')
        self.assertEqual(body.count("king.fetchJSON("), 5)
        self.assertNotRegex(body, r'\n    \} else \{')  # no third branch

    def test_entry_points_offer_the_path_without_ai(self):
        recipes = source("static/js/recipes.js")
        self.assertIn("king.generateTask()", recipes)  # R3.6: the task the route runs
        self.assertIn('king.aiTask("recipe_import_page")', recipes)
        self.assertIn("option.disabled = !ready", recipes)
        self.assertIn('$("genGoBtn").disabled = !ready', recipes)
        today = source("static/js/today.js")
        self.assertEqual(today.count("Or generate one with AI."), 1)
        self.assertIn('task.state === "ready") slot.textContent = " Or generate one with AI."',
                      today)
        self.assertIn('king.aiTask("translate_terms")', source("static/js/settings.js"))
        app_js = source("static/js/app.js")
        self.assertIn("king.NETWORK_ERROR", app_js)
        self.assertNotRegex(app_js, r"new Error\([^)]*`HTTP \$\{")

    def test_the_card_has_the_nutrition_model_field(self):
        js = source("static/js/settings.js")
        self.assertIn('dataset: { field: "nutrition_model" }', js)
        self.assertIn("payload.nutrition_model = nutritionModel.value.trim() || null;", js)
        self.assertIn('p.kind !== "gemini" && p.locality !== "hosted"', js)
        self.assertRegex(js, r'AI_NUTRITION_MODEL_HINT =\s*"[^;]*Press Test after changing it')

    def test_the_service_worker_cache_is_bumped(self):
        self.assertRegex(source("static/sw.js"), r'^const VERSION = "5\.0\.0";\nconst CACHE = "king-static-" \+ VERSION;')


if __name__ == "__main__":
    unittest.main()
