"""R2.4: provider CRUD and keys (final plan §3.2, §3.3, §3.4, §3.6, Release 2
step 4 and its Check; owner decisions of 2026-12-10 and 2026-12-15).

- POST /api/ai/providers (gemini | openai_compat), DELETE
  /api/ai/providers/<id>, POST /api/ai/providers/order, and the R2.4 fields
  of PATCH /api/ai/providers/<id> (label, base_url, context_tokens, key);
- keys: AI_PROVIDER_<n>_API_KEY / GEMINI_API_KEY through settings.py's
  persist_env path (app.env at 0600, every other line kept), the
  character rule, {set, length} only, explicit removal (`"key": null`),
  delete writes the empty line, a new provider never inherits a key;
- classification on save outside any transaction, the unresolvable and
  refused sentences, nothing stored;
- the hosted-caps rule on create, enable, model add, cap removal and URL
  change, with the suggested 50;
- Gemini deletable, not re-created by a restart (db.init()), re-addable
  once; a fresh install still gets it;
- with every provider deleted AI is off and the app works;
- the context figure (settings_kv, per provider) and the portable export;
- the nutrition model (4.3.0: settings_kv, per provider, private only).

No network: names resolve through FakeDns; nothing is sent to a provider.
Generic example hosts and addresses only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import io
import json
import logging
import os
import socket
import sqlite3
import stat
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns, nxdomain  # noqa: E402  (tests/_fake_dns.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import httpx

import config

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import ai
import app as app_module
import data_portability
import db
import settings as app_settings
from ai import boundary as B
from ai import router as R
from ai import store
from app import app as flask_app
from extensions import limiter

NAME = "llm-gw.internal"
PRIVATE_URL = f"http://{NAME}:8080/v1"
PRIVATE_V4 = "172.18.0.5"
HOSTED_URL = "https://llm.example/v1"          # FakeDns: *.example is global
SENTINEL_NAME = "exportsentinel-gw.internal"
SENTINEL_URL = f"http://{SENTINEL_NAME}:8080/v1"
KEY = "sk-crud-key_0123456789.ABCDEF~!%&()*+,-./:;<=>?@[]^_{|}"  # fake fixture  gitleaks:allow
OTHER_KEY = "sk-crud-other-key-9876543210"  # fake fixture  gitleaks:allow
GEMINI_KEY = "AIzaTEST-crud-key-0123456789abcdef"  # fake fixture  gitleaks:allow
SECRET_LINE = "SECRET_KEY=unit-test-secret-key-not-for-production"
ENV_BEFORE = (f"# app.env written by a test\n{SECRET_LINE}\n"
              "TRUSTED_HOSTS=localhost,127.0.0.1\nGEMINI_API_KEY=\n")
TASKS = ("recipe_generate", "recipe_import_page", "translate_terms")


def env_path() -> Path:
    return Path(config.APP_ENV_PATH)


def env_text() -> str:
    return env_path().read_text(encoding="utf-8")


def env_lines() -> dict[str, str]:
    """app.env as a restarted container's Compose would read it."""
    out = {}
    for line in env_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            out[name] = value
    return out


def reset_database() -> None:
    db.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    env_path().parent.mkdir(parents=True, exist_ok=True)
    env_path().write_text(ENV_BEFORE, encoding="utf-8")
    os.chmod(env_path(), 0o600)
    db.init()
    db.mark_setup_completed()


def provider_rows() -> list[dict]:
    return [dict(r) for r in db._conn().execute(
        "SELECT * FROM ai_providers ORDER BY id").fetchall()]


def kv_rows() -> list[dict]:
    return [dict(r) for r in db._conn().execute(
        "SELECT key, value_json FROM settings_kv ORDER BY key").fetchall()]


class CrudCase(unittest.TestCase):

    def setUp(self):
        reset_database()
        self._overlay = dict(app_settings._overlay)
        app_settings.set_env({"GEMINI_API_KEY": ""})
        self.addCleanup(self._restore_overlay)
        limiter.reset()
        self.addCleanup(limiter.reset)
        self.dns = FakeDns({NAME: [PRIVATE_V4], SENTINEL_NAME: ["10.0.0.7"]})
        self.sent: list[httpx.Request] = []
        self.router = R.Router(resolver=self.dns, keys=R._configured_key,
                               http_transport=httpx.MockTransport(self._never))
        patcher = mock.patch.object(R, "_default", self.router)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}
        self.gemini = next(p for p in store.providers(enabled_only=False)
                           if p.kind == "gemini")

    def _restore_overlay(self):
        with app_settings._lock:
            app_settings._overlay.clear()
            app_settings._overlay.update(self._overlay)

    def _never(self, request):
        self.sent.append(request)
        raise AssertionError("no request may reach a provider here")

    # -- requests

    def create(self, body, expect=201):
        response = self.client.post("/api/ai/providers", json=body, headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response

    def patch(self, provider_id, body, expect=200):
        response = self.client.patch(f"/api/ai/providers/{provider_id}", json=body,
                                     headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response

    def delete(self, provider_id, expect=200):
        response = self.client.delete(f"/api/ai/providers/{provider_id}",
                                      headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response

    def order(self, body, expect=200):
        response = self.client.post("/api/ai/providers/order", json=body,
                                    headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response

    def listed(self) -> list[dict]:
        response = self.client.get("/api/ai/providers")
        self.assertEqual(response.status_code, 200)
        return response.get_json()["providers"]

    def view(self, provider_id) -> dict:
        return next(p for p in self.listed() if p["id"] == provider_id)

    def status(self) -> dict:
        return self.client.get("/api/ai/status").get_json()["tasks"]

    def private(self, **extra) -> dict:
        body = {"kind": "openai_compat", "label": "Home server",
                "base_url": PRIVATE_URL, "models": {"fast": "assistant"}, **extra}
        return self.create(body).get_json()["provider"]

    def assertRefused(self, response, message, field=None):
        expected = {"error": message}
        if field:
            expected["field"] = field
        self.assertEqual(response.get_json(), expected)

    def assertNothingStored(self, rows_before, env_before, kv_before):
        self.assertEqual(provider_rows(), rows_before)
        self.assertEqual(env_text(), env_before)
        self.assertEqual(kv_rows(), kv_before)

    def snapshot(self):
        return provider_rows(), env_text(), kv_rows()


# ------------------------------------------------------------------- keys


class KeyRuleTests(unittest.TestCase):

    def test_the_character_rule(self):
        for good in (KEY, "a", "x" * app_settings.MAX_KEY_LENGTH, GEMINI_KEY):
            with self.subTest(good=good[:20]):
                self.assertTrue(app_settings.valid_key(good))
        for bad in ("", "has space", "tab\tkey", "line\nbreak", "cr\rkey",
                    "quote'key", 'quote"key', "back`tick", "hash#key",
                    "dollar$key", "back\\slash", "café", "nul\0key",
                    "del\x7fkey", "nbsp key", "x" * (app_settings.MAX_KEY_LENGTH + 1),
                    None, 5, b"bytes"):
            with self.subTest(bad=repr(bad)[:20]):
                self.assertFalse(app_settings.valid_key(bad))

    def test_provider_key_names(self):
        self.assertEqual(app_settings.provider_key_name("gemini", 7), "GEMINI_API_KEY")
        self.assertEqual(app_settings.provider_key_name("openai_compat", 7),
                         "AI_PROVIDER_7_API_KEY")
        for bad in (0, -1, True, "7", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                app_settings.provider_key_name("openai_compat", bad)
        for name in ("GEMINI_API_KEY", "AI_PROVIDER_1_API_KEY", "AI_PROVIDER_42_API_KEY"):
            self.assertTrue(app_settings.is_provider_key_name(name), name)
        for name in ("SECRET_KEY", "AI_PROVIDER_0_API_KEY", "AI_PROVIDER_01_API_KEY",
                     "AI_PROVIDER__API_KEY", "AI_PROVIDER_1_API_KEY\n", "gemini_api_key",
                     None):
            self.assertFalse(app_settings.is_provider_key_name(name), name)

    def test_set_provider_key_refuses_other_names_and_bad_values(self):
        reset_database()
        before = env_text()
        with self.assertRaises(ValueError):
            app_settings.set_provider_key("SECRET_KEY", "x")
        with self.assertRaises(ValueError) as cm:
            app_settings.set_provider_key("AI_PROVIDER_3_API_KEY", "bad key")
        self.assertEqual(str(cm.exception), app_settings.KEY_INVALID)
        self.assertEqual(env_text(), before)


class KeyFileTests(CrudCase):

    def test_check_a_key_round_trips_through_app_env_at_0600(self):
        with self.assertLogs(level="DEBUG") as logs:
            response = self.create({"kind": "openai_compat", "label": "Home server",
                                    "base_url": PRIVATE_URL, "key": f"  {KEY}\n"})
        provider = response.get_json()["provider"]
        name = f"AI_PROVIDER_{provider['id']}_API_KEY"
        self.assertEqual(provider["key"], {"set": True, "length": len(KEY)})
        lines = env_text().splitlines()
        # Every other line kept, in place; the key line appended.
        self.assertEqual(lines[:4], ENV_BEFORE.splitlines())
        self.assertEqual(lines[4:], [f"{name}={KEY}"])
        self.assertEqual(stat.S_IMODE(os.stat(env_path()).st_mode), 0o600)
        self.assertEqual(app_settings.get(name), KEY)
        # A new key replaces the line; removal empties it (Decision 8).
        self.patch(provider["id"], {"key": OTHER_KEY})
        self.assertEqual(env_lines()[name], OTHER_KEY)
        self.assertEqual(env_text().count(f"{name}="), 1)
        self.assertNotIn(KEY, env_text())
        response = self.patch(provider["id"], {"key": None})
        self.assertEqual(response.get_json()["provider"]["key"], {"set": False, "length": 0})
        self.assertIn(f"\n{name}=\n", env_text())
        self.assertEqual(env_lines()[name], "")
        self.assertEqual(app_settings.get(name), "")
        self.assertEqual(env_text().splitlines()[:4], ENV_BEFORE.splitlines())
        self.assertEqual(env_lines()["SECRET_KEY"], SECRET_LINE.split("=", 1)[1])
        self.assertEqual(stat.S_IMODE(os.stat(env_path()).st_mode), 0o600)
        # Never in a response nor in the log.
        self.patch(provider["id"], {"key": KEY})
        bodies = [response.get_data(as_text=True)]
        for path in ("/api/ai/providers", "/api/settings", "/api/ai/status",
                     "/api/ai/usage", "/api/data/export.json"):
            bodies.append(self.client.get(path).get_data(as_text=True))
        for body in bodies:
            self.assertNotIn(KEY, body)
            self.assertNotIn(KEY[:12], body)
        self.assertEqual(self.view(provider["id"])["key"], {"set": True, "length": len(KEY)})
        self.assertNotIn(KEY[:12], "\n".join(r.getMessage() for r in logs.records))

    def test_check_get_returns_only_set_and_length(self):
        pid = self.private(key=KEY)["id"]
        app_settings.set_env({"GEMINI_API_KEY": GEMINI_KEY})
        response = self.client.get("/api/ai/providers")
        text = response.get_data(as_text=True)
        self.assertNotIn(KEY[:12], text)
        self.assertNotIn(GEMINI_KEY[:12], text)
        views = {p["id"]: p for p in response.get_json()["providers"]}
        self.assertEqual(views[pid]["key"], {"set": True, "length": len(KEY)})
        self.assertEqual(views[self.gemini.id]["key"],
                         {"set": True, "length": len(GEMINI_KEY)})
        for view in views.values():
            self.assertNotIn("value", view["key"])
            self.assertTrue(all(not isinstance(v, str) or KEY not in v
                                for v in view.values()))

    def test_check_bad_key_characters_are_rejected_and_nothing_written(self):
        pid = self.private()["id"]
        for bad in ("has space", "quote'key", 'dq"key', "hash#key", "dollar$key",
                    "back\\slash", "café", "line\nbreak-inside", "tick`key", 7, ["k"]):
            with self.subTest(bad=repr(bad)[:20]):
                before = self.snapshot()
                response = self.create({"kind": "openai_compat", "label": "X",
                                        "base_url": PRIVATE_URL, "key": bad}, expect=400)
                self.assertRefused(response, app_settings.KEY_INVALID, "key")
                self.assertNothingStored(*before)
                # The PATCH applies nothing, not even the other fields.
                response = self.patch(pid, {"label": "Renamed", "key": bad}, expect=400)
                self.assertRefused(response, app_settings.KEY_INVALID, "key")
                self.assertNothingStored(*before)
                if isinstance(bad, str):
                    self.assertNotIn(bad, response.get_data(as_text=True))
        for empty in ("", "   "):
            with self.subTest(empty=empty):
                response = self.patch(pid, {"key": empty}, expect=400)
                self.assertRefused(response, app_module.AI_KEY_EMPTY, "key")

    def test_the_old_secrets_route_is_gone_and_writes_nothing(self):
        # Removed in 4.0.0 (plan H7, R2.6): keys go through /api/ai/providers.
        before = env_text()
        response = self.client.patch("/api/settings/secrets",
                                     json={"GEMINI_API_KEY": GEMINI_KEY},
                                     headers=self.headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(env_text(), before)

    def test_check_delete_then_create_never_gives_the_old_key(self):
        first = self.private(key=KEY)
        name = f"AI_PROVIDER_{first['id']}_API_KEY"
        self.delete(first["id"])
        self.assertEqual(env_lines()[name], "")
        self.assertEqual(app_settings.get(name), "")
        self.assertNotIn(KEY, env_text())
        # A stale line for the next id (e.g. app.env kept across a database
        # reset) is emptied too: the new provider starts with no key.
        next_id = db._conn().execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'ai_providers'").fetchone()[0] + 1
        stale = f"AI_PROVIDER_{next_id}_API_KEY"
        app_settings.persist_env({stale: OTHER_KEY})
        app_settings.set_env({stale: OTHER_KEY})
        second = self.private()
        self.assertEqual(second["id"], next_id)
        self.assertGreater(second["id"], first["id"])  # AUTOINCREMENT
        self.assertEqual(second["key"], {"set": False, "length": 0})
        self.assertEqual(env_lines()[stale], "")
        self.assertEqual(env_lines()[name], "")
        # The same for Gemini: deleting empties GEMINI_API_KEY, re-adding
        # starts without a key.
        self.patch(self.gemini.id, {"key": GEMINI_KEY})
        self.assertEqual(env_lines()["GEMINI_API_KEY"], GEMINI_KEY)
        self.delete(self.gemini.id)
        self.assertEqual(env_lines()["GEMINI_API_KEY"], "")
        readded = self.create({"kind": "gemini"}).get_json()["provider"]
        self.assertEqual(readded["key"], {"set": False, "length": 0})
        self.assertEqual(env_text().count("GEMINI_API_KEY="), 1)

    def test_check_explicit_removal_empties_the_gemini_key_line(self):
        self.patch(self.gemini.id, {"key": GEMINI_KEY})
        self.assertEqual(env_lines()["GEMINI_API_KEY"], GEMINI_KEY)
        self.assertEqual(self.status()["recipe_generate"]["state"], "ready")
        self.patch(self.gemini.id, {"key": None})
        self.assertEqual(env_lines()["GEMINI_API_KEY"], "")
        self.assertIn("\nGEMINI_API_KEY=\n", env_text())
        self.assertEqual(self.view(self.gemini.id)["state"], "no_key")
        self.assertEqual(self.status()["recipe_generate"]["reason"], "not_configured")
        self.assertEqual(env_lines()["SECRET_KEY"], SECRET_LINE.split("=", 1)[1])

    def test_a_failed_key_write_creates_nothing(self):
        before_rows = provider_rows()
        with mock.patch.object(app_settings, "persist_env", return_value=False):
            response = self.create({"kind": "openai_compat", "label": "X",
                                    "base_url": PRIVATE_URL, "key": KEY}, expect=500)
            self.assertRefused(response, app_module.AI_KEY_NOT_SAVED)
            self.assertEqual(provider_rows(), before_rows)
            # Delete: nothing is deleted when the empty line cannot be written.
            response = self.delete(self.gemini.id, expect=500)
            self.assertEqual(len(provider_rows()), 1)

    def test_check_the_key_line_is_written_before_the_row_is_committed(self):
        # R2.5 (review #35): no window in which a committed, enabled
        # provider exists while its key line N may still hold a stale key
        # (app.env kept across a database restore or reset). The line is
        # written inside the creating transaction: another connection does
        # not see the row yet, and the stale value is already replaced.
        next_id = db._conn().execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'ai_providers'").fetchone()[0] + 1
        stale = f"AI_PROVIDER_{next_id}_API_KEY"
        app_settings.persist_env({stale: OTHER_KEY})
        app_settings.set_env({stale: OTHER_KEY})
        seen = []
        real = app_settings.set_provider_key

        def spy(name, value):
            other = sqlite3.connect(config.DB_PATH)
            try:
                visible = other.execute("SELECT COUNT(*) FROM ai_providers WHERE id = ?",
                                        (next_id,)).fetchone()[0]
            finally:
                other.close()
            seen.append((name, visible))
            return real(name, value)
        with mock.patch.object(app_settings, "set_provider_key", spy):
            created = self.private()
        self.assertEqual(created["id"], next_id)
        self.assertEqual(seen, [(stale, 0)])  # written while uncommitted
        self.assertEqual(env_lines()[stale], "")
        self.assertEqual(created["key"], {"set": False, "length": 0})

    def test_a_crash_while_writing_the_key_line_leaves_no_provider(self):
        # A failure that is not a clean False (the process dying while the
        # line is written, simulated by an exception) rolls the row back:
        # no provider exists that could use a stale line.
        before_rows, before_kv = provider_rows(), kv_rows()
        next_id = db._conn().execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'ai_providers'").fetchone()[0] + 1
        stale = f"AI_PROVIDER_{next_id}_API_KEY"
        app_settings.persist_env({stale: OTHER_KEY})
        with mock.patch.object(app_settings, "set_provider_key",
                               side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.client.post("/api/ai/providers", headers=self.headers, json={
                "kind": "openai_compat", "label": "Home server",
                "base_url": PRIVATE_URL, "models": {"fast": "assistant"},
                "context_tokens": 8192})
        self.assertEqual(provider_rows(), before_rows)
        self.assertEqual(kv_rows(), before_kv)  # the context figure too
        # The next create gets the id and writes its own line first.
        created = self.private()
        self.assertEqual(created["id"], next_id)
        self.assertEqual(env_lines()[stale], "")


# ----------------------------------------------------------------- create


class CreateTests(CrudCase):

    def test_a_private_provider_by_name(self):
        provider = self.create({
            "kind": "openai_compat", "label": "  Home server ",
            "base_url": f"  {PRIVATE_URL} ", "enabled": True,
            "models": {"fast": "assistant", "quality": "org/model:7b"},
        }).get_json()["provider"]
        row = provider_rows()[-1]
        self.assertEqual((row["kind"], row["label"], row["base_url"], row["address_class"]),
                         ("openai_compat", "Home server", PRIVATE_URL, "private"))
        self.assertEqual((row["enabled"], row["priority"]), (1, self.gemini.priority + 1))
        self.assertEqual((row["model_fast"], row["model_quality"], row["model_vision"]),
                         ("assistant", "org/model:7b", None))
        self.assertIsNone(row["local_confirmed_at"])
        self.assertIsNone(row["boundary_violation_at"])
        self.assertEqual((provider["locality"], provider["base_url"]), ("private", PRIVATE_URL))
        self.assertEqual(provider["context_tokens"], store.DEFAULT_PRIVATE_CONTEXT_TOKENS)
        # R2.5 routes openai_compat: the provider's breaker starts closed.
        self.assertEqual(provider["state"], "closed")
        self.assertEqual(self.dns.calls, [NAME])
        self.assertEqual(self.sent, [])

    def test_an_openai_compat_provider_alone_serves_its_roles(self):
        # R2.5: an OpenAI-compatible provider is routed; with a model for
        # the fast role only, the fast tasks are ready through it and the
        # quality task (generation) is off.
        self.private(key=KEY)
        self.delete(self.gemini.id)
        status = self.status()
        for name in ("recipe_import_page", "translate_terms"):
            self.assertEqual(ai.available(name),
                             R.Availability("ready", None, "Home server"))
            self.assertEqual((status[name]["state"], status[name]["provider"]),
                             ("ready", "Home server"))
        self.assertEqual(ai.available("recipe_generate"),
                         R.Availability("off", "not_configured"))
        self.assertEqual(self.sent, [])  # status asks nothing of the provider

    def test_check_an_unresolvable_base_url_answers_400_and_stores_nothing(self):
        for answer in (nxdomain(), ["0.0.0.0"], ["::"],
                       socket.gaierror(socket.EAI_AGAIN, "SERVFAIL")):
            with self.subTest(answer=repr(answer)[:30]):
                self.dns.table[NAME] = answer
                before = self.snapshot()
                response = self.create({"kind": "openai_compat", "label": "Home",
                                        "base_url": PRIVATE_URL, "key": KEY,
                                        "context_tokens": 8192}, expect=400)
                self.assertRefused(response, B.UNRESOLVABLE_SENTENCE, "base_url")
                self.assertNothingStored(*before)
                self.assertEqual(B.UNRESOLVABLE_SENTENCE,
                                 "The address could not be resolved; save again when "
                                 "the server is reachable.")

    def test_a_refused_base_url_answers_its_sentence(self):
        for url, code in (("http://llm.example/v1", "https_required"),
                          ("http://169.254.1.1/v1", "address_not_allowed"),
                          ("ftp://10.0.0.1/v1", "scheme"),
                          ("http://u:p@10.0.0.1/v1", "userinfo"),
                          ("http://10.0.0.1/v1?x=1", "query_or_fragment")):
            with self.subTest(url=url):
                before = self.snapshot()
                response = self.create({"kind": "openai_compat", "label": "X",
                                        "base_url": url}, expect=400)
                self.assertRefused(response, B.REFUSED_SENTENCES[code], "base_url")
                self.assertNothingStored(*before)

    def test_the_lookup_runs_outside_any_transaction(self):
        seen = []

        def answer():
            # The database must be writable by another connection while the
            # name is looked up: no write lock held (a lookup can wait 5 s).
            other = sqlite3.connect(config.DB_PATH, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                seen.append("unlocked")
            finally:
                other.close()
            return [PRIVATE_V4]
        self.dns.table[NAME] = answer
        pid = self.private()["id"]
        self.dns.table["llm-gw2.internal"] = answer
        self.patch(pid, {"base_url": "http://llm-gw2.internal:8080/v1", "priority": 5})
        self.assertEqual(seen, ["unlocked", "unlocked"])
        with db.tx(), self.assertRaises(RuntimeError):
            store.create_provider({"kind": "openai_compat", "label": "X",
                                   "base_url": PRIVATE_URL}, resolver=self.dns)

    def test_create_validation(self):
        cases = [
            ({"kind": "ollama", "label": "X", "base_url": PRIVATE_URL},
             store.KIND_SENTENCE, "kind"),
            ({"label": "X", "base_url": PRIVATE_URL}, store.KIND_SENTENCE, "kind"),
            ({"kind": "openai_compat", "label": "X"}, store.BASE_URL_REQUIRED, "base_url"),
            ({"kind": "openai_compat", "label": "X", "base_url": "  "},
             store.BASE_URL_REQUIRED, "base_url"),
            ({"kind": "openai_compat", "label": "X", "base_url": 5},
             B.REFUSED_SENTENCES["bad_url"], "base_url"),
            ({"kind": "openai_compat", "label": "X",
              "base_url": "http://10.0.0.1/" + "v" * 2100},
             B.REFUSED_SENTENCES["bad_url"], "base_url"),
            ({"kind": "gemini", "base_url": HOSTED_URL}, store.BASE_URL_FIXED, "base_url"),
            ({"kind": "openai_compat", "base_url": PRIVATE_URL}, store.LABEL_SENTENCE, "label"),
            ({"kind": "openai_compat", "label": "", "base_url": PRIVATE_URL},
             store.LABEL_SENTENCE, "label"),
            ({"kind": "openai_compat", "label": "x" * 61, "base_url": PRIVATE_URL},
             store.LABEL_SENTENCE, "label"),
            ({"kind": "openai_compat", "label": "two\nlines", "base_url": PRIVATE_URL},
             store.LABEL_SENTENCE, "label"),
            ({"kind": "openai_compat", "label": "rtl‮override", "base_url": PRIVATE_URL},
             store.LABEL_SENTENCE, "label"),
            ({"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL,
              "enabled": "yes"}, "Must be true or false.", "enabled"),
            ({"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL,
              "priority": 0}, "Must be a whole number from 1 to 1000.", "priority"),
            ({"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL,
              "models": {"fast": "bad model"}}, "Not a valid model name.", "models.fast"),
            ({"kind": "gemini", "models": {"fast": "org/model"}},
             "Not a valid model name.", "models.fast"),
            ({"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL,
              "daily_caps": {"fast": -1}},
             f"Must be a whole number from 0 to {store.MAX_DAILY_CAP}, or empty for no cap.",
             "daily_caps.fast"),
            ({"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL,
              "local_confirmed_at": "now"}, app_module.AI_CREATE_FIELDS, None),
            ({"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL,
              "address_class": "private"}, app_module.AI_CREATE_FIELDS, None),
        ]
        for body, message, field in cases:
            with self.subTest(body=body):
                before = self.snapshot()
                response = self.create(body, expect=400)
                self.assertRefused(response, message, field)
                self.assertNothingStored(*before)
        for body in ([], "x", None):
            with self.subTest(body=body):
                self.create(body, expect=400)

    def test_writes_need_the_csrf_headers(self):
        body = {"kind": "openai_compat", "label": "X", "base_url": PRIVATE_URL}
        before = self.snapshot()
        for headers in ({"X-CSRF-Token": self.headers["X-CSRF-Token"]},
                        {"X-Requested-With": "XMLHttpRequest"},
                        {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": "wrong"}):
            with self.subTest(headers=sorted(headers)):
                for method, path, payload in (
                        ("POST", "/api/ai/providers", body),
                        ("PATCH", f"/api/ai/providers/{self.gemini.id}", {"key": None}),
                        ("DELETE", f"/api/ai/providers/{self.gemini.id}", None),
                        ("POST", "/api/ai/providers/order", {"ids": [self.gemini.id]})):
                    response = self.client.open(path, method=method, json=payload,
                                                headers=headers)
                    self.assertEqual(response.status_code, 403, (method, path))
        self.assertNothingStored(*before)

    def test_create_is_limited_to_30_an_hour(self):
        for i in range(30):
            self.create({"kind": "openai_compat", "label": f"P{i}", "base_url": PRIVATE_URL,
                         "enabled": False})
        response = self.create({"kind": "openai_compat", "label": "P31",
                                "base_url": PRIVATE_URL}, expect=429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})


# ------------------------------------------------------------------- caps


class HostedCapsTests(CrudCase):

    def test_check_enabling_a_hosted_provider_without_caps_answers_400(self):
        self.assertIn("50", store.HOSTED_NEEDS_CAPS)
        self.assertEqual(store.SUGGESTED_DAILY_CAP, 50)
        self.assertEqual(self.client.get("/api/ai/providers").get_json()
                         ["suggested_daily_cap"], 50)
        hosted = {"kind": "openai_compat", "label": "Paid", "base_url": HOSTED_URL,
                  "models": {"fast": "small", "quality": "large"}, "key": KEY}
        # 1. create enabled without a cap for every served role
        for caps in (None, {"fast": 50}, {"fast": 50, "quality": None}):
            with self.subTest(create=caps):
                before = self.snapshot()
                body = dict(hosted, **({"daily_caps": caps} if caps else {}))
                response = self.create(body, expect=400)
                self.assertRefused(response, store.HOSTED_NEEDS_CAPS, "daily_caps")
                self.assertNothingStored(*before)
        # Disabled it can be created; with caps it can be enabled.
        pid = self.create(dict(hosted, enabled=False)).get_json()["provider"]["id"]
        # 2. enable later
        before = self.snapshot()
        response = self.patch(pid, {"enabled": True}, expect=400)
        self.assertRefused(response, store.HOSTED_NEEDS_CAPS, "daily_caps")
        self.assertNothingStored(*before)
        self.patch(pid, {"enabled": True, "daily_caps": {"fast": 50, "quality": 50}})
        self.assertTrue(store.provider(pid).enabled)
        # 3. add a model for a role without a cap
        before = self.snapshot()
        response = self.patch(pid, {"models": {"vision": "large"}}, expect=400)
        self.assertRefused(response, store.HOSTED_NEEDS_CAPS, "daily_caps")
        self.assertNothingStored(*before)
        self.patch(pid, {"models": {"vision": "large"}, "daily_caps": {"vision": 0}})
        # 4. remove a cap of a served role
        before = self.snapshot()
        response = self.patch(pid, {"daily_caps": {"quality": None}}, expect=400)
        self.assertRefused(response, store.HOSTED_NEEDS_CAPS, "daily_caps")
        self.assertNothingStored(*before)
        # Removing the model and its cap together is fine; disabling always is.
        self.patch(pid, {"models": {"quality": None}, "daily_caps": {"quality": None}})
        self.patch(pid, {"enabled": False, "daily_caps": {"fast": None}})
        self.assertFalse(store.provider(pid).enabled)

    def test_a_private_provider_moved_to_a_hosted_address_needs_caps(self):
        pid = self.private()["id"]
        before = self.snapshot()
        response = self.patch(pid, {"base_url": HOSTED_URL}, expect=400)
        self.assertRefused(response, store.HOSTED_NEEDS_CAPS, "daily_caps")
        self.assertNothingStored(*before)
        provider = self.patch(pid, {"base_url": HOSTED_URL,
                                    "daily_caps": {"fast": 50}}).get_json()["provider"]
        self.assertEqual((provider["locality"], provider["base_url"]), ("hosted", HOSTED_URL))
        self.assertIsNone(provider["context_tokens"])  # hosted default

    def test_private_and_gemini_providers_need_no_caps(self):
        self.private(daily_caps={"fast": None})
        self.patch(self.gemini.id, {"daily_caps": {"fast": None, "quality": None},
                                    "models": {"vision": "gemini-2.5-flash"}})
        self.create({"kind": "openai_compat", "label": "LAN", "base_url": "http://10.0.0.1/v1",
                     "models": {"fast": "m", "quality": "m", "vision": "m"}})


# ------------------------------------------------------- base URL edit


class BaseUrlEditTests(CrudCase):

    def test_changing_the_base_url_reclassifies_and_clears(self):
        pid = self.private()["id"]
        stamp = "2026-12-15T00:00:00+00:00"
        db._conn().execute(
            "UPDATE ai_providers SET local_confirmed_at = ?, local_confirmed_url = ?, "
            "boundary_violation_at = ? WHERE id = ?", (stamp, PRIVATE_URL, stamp, pid))
        self.assertEqual(self.view(pid)["state"], "boundary_violation")
        before = store.provider(pid)
        provider = self.patch(pid, {"base_url": " http://10.0.0.1:8080/v1 "}).get_json()["provider"]
        after = store.provider(pid)
        self.assertEqual((after.base_url, after.address_class), ("http://10.0.0.1:8080/v1",
                                                                 "private"))
        self.assertIsNone(after.local_confirmed_at)
        self.assertIsNone(after.local_confirmed_url)
        self.assertIsNone(after.boundary_violation_at)
        self.assertGreater(after.updated_at, before.updated_at)
        self.assertEqual(provider["base_url"], "http://10.0.0.1:8080/v1")

    def test_an_unresolvable_edit_changes_nothing(self):
        pid = self.private()["id"]
        self.dns.table["llm-gw2.internal"] = nxdomain()
        before = self.snapshot()
        response = self.patch(pid, {"base_url": "http://llm-gw2.internal/v1",
                                    "label": "Renamed", "key": KEY}, expect=400)
        self.assertRefused(response, B.UNRESOLVABLE_SENTENCE, "base_url")
        self.assertNothingStored(*before)

    def test_the_label_and_an_unknown_provider(self):
        pid = self.private()["id"]
        self.assertEqual(self.patch(pid, {"label": "  Kitchen box "}).get_json()
                         ["provider"]["label"], "Kitchen box")
        self.assertEqual(self.patch(self.gemini.id, {"label": "Google"}).get_json()
                         ["provider"]["label"], "Google")
        for method, path, body in (("PATCH", "/api/ai/providers/999", {"label": "X"}),
                                   ("PATCH", "/api/ai/providers/999", {"key": None}),
                                   ("DELETE", "/api/ai/providers/999", None)):
            with self.subTest(method=method, body=body):
                before = self.snapshot()
                response = self.client.open(path, method=method, json=body,
                                            headers=self.headers)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json(),
                                 {"error": app_module.AI_PROVIDER_NOT_FOUND})
                self.assertNothingStored(*before)
        self.assertRefused(self.patch(pid, {}, expect=400), store.NOTHING_TO_CHANGE)
        self.assertRefused(self.client.delete(f"/api/ai/providers/{pid}",
                                              json={"force": True}, headers=self.headers),
                           app_module.AI_DELETE_NO_BODY)


# ------------------------------------------------------------------ order


class OrderTests(CrudCase):

    def test_check_a_full_list_sets_priorities_in_order(self):
        a = self.private(label="A")["id"]
        b = self.private(label="B")["id"]
        g = self.gemini.id
        response = self.order({"ids": [b, g, a]})
        self.assertEqual([p["id"] for p in response.get_json()["providers"]], [b, g, a])
        self.assertEqual([(p["id"], p["priority"]) for p in self.listed()],
                         [(b, 1), (g, 2), (a, 3)])
        self.assertEqual([p.id for p in store.providers(enabled_only=False)], [b, g, a])

    def test_check_unknown_missing_and_repeated_ids_are_refused(self):
        a = self.private(label="A")["id"]
        g = self.gemini.id
        for body in ({"ids": [a]}, {"ids": [a, g, 999]}, {"ids": [a, g, g]},
                     {"ids": [a, a]}, {"ids": []}, {"ids": [str(a), g]},
                     {"ids": [a, True]}, {"ids": [a, float(g)]}, {"ids": None},
                     {"ids": {"a": a}}, {"ids": [a, g], "extra": 1}, {}, {"order": [a, g]}):
            with self.subTest(body=body):
                before = self.snapshot()
                response = self.order(body, expect=400)
                self.assertRefused(response, store.ORDER_SENTENCE, "ids")
                self.assertNothingStored(*before)
        self.order([a, g], expect=400)

    def test_an_empty_list_with_no_provider(self):
        self.delete(self.gemini.id)
        self.assertEqual(self.order({"ids": []}).get_json(), {"ok": True, "providers": []})


# ----------------------------------------------------------------- Gemini


class GeminiDeletionTests(CrudCase):

    def restart(self):
        """What a new process does at start-up: a new connection, db.init()."""
        db.close_thread_conn()
        db.init()

    def gemini_rows(self):
        return [r for r in provider_rows() if r["kind"] == "gemini"]

    def test_check_a_deleted_gemini_stays_deleted_after_a_restart(self):
        self.delete(self.gemini.id)
        self.assertEqual(self.gemini_rows(), [])
        self.restart()
        self.assertEqual(self.gemini_rows(), [])
        self.restart()
        self.assertEqual(self.gemini_rows(), [])
        self.assertEqual(self.listed(), [])

    def test_check_gemini_can_be_added_back_once(self):
        self.delete(self.gemini.id)
        provider = self.create({"kind": "gemini", "key": GEMINI_KEY}).get_json()["provider"]
        self.assertGreater(provider["id"], self.gemini.id)
        self.assertEqual((provider["label"], provider["kind"], provider["locality"],
                          provider["base_url"]), ("Gemini", "gemini", "hosted", None))
        self.assertEqual(provider["models"], {"fast": db.GEMINI_MODEL_FAST,
                                              "quality": db.GEMINI_MODEL_QUALITY,
                                              "vision": None})
        self.assertEqual(provider["daily_caps"], {"fast": 1200, "quality": 40, "vision": None})
        self.assertEqual(env_lines()["GEMINI_API_KEY"], GEMINI_KEY)
        self.assertEqual(self.status()["recipe_generate"]["state"], "ready")
        before = self.snapshot()
        response = self.create({"kind": "gemini", "label": "Second"}, expect=400)
        self.assertRefused(response, store.GEMINI_EXISTS, "kind")
        self.assertNothingStored(*before)
        self.restart()
        self.assertEqual(len(self.gemini_rows()), 1)

    def test_a_fresh_install_still_gets_the_gemini_row(self):
        reset_database()
        rows = self.gemini_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["daily_cap_fast"], rows[0]["daily_cap_quality"]),
                         (1200, 40))
        self.restart()
        self.assertEqual(len(self.gemini_rows()), 1)


# ------------------------------------------------------------------ no AI


class NoAIAtAllTests(CrudCase):

    def test_check_deleting_every_provider_leaves_ai_off_and_the_app_working(self):
        self.patch(self.gemini.id, {"key": GEMINI_KEY})
        self.private(key=KEY)
        for p in self.listed():
            self.delete(p["id"])
        self.assertEqual(self.listed(), [])
        for name, task in self.status().items():
            # A personal task (R3.4's self-test) is off for want of a
            # confirmed local server: local_ai_required, never a failure.
            reason = "local_ai_required" if task["privacy"] == "personal" else "not_configured"
            self.assertEqual((task["state"], task["reason"]), ("off", reason), name)
            self.assertEqual(ai.available(name).state, "off")
        generated = self.client.post("/api/recipes/generate", json={"prompt": "leek soup"},
                                     headers=self.headers)
        self.assertEqual(generated.status_code, 503)
        self.assertEqual(generated.get_json(), {"error": R.REASONS["not_configured"]})
        created = self.client.post("/api/recipes", json={
            "name": "Plain rice", "source": "manual", "servings": 1,
            "steps": ["Boil the rice."], "ingredients": [],
            "accept_incomplete_nutrition": True}, headers=self.headers)
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        for path in ("/today", "/week", "/recipes", "/settings",
                     "/api/recipes", "/api/pantry", "/api/settings", "/api/ai/usage",
                     "/api/ai/providers", "/api/data/export.json"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertEqual(self.sent, [])


# ---------------------------------------------------- context and export


class ContextFigureTests(CrudCase):

    def test_stored_per_provider_with_class_defaults(self):
        pid = self.private(context_tokens=8192)["id"]
        self.assertEqual(store.provider(pid).context_tokens, 8192)
        self.assertEqual(self.view(pid)["context_tokens"], 8192)
        self.assertEqual(self.view(pid)["context_tokens_default"], 4096)
        self.assertEqual(db.kv_get(store.context_kv_key(pid)), 8192)
        self.assertEqual(store.context_kv_key(pid), f"ai_provider_{pid}_context_tokens")
        # null: back to the class default, the kv row gone.
        self.patch(pid, {"context_tokens": None})
        self.assertEqual(store.provider(pid).context_tokens, 4096)
        self.assertIsNone(store.provider(pid).context_tokens_set)
        self.assertIsNone(db.kv_get(store.context_kv_key(pid)))
        # Hosted: no figure by default; one can be set.
        self.assertIsNone(store.provider(self.gemini.id).context_tokens)
        self.patch(self.gemini.id, {"context_tokens": 1_000_000})
        self.assertEqual(store.provider(self.gemini.id).context_tokens, 1_000_000)
        # Bounds and types.
        for bad in (511, 10_000_001, "4096", True, 4096.0, [4096]):
            with self.subTest(bad=bad):
                before = self.snapshot()
                response = self.patch(pid, {"context_tokens": bad}, expect=400)
                self.assertRefused(response, store.CONTEXT_SENTENCE, "context_tokens")
                self.assertNothingStored(*before)
        # R2.6: the least figure is what the shortest request of every task
        # needs (tests/test_z_ai_settings_cards.py); 512 is below it.
        floor = app_module._context_floor("openai_compat")
        self.assertGreater(floor, store.MIN_CONTEXT_TOKENS)
        self.patch(pid, {"context_tokens": 512}, expect=400)
        self.patch(pid, {"context_tokens": floor})
        self.patch(pid, {"context_tokens": 10_000_000})
        # A hand-edited value is ignored, not trusted.
        db.kv_set(store.context_kv_key(pid), "lots")
        self.assertEqual(store.provider(pid).context_tokens, 4096)
        # Deleting the provider deletes its figure.
        self.patch(pid, {"context_tokens": 9000})
        self.delete(pid)
        self.assertIsNone(db.kv_get(store.context_kv_key(pid)))

    def test_the_breaker_sees_a_context_change_as_a_settings_change(self):
        before = store.provider(self.gemini.id).updated_at
        self.patch(self.gemini.id, {"context_tokens": 32768})
        self.assertGreater(store.provider(self.gemini.id).updated_at, before)


class NutritionModelTests(CrudCase):
    """4.3.0: the nutrition model, a settings_kv row per provider, private
    providers only."""

    def hosted(self, **extra) -> int:
        body = {"kind": "openai_compat", "label": "Paid", "base_url": HOSTED_URL,
                "models": {"fast": "small"}, "daily_caps": {"fast": 50}, **extra}
        return self.create(body).get_json()["provider"]["id"]

    def test_stored_with_the_provider_and_shown(self):
        pid = self.private(nutrition_model="gemma3:12b")["id"]
        self.assertEqual(store.provider(pid).nutrition_model, "gemma3:12b")
        self.assertEqual(self.view(pid)["nutrition_model"], "gemma3:12b")
        self.assertEqual(db.kv_get(store.nutrition_model_kv_key(pid)), "gemma3:12b")
        self.assertEqual(store.nutrition_model_kv_key(pid),
                         f"ai_provider_{pid}_nutrition_model")
        # null and "" remove it.
        for empty in (None, ""):
            with self.subTest(empty=empty):
                self.patch(pid, {"nutrition_model": "gemma3:12b"})
                self.assertEqual(self.view(pid)["nutrition_model"], "gemma3:12b")
                self.patch(pid, {"nutrition_model": empty})
                self.assertIsNone(db.kv_get(store.nutrition_model_kv_key(pid)))
                self.assertIsNone(self.view(pid)["nutrition_model"])
                self.assertIsNone(store.provider(pid).nutrition_model)
        # Deleting the provider deletes it.
        self.patch(pid, {"nutrition_model": "gemma3:12b"})
        self.delete(pid)
        self.assertIsNone(db.kv_get(store.nutrition_model_kv_key(pid)))

    def test_bad_names_are_refused(self):
        pid = self.private()["id"]
        for bad in ("a b", "x?y", 5, True, ["m"], "x" * 129):
            with self.subTest(bad=bad):
                before = self.snapshot()
                response = self.patch(pid, {"nutrition_model": bad}, expect=400)
                self.assertRefused(response, "Not a valid model name.", "nutrition_model")
                self.assertNothingStored(*before)
                before = self.snapshot()
                response = self.create({"kind": "openai_compat", "label": "Other",
                                        "base_url": PRIVATE_URL,
                                        "nutrition_model": bad}, expect=400)
                self.assertRefused(response, "Not a valid model name.", "nutrition_model")
                self.assertNothingStored(*before)

    def test_private_only(self):
        self.assertEqual(store.NUTRITION_MODEL_PRIVATE, (
            "Only a provider on your own network can have a nutrition model. "
            "Clear the nutrition model first to use an internet address."))
        # Gemini is hosted.
        before = self.snapshot()
        response = self.patch(self.gemini.id, {"nutrition_model": "m"}, expect=400)
        self.assertRefused(response, store.NUTRITION_MODEL_PRIVATE, "nutrition_model")
        self.assertNothingStored(*before)
        # A hosted openai_compat cannot be created with one, enabled or not.
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                before = self.snapshot()
                response = self.create({
                    "kind": "openai_compat", "label": "Paid", "base_url": HOSTED_URL,
                    "models": {"fast": "small"}, "daily_caps": {"fast": 50},
                    "enabled": enabled, "nutrition_model": "m"}, expect=400)
                self.assertRefused(response, store.NUTRITION_MODEL_PRIVATE,
                                   "nutrition_model")
                self.assertNothingStored(*before)
        # A disabled hosted provider cannot be given one either.
        hid = self.hosted(enabled=False)
        before = self.snapshot()
        response = self.patch(hid, {"nutrition_model": "m"}, expect=400)
        self.assertRefused(response, store.NUTRITION_MODEL_PRIVATE, "nutrition_model")
        self.assertNothingStored(*before)
        # A private provider with one cannot move to a hosted address, even
        # with the caps a hosted provider needs.
        pid = self.private(nutrition_model="gemma3:12b")["id"]
        before = self.snapshot()
        response = self.patch(pid, {"base_url": HOSTED_URL, "daily_caps": {"fast": 50}},
                              expect=400)
        self.assertRefused(response, store.NUTRITION_MODEL_PRIVATE, "nutrition_model")
        self.assertNothingStored(*before)
        before = self.snapshot()
        with self.assertRaises(store.InvalidChange) as caught:
            store.set_base_url(pid, HOSTED_URL, resolver=self.dns)
        self.assertEqual((caught.exception.field, caught.exception.message),
                         ("nutrition_model", store.NUTRITION_MODEL_PRIVATE))
        self.assertNothingStored(*before)
        # Cleared in the same save, the move is accepted.
        provider = self.patch(pid, {"base_url": HOSTED_URL, "daily_caps": {"fast": 50},
                                    "nutrition_model": None}).get_json()["provider"]
        self.assertEqual((provider["locality"], provider["nutrition_model"]),
                         ("hosted", None))
        self.assertIsNone(db.kv_get(store.nutrition_model_kv_key(pid)))

    def test_saving_it_is_a_settings_change(self):
        pid = self.private(nutrition_model="m1")["id"]
        before = store.provider(pid).updated_at
        self.patch(pid, {"nutrition_model": "m2"})
        self.assertGreater(store.provider(pid).updated_at, before)
        self.assertEqual(store.provider(pid).nutrition_model, "m2")

    def test_a_stray_value_on_a_hosted_row_is_harmless(self):
        # A hand-written row on a hosted provider (the store never writes
        # one): other changes can still be saved; the router sends the fast
        # model (tests/test_z_ai_router.py).
        hid = self.hosted()
        db.kv_set(store.nutrition_model_kv_key(hid), "stray")
        provider = self.patch(hid, {"label": "Renamed"}).get_json()["provider"]
        self.assertEqual(provider["label"], "Renamed")
        self.patch(hid, {"daily_caps": {"fast": 40}})
        self.assertEqual(store.provider(hid).daily_cap("fast"), 40)


class ExportTests(CrudCase):

    def test_check_a_sentinel_base_url_is_absent_from_the_portable_export(self):
        pid = self.create({"kind": "openai_compat", "label": "SENTINEL-LABEL-box",
                           "base_url": SENTINEL_URL, "context_tokens": 7777,
                           "nutrition_model": "sentinel-model",
                           "key": KEY}).get_json()["provider"]["id"]
        self.assertEqual(store.provider(pid).base_url, SENTINEL_URL)
        self.assertEqual(db.kv_get(store.context_kv_key(pid)), 7777)
        self.assertEqual(db.kv_get(store.nutrition_model_kv_key(pid)), "sentinel-model")
        payload = data_portability.portable_payload()
        kv_keys = [r["key"] for r in payload["tables"]["settings_kv"]]
        self.assertTrue(kv_keys)  # the household settings are still exported
        self.assertFalse([k for k in kv_keys if k.startswith("ai_provider_")])
        self.assertIn("AI provider settings", payload["privacy"]["excluded"])
        bodies = [json.dumps(payload),
                  self.client.get("/api/data/export.json").get_data(as_text=True)]
        archive = data_portability.portable_csv_zip_bytes()
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            bodies.extend(z.read(n).decode("utf-8") for n in z.namelist())
        for body in bodies:
            self.assertNotIn(SENTINEL_NAME, body)
            self.assertNotIn("SENTINEL-LABEL", body)
            self.assertNotIn("_context_tokens", body)
            self.assertNotIn("sentinel-model", body)
            self.assertNotIn("_nutrition_model", body)
            self.assertNotIn(KEY[:12], body)

    def test_the_export_prefix_is_the_store_prefix(self):
        self.assertIn(store.CONTEXT_KV_PREFIX, data_portability.PRIVATE_SETTING_PREFIXES)
        self.assertFalse([k for k in db.KV_DEFAULTS
                          if k.startswith(data_portability.PRIVATE_SETTING_PREFIXES)])


if __name__ == "__main__":
    unittest.main()
