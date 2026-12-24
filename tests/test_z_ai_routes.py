"""R1.8: AI routes and Settings (final plan §4 Release 1 step 8, §3.2, §3.8).

- GET /api/ai/status: per task ready / offline / off from ai.available,
  the "Sent to:" provider, a store error answered with a fixed sentence;
- GET /api/ai/usage: AI activity by task, provider label, locality,
  privacy, status and refusal reason (busy rows included), caps used today;
- GET /api/ai/providers: stored providers, key as a boolean only;
- PATCH /api/ai/providers/<id>: enabled, priority, models, daily_caps
  (R2.4 adds label, base_url, context_tokens and key: see
  tests/test_z_ai_provider_crud.py), each validated, a refused change
  answering 400; a saved change bumps updated_at and clears
  `misconfigured`;
- POST /api/ai/providers/<id>/test: saved key only, nothing in the body,
  fixed sentences, rate-limited, a pass resets the breaker;
- the key source's warning is throttled (a polled status route);
- /api/recipes/from-url answers busy / cap_reached with their sentences;
- AI state never enters /health; the export's `excluded` note; the log
  redaction list; the Settings template and scripts.

A fake Gemini behind httpx.MockTransport under the real router and
transport; no network. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import sys
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns  # noqa: E402  (tests/_fake_dns.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import httpx

import config

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import db
import settings as app_settings
import ai
import app as app_module
import data_portability
from ai import router as R
from ai import store
from app import app as flask_app
from extensions import limiter
from recipes import ai_import

REPO = Path(__file__).resolve().parents[1]
KEY = "AIzaTEST-routes-key-0123456789abcdef"  # fake fixture  gitleaks:allow
UPSTREAM = "UPSTREAM-SENTINEL detailed provider text"
TASKS = {"recipe_generate", "recipe_import_page", "translate_terms",
         "ingredient_normalize", "nutrition_estimate", "nutrition_pick"}
OK_PROBE = {"totalTokens": 1}


def reset_database() -> None:
    db.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    Path(config.APP_ENV_PATH).parent.mkdir(parents=True, exist_ok=True)
    Path(config.APP_ENV_PATH).write_text("", encoding="utf-8")
    db.init()
    db.mark_setup_completed()


class _Body(httpx.SyncByteStream):
    """An unread body, as from a real connection (ai/transport.py streams)."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data


def streamed(status: int, body, headers=None) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "application/json",
                                           **(headers or {})},
                          stream=_Body(json.dumps(body).encode()))


class Upstream:
    """A provider stand-in: answers `reply(request)` and records requests."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply = lambda request: streamed(200, OK_PROBE)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply(request)


class RoutesTestCase(unittest.TestCase):

    def setUp(self):
        reset_database()
        app_settings.set_env({"GEMINI_API_KEY": ""})
        self.addCleanup(app_settings.set_env, {"GEMINI_API_KEY": ""})
        limiter.reset()
        self.addCleanup(limiter.reset)
        self.upstream = Upstream()
        self.router = R.Router(resolver=FakeDns(), keys=R._configured_key,
                               http_transport=httpx.MockTransport(self.upstream))
        patcher = mock.patch.object(R, "_default", self.router)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest",
                        "X-CSRF-Token": token}
        self.gemini = next(p for p in store.providers(enabled_only=False)
                           if p.kind == "gemini")

    def set_key(self, key: str = KEY) -> None:
        app_settings.set_env({"GEMINI_API_KEY": key})

    def post(self, path, body=None):
        return self.client.post(path, json={} if body is None else body,
                                headers=self.headers)

    def patch(self, body, provider_id=None):
        pid = self.gemini.id if provider_id is None else provider_id
        return self.client.patch(f"/api/ai/providers/{pid}", json=body,
                                 headers=self.headers)

    def status(self):
        response = self.client.get("/api/ai/status")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["tasks"]

    def misconfigure(self, key: str = KEY) -> None:
        """Open the Gemini breaker as `misconfigured` for its current row
        and key, as a 401 at run time would."""
        provider = store.provider(self.gemini.id)
        self.router.breaker.record(provider.id, R._fingerprint(provider, key),
                                   "misconfigured")

    def row(self) -> dict:
        return dict(db._conn().execute(
            "SELECT * FROM ai_providers WHERE id = ?", (self.gemini.id,)).fetchone())


# ------------------------------------------------------------------ status


class StatusTests(RoutesTestCase):

    def test_check_no_key_every_task_is_off(self):
        tasks = self.status()
        self.assertLessEqual(TASKS, set(tasks))
        for name, task in tasks.items():
            with self.subTest(name):
                # A personal task (R3.4's self-test) needs a confirmed local
                # server: off with local_ai_required whatever the key.
                reason = ("local_ai_required" if task["privacy"] == "personal"
                          else "not_configured")
                self.assertEqual(task["state"], "off")
                self.assertEqual(task["reason"], reason)
                self.assertEqual(task["message"], R.REASONS[reason])
                self.assertIsNone(task["provider"])
        self.assertEqual(self.upstream.requests, [])

    def test_with_a_key_every_task_is_ready_and_names_the_provider(self):
        self.set_key()
        tasks = self.status()
        for name in TASKS:
            with self.subTest(name):
                self.assertEqual(tasks[name]["state"], "ready")
                self.assertIsNone(tasks[name]["reason"])
                self.assertEqual(tasks[name]["provider"], "Gemini")
        self.assertEqual(tasks["recipe_generate"]["role"], "quality")
        self.assertEqual(tasks["recipe_generate"]["daily_cap"], 5)
        self.assertIsNone(tasks["translate_terms"]["daily_cap"])  # UNLIMITED
        self.assertEqual(self.upstream.requests, [])  # no network I/O

    def test_misconfigured_reads_offline(self):
        self.set_key()
        self.misconfigure()
        tasks = self.status()
        self.assertEqual(tasks["recipe_generate"]["state"], "offline")
        self.assertEqual(tasks["recipe_generate"]["reason"], "all_failed")

    def test_a_disabled_provider_is_off(self):
        self.set_key()
        self.assertEqual(self.patch({"enabled": False}).status_code, 200)
        self.assertEqual(self.status()["recipe_generate"]["state"], "off")

    def test_a_store_error_is_a_fixed_sentence(self):
        for error in (sqlite3.OperationalError("database is locked " + UPSTREAM),
                      sqlite3.DatabaseError("file is not a database " + UPSTREAM)):
            with self.subTest(type(error).__name__), \
                    mock.patch.object(store, "providers", side_effect=error), \
                    self.assertLogs(level="DEBUG") as logs:
                response = self.client.get("/api/ai/status")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.get_json(),
                             {"error": app_module.AI_STATUS_UNAVAILABLE})
            self.assertNotIn("SENTINEL", "\n".join(r.getMessage() for r in logs.records))


# --------------------------------------------------------- key source log


class KeySourceWarningTests(unittest.TestCase):
    """A raising key source is logged at most once per provider per
    KEY_WARNING_INTERVAL_S, and again at once after it recovered."""

    def setUp(self):
        reset_database()
        self.now = 1000.0
        self.failing = True

        def keys(provider):
            if self.failing:
                raise RuntimeError("key source broke " + KEY)
            return KEY
        self.router = R.Router(resolver=FakeDns(), keys=keys, clock=lambda: self.now)

    def warnings(self, calls: int) -> list[str]:
        logger = logging.getLogger("king-of-meal-prep.ai.router")
        with self.assertLogs(logger, level="DEBUG") as logs:
            logger.debug("marker")  # assertLogs needs at least one record
            for _ in range(calls):
                self.router.available("recipe_generate")
        return [r.getMessage() for r in logs.records
                if r.getMessage().startswith("ai key source failed")]

    def test_a_polled_status_logs_once_per_interval(self):
        self.assertEqual(len(self.warnings(50)), 1)
        self.now += R.KEY_WARNING_INTERVAL_S - 1
        self.assertEqual(self.warnings(5), [])
        self.now += 2
        self.assertEqual(len(self.warnings(5)), 1)

    def test_a_recovery_resets_the_throttle(self):
        self.assertEqual(len(self.warnings(3)), 1)
        self.failing = False
        self.assertEqual(self.warnings(1), [])
        self.assertEqual(self.router.available("recipe_generate").state, "ready")
        self.failing = True
        self.assertEqual(len(self.warnings(3)), 1)

    def test_the_warning_never_carries_the_exception_text(self):
        messages = self.warnings(1)
        self.assertEqual(messages, [f"ai key source failed for provider "
                                    f"{store.providers()[0].id}"])
        self.assertEqual(self.router.available("recipe_generate").reason,
                         "not_configured")


# ------------------------------------------------------------------- usage


# UsageTests pin the clocks of the route and of ai.store here, 1 ms
# before a UTC midnight weeks away from the real clock (review #60).
USAGE_NOW = datetime(2026, 11, 30, 23, 59, 59, 999000, tzinfo=timezone.utc)


def pinned_datetime(at: datetime) -> type:
    """A datetime class whose now() is always `at` (to patch a module's
    `datetime`); everything else is the real class."""
    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz is not None else at.replace(tzinfo=None)
    return Pinned


def add_row(*, task="recipe_generate", status="ok", provider_id=None,
            provider_kind="gemini", locality="hosted", model="gemini-2.5-pro",
            error_code=None, ts=None, run_id=None, in_t=None, out_t=None,
            role="quality"):
    # The store's clock: pinned in UsageTests, the real one elsewhere.
    ts = ts or store.datetime.now(timezone.utc)
    db._conn().execute(
        "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
        "provider_id, provider_kind, locality, model, status, error_code, "
        "input_tokens, output_tokens) "
        "VALUES (?, ?, 1, ?, ?, 'generic', ?, ?, ?, ?, ?, ?, ?, ?)",
        (ts.isoformat(), run_id or f"r{datetime.now().timestamp()}-{status}-{task}",
         task, role, provider_id, provider_kind, locality, model, status,
         error_code, in_t, out_t),
    )


class UsageTests(RoutesTestCase):

    def setUp(self):
        super().setUp()
        for module in (app_module, store):
            patcher = mock.patch.object(module, "datetime", pinned_datetime(USAGE_NOW))
            patcher.start()
            self.addCleanup(patcher.stop)

    def usage(self):
        response = self.client.get("/api/ai/usage")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def test_groups_by_task_provider_locality_and_status(self):
        gid = self.gemini.id
        add_row(provider_id=gid, in_t=10, out_t=20, run_id="a")
        add_row(provider_id=gid, in_t=1, out_t=2, run_id="b")
        add_row(provider_id=gid, status="error", error_code="server_error", run_id="c")
        add_row(status="refused", provider_kind="none", locality="none", model="",
                error_code="busy", run_id="d")
        add_row(status="refused", provider_kind="none", locality="none", model="",
                error_code="cap_reached", run_id="e")
        add_row(provider_id=gid, status="started", run_id="f")  # in flight
        add_row(task="translate", provider_id=gid, model="gemini-2.5-flash",
                role="fast", ts=USAGE_NOW - timedelta(days=8),
                run_id="legacy-7")
        body = self.usage()
        self.assertEqual(set(body), {"today", "week", "month", "ledger", "tasks",
                                     "providers"})
        today = {(g["task"], g["provider"], g["locality"], g["status"], g["reason"]):
                 (g["n"], g["in_t"], g["out_t"]) for g in body["today"]}
        self.assertEqual({(g["provider"], g["provider_id"], g["provider_deleted"])
                          for g in body["today"]},
                         {("Gemini", gid, False), (None, None, False)})
        self.assertEqual(today, {
            ("recipe_generate", "Gemini", "hosted", "ok", None): (2, 11, 22),
            ("recipe_generate", "Gemini", "hosted", "error", None): (1, 0, 0),
            ("recipe_generate", None, "none", "refused", "busy"): (1, 0, 0),
            ("recipe_generate", None, "none", "refused", "cap_reached"): (1, 0, 0),
        })
        for group in body["today"]:
            self.assertEqual(set(group), {"task", "provider_id", "provider",
                                          "provider_deleted", "provider_kind",
                                          "locality", "privacy", "status",
                                          "reason", "n", "in_t", "out_t"})
            self.assertEqual(group["privacy"], "generic")
        self.assertEqual(len(body["week"]), 4)
        self.assertIn(("translate", "Gemini", "ok"),
                      {(g["task"], g["provider"], g["status"]) for g in body["month"]})
        tasks = {t["task"]: t for t in body["tasks"]}
        # ok runs a, b and the started run f count against the cap.
        self.assertEqual(tasks["recipe_generate"]["runs_today"], 3)
        self.assertEqual(tasks["recipe_generate"]["daily_cap"], 5)
        self.assertIsNone(tasks["translate_terms"]["daily_cap"])
        providers = {(p["label"], p["role"]): p for p in body["providers"]}
        self.assertEqual(providers[("Gemini", "quality")]["used_today"], 3)
        self.assertEqual(providers[("Gemini", "quality")]["daily_cap"], 40)
        self.assertEqual(providers[("Gemini", "fast")]["daily_cap"], 1200)

    def test_a_store_error_is_a_fixed_sentence(self):
        with mock.patch.object(store, "activity",
                               side_effect=sqlite3.OperationalError(UPSTREAM)):
            response = self.client.get("/api/ai/usage")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": app_module.AI_SETTINGS_UNAVAILABLE})

    def test_a_legacy_row_shows_under_the_gemini_provider_today(self):
        # The /api/llm/budget alias went in 4.0.0 (plan H7); a migrated
        # legacy row is in AI activity.
        add_row(task="translate", provider_id=self.gemini.id, model="gemini-2.5-flash",
                role="fast", run_id="legacy-1", in_t=12, out_t=34)
        self.assertEqual(self.client.get("/api/llm/budget").status_code, 404)
        today = self.usage()["today"]
        self.assertIn(("translate", "Gemini", 1, 12, 34),
                      {(g["task"], g["provider"], g["n"], g["in_t"], g["out_t"])
                       for g in today})


# --------------------------------------------------------------- providers


class ProvidersTests(RoutesTestCase):

    def providers(self):
        response = self.client.get("/api/ai/providers")
        self.assertEqual(response.status_code, 200)
        return response, response.get_json()["providers"]

    def test_lists_the_provider_with_a_key_flag_never_the_key(self):
        _, providers = self.providers()
        self.assertEqual(len(providers), 1)
        p = providers[0]
        self.assertEqual(set(p), {"id", "label", "kind", "base_url", "locality",
                                  "enabled", "priority", "models", "daily_caps",
                                  "context_tokens", "context_tokens_set",
                                  "context_tokens_default", "nutrition_model",
                                  "key", "key_set", "state", "rung",
                                  "local_confirmed", "local_confirmed_at"})
        self.assertIsNone(p["nutrition_model"])
        self.assertIsNone(p["rung"])  # Gemini has no structured-output ladder
        self.assertEqual((p["local_confirmed"], p["local_confirmed_at"]), (False, None))
        self.assertEqual(p["key"], {"set": False, "length": 0})
        self.assertIsNone(p["base_url"])
        self.assertIsNone(p["context_tokens"])  # hosted: no check by default
        self.assertEqual((p["label"], p["kind"], p["locality"], p["enabled"]),
                         ("Gemini", "gemini", "hosted", True))
        self.assertEqual(p["models"], {"fast": "gemini-2.5-flash",
                                       "quality": "gemini-2.5-pro", "vision": None})
        self.assertEqual(p["daily_caps"], {"fast": 1200, "quality": 40, "vision": None})
        self.assertIs(p["key_set"], False)
        self.assertEqual(p["state"], "no_key")
        self.set_key()
        response, providers = self.providers()
        self.assertIs(providers[0]["key_set"], True)
        self.assertEqual(providers[0]["key"], {"set": True, "length": len(KEY)})
        self.assertEqual(providers[0]["state"], "closed")
        self.assertNotIn(KEY, response.get_data(as_text=True))
        self.assertNotIn(KEY[:12], response.get_data(as_text=True))

    def test_a_blank_key_is_not_set(self):
        self.set_key("   ")
        self.assertIs(self.providers()[1][0]["key_set"], False)

    def test_a_store_error_is_a_fixed_sentence(self):
        with mock.patch.object(store, "providers",
                               side_effect=sqlite3.OperationalError(UPSTREAM)):
            response = self.client.get("/api/ai/providers")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SENTINEL", response.get_data(as_text=True))


class PatchTests(RoutesTestCase):

    def test_changes_the_allowed_fields(self):
        before = self.row()
        response = self.patch({
            "enabled": False, "priority": 3,
            "models": {"quality": "gemini-2.5-flash", "vision": "gemini-2.5-flash"},
            "daily_caps": {"quality": 10, "fast": None},
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        after = self.row()
        self.assertEqual((after["enabled"], after["priority"]), (0, 3))
        self.assertEqual((after["model_fast"], after["model_quality"], after["model_vision"]),
                         ("gemini-2.5-flash", "gemini-2.5-flash", "gemini-2.5-flash"))
        self.assertEqual((after["daily_cap_fast"], after["daily_cap_quality"],
                          after["daily_cap_vision"]), (None, 10, None))
        self.assertGreater(after["updated_at"], before["updated_at"])
        provider = response.get_json()["provider"]
        self.assertEqual(provider["priority"], 3)
        self.assertIs(provider["enabled"], False)
        # Clearing a model with null or "".
        self.assertEqual(self.patch({"models": {"vision": ""}}).status_code, 200)
        self.assertIsNone(self.row()["model_vision"])
        self.assertEqual(self.patch({"models": {"vision": None}}).status_code, 200)

    def test_every_change_bumps_updated_at(self):
        frozen = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        stamps = []
        for _ in range(3):
            store.update_provider(self.gemini.id, {"priority": 1}, now=frozen)
            stamps.append(self.row()["updated_at"])
        self.assertEqual(len(set(stamps)), 3)
        self.assertEqual(stamps, sorted(stamps))

    def test_anything_else_is_refused_with_a_fixed_sentence(self):
        # R2.4: label, base_url, context_tokens and key joined the edit
        # (tests/test_z_ai_provider_crud.py); refused writes answer 400.
        fixed = app_module.AI_EDIT_FIELDS
        for body in ({"kind": "openai_compat"}, {"GEMINI_API_KEY": KEY},
                     {"local_confirmed_at": "2026-12-09"},
                     {"address_class": "private"}, {"id": 5},
                     {"enabled": True, "kind": "openai_compat", "key": KEY}):
            with self.subTest(body=list(body)):
                before = self.row()
                response = self.patch(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(), {"error": fixed})
                self.assertEqual(self.row(), before)
                self.assertNotIn(KEY, response.get_data(as_text=True))
        # Gemini's address is fixed.
        before = self.row()
        response = self.patch({"base_url": "https://example.test/v1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": store.BASE_URL_FIXED,
                                               "field": "base_url"})
        self.assertEqual(self.row(), before)

    def test_every_field_is_validated(self):
        bad = [
            ({"enabled": "yes"}, "enabled"), ({"enabled": 1}, "enabled"),
            ({"enabled": None}, "enabled"),
            ({"priority": 0}, "priority"), ({"priority": 1001}, "priority"),
            ({"priority": True}, "priority"), ({"priority": 1.5}, "priority"),
            ({"priority": "2"}, "priority"), ({"priority": 2.0}, "priority"),
            ({"priority": 10 ** 30}, "priority"),
            ({"models": "gemini-2.5-pro"}, "models"), ({"models": {}}, "models"),
            ({"models": ["fast"]}, "models"),
            ({"models": {"turbo": "x"}}, "models"),
            ({"models": {"fast": "bad model"}}, "models.fast"),
            ({"models": {"fast": "../models"}}, "models.fast"),
            ({"models": {"fast": "a?key=1"}}, "models.fast"),
            ({"models": {"fast": "org/model"}}, "models.fast"),  # not a Gemini id
            ({"models": {"fast": "m:tag"}}, "models.fast"),
            ({"models": {"fast": "x" * 129}}, "models.fast"),
            ({"models": {"quality": 123}}, "models.quality"),
            ({"daily_caps": {"fast": -1}}, "daily_caps.fast"),
            ({"daily_caps": {"fast": 1.5}}, "daily_caps.fast"),
            ({"daily_caps": {"fast": True}}, "daily_caps.fast"),
            ({"daily_caps": {"fast": "5"}}, "daily_caps.fast"),
            ({"daily_caps": {"vision": 10 ** 7}}, "daily_caps.vision"),
            ({"daily_caps": {"slow": 1}}, "daily_caps"),
            ({"daily_caps": {"fast": 5}, "priority": 0}, "priority"),
        ]
        for body, field in bad:
            with self.subTest(body=body):
                before = self.row()
                response = self.patch(body)
                self.assertEqual(response.status_code, 400,
                                 response.get_data(as_text=True))
                self.assertEqual(response.get_json().get("field"), field)
                self.assertEqual(self.row(), before)  # nothing written
        for body in ({}, [], "x", None):
            with self.subTest(body=body):
                response = self.patch(body)
                self.assertEqual(response.status_code, 400)

    def test_bounds_are_accepted(self):
        for body in ({"priority": 1}, {"priority": 1000},
                     {"daily_caps": {"fast": 0}},
                     {"daily_caps": {"fast": store.MAX_DAILY_CAP}},
                     {"models": {"fast": "gemini-2.5-flash-lite"}}):
            with self.subTest(body=body):
                self.assertEqual(self.patch(body).status_code, 200)

    def test_an_unknown_provider_is_404(self):
        response = self.patch({"enabled": True}, provider_id=999)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"error": app_module.AI_PROVIDER_NOT_FOUND})

    def test_a_saved_change_clears_misconfigured(self):
        self.set_key()
        self.misconfigure()
        self.assertEqual(self.status()["recipe_generate"]["state"], "offline")
        # Even saving the same value is a settings change for the breaker.
        self.assertEqual(self.patch({"priority": self.gemini.priority}).status_code, 200)
        self.assertEqual(self.status()["recipe_generate"]["state"], "ready")

    def test_a_store_error_is_a_fixed_sentence(self):
        for error in (sqlite3.OperationalError("database is locked " + UPSTREAM),
                      sqlite3.DatabaseError("file is not a database " + UPSTREAM),
                      sqlite3.IntegrityError("CHECK constraint failed " + UPSTREAM)):
            with self.subTest(type(error).__name__), \
                    mock.patch.object(store, "update_provider", side_effect=error), \
                    self.assertLogs(level="DEBUG") as logs:
                response = self.patch({"enabled": True})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.get_json(),
                             {"error": app_module.AI_SETTINGS_UNAVAILABLE})
            self.assertNotIn("SENTINEL", "\n".join(r.getMessage() for r in logs.records))


# -------------------------------------------------------------------- test


class ProviderTestRouteTests(RoutesTestCase):

    def run_test(self, body=None, provider_id=None, *, reset_limit=True):
        if reset_limit:
            limiter.reset()
        pid = self.gemini.id if provider_id is None else provider_id
        return self.post(f"/api/ai/providers/{pid}/test", body)

    def test_no_key(self):
        response = self.run_test()
        self.assertEqual(response.get_json(), {"ok": False, "message": "No key set."})
        self.assertEqual(self.upstream.requests, [])

    def test_a_pass_tests_the_saved_key_and_every_model(self):
        self.set_key()
        response = self.run_test()
        self.assertEqual(response.get_json(),
                         {"ok": True, "message": "Test passed. The key is valid and the models exist."})
        self.assertEqual([str(r.url).rsplit("/", 1)[1] for r in self.upstream.requests],
                         ["gemini-2.5-flash:countTokens", "gemini-2.5-pro:countTokens"])
        for request in self.upstream.requests:
            self.assertEqual(request.headers["x-goog-api-key"], KEY)
        self.assertNotIn(KEY, response.get_data(as_text=True))

    def test_the_body_takes_nothing_no_url_no_key(self):
        self.set_key()
        for body in ({"url": "https://evil.example/v1"}, {"key": "AIzaOTHER"},
                     {"base_url": "http://10.0.0.1"}, [], "x"):
            with self.subTest(body=body):
                response = self.run_test(body)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.get_json(),
                                 {"error": "The test takes no parameters."})
        self.assertEqual(self.upstream.requests, [])

    def test_an_unknown_provider_is_404(self):
        response = self.run_test(provider_id=4242)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"error": app_module.AI_PROVIDER_NOT_FOUND})

    def test_a_pass_resets_the_breaker_and_clears_misconfigured(self):
        self.set_key()
        self.misconfigure()
        self.assertEqual(self.status()["recipe_generate"]["state"], "offline")
        self.upstream.reply = lambda request: streamed(403, {})
        self.assertFalse(self.run_test().get_json()["ok"])
        self.assertEqual(self.status()["recipe_generate"]["state"], "offline")
        self.upstream.reply = lambda request: streamed(200, OK_PROBE)
        self.assertTrue(self.run_test().get_json()["ok"])
        self.assertEqual(self.status()["recipe_generate"]["state"], "ready")

    def test_a_disabled_provider_can_still_be_tested(self):
        self.set_key()
        self.patch({"enabled": False})
        self.assertTrue(self.run_test().get_json()["ok"])

    def test_upstream_text_is_never_echoed_nor_logged(self):
        self.set_key()
        for status in (400, 401, 403, 404, 429, 500, 200):
            with self.subTest(status=status):
                self.upstream.reply = lambda request: streamed(
                    status, {"error": {"message": UPSTREAM, "status": UPSTREAM}})
                with self.assertLogs(level="DEBUG") as logs:
                    response = self.run_test()
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.get_json()["ok"])
                self.assertNotIn("SENTINEL", response.get_data(as_text=True))
                written = "\n".join(app_module._JSONFormatter().format(r)
                                    for r in logs.records)
                self.assertNotIn("SENTINEL", written)
                self.assertNotIn(KEY, written)

    def test_a_store_error_is_a_fixed_sentence(self):
        with mock.patch.object(store, "provider",
                               side_effect=sqlite3.OperationalError(UPSTREAM)), \
                self.assertLogs(level="DEBUG") as logs:
            response = self.run_test()
        self.assertEqual(response.get_json(),
                         {"ok": False, "message": "Key test failed. Check the key and try again."})
        self.assertIn("ai provider test failed: OperationalError",
                      [r.getMessage() for r in logs.records])

    def test_limited_to_10_an_hour(self):
        self.set_key()
        for _ in range(10):
            self.assertEqual(self.run_test(reset_limit=False).status_code, 200)
        response = self.run_test(reset_limit=False)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})

    def test_the_client_ignores_the_environment_and_redirects(self):
        self.set_key()
        real = httpx.Client
        seen = []

        def factory(*args, **kwargs):
            seen.append(dict(kwargs))
            return real(*args, **kwargs)
        self.upstream.reply = lambda request: streamed(
            307, {}, {"Location": "https://evil.example/"})
        with mock.patch.object(httpx, "Client", factory):
            response = self.run_test()
        self.assertFalse(response.get_json()["ok"])
        self.assertEqual(len(self.upstream.requests), 1)  # never followed
        self.assertTrue(seen)
        for kwargs in seen:
            self.assertIs(kwargs["trust_env"], False)
            self.assertIs(kwargs["follow_redirects"], False)


class ProbeAndStateTests(RoutesTestCase):

    def add_private_provider(self) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cursor = db._conn().execute(
            "INSERT INTO ai_providers (kind, label, base_url, address_class, "
            "model_fast, enabled, priority, created_at, updated_at) VALUES "
            "('openai_compat', 'Home server', 'http://10.0.0.1:8080/v1', "
            "'private', 'assistant', 1, 2, ?, ?)", (now, now))
        return int(cursor.lastrowid)

    def test_the_gemini_probe_request(self):
        from ai.adapters import ProviderError
        from ai.adapters import gemini as G
        request = G.build_probe_request(model="gemini-2.5-flash", key=KEY)
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url, G.API_BASE + "/models/gemini-2.5-flash:countTokens")
        self.assertEqual(request.headers[G.KEY_HEADER], KEY)
        self.assertEqual(json.loads(request.body),
                         {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]})
        self.assertNotIn(KEY, repr(request))
        for model, key in (("a/b", KEY), ("x?y", KEY), ("", KEY),
                           ("gemini-2.5-flash", "k\u00e9y"), ("gemini-2.5-flash", "")):
            with self.subTest(model=model), self.assertRaises(ProviderError) as caught:
                G.build_probe_request(model=model, key=key)
            self.assertEqual(caught.exception.code, "misconfigured")
        G.parse_probe({"totalTokens": 0})
        for body in ({}, {"totalTokens": -1}, {"totalTokens": "3"}, [], None,
                     {"totalTokens": True}):
            with self.subTest(body=body), self.assertRaises(ProviderError) as caught:
                G.parse_probe(body)
            self.assertEqual(caught.exception.code, "malformed_response")

    def test_a_kind_without_an_adapter_is_unsupported(self):
        pid = self.add_private_provider()
        # A router that knows Gemini only (e.g. a kind a later release adds).
        gemini_only = R.Router(resolver=FakeDns(), keys=R._configured_key,
                               adapters={"gemini": R.GEMINI},
                               http_transport=httpx.MockTransport(self.upstream))
        with mock.patch.object(R, "_default", gemini_only):
            limiter.reset()
            response = self.post(f"/api/ai/providers/{pid}/test")
            self.assertEqual(response.get_json(), {
                "ok": False, "message": "This provider cannot be tested in this version."})
            providers = {p["id"]: p for p in
                         self.client.get("/api/ai/providers").get_json()["providers"]}
        self.assertEqual(providers[pid]["state"], "unsupported")
        self.assertEqual(providers[pid]["locality"], "private")
        self.assertEqual(self.upstream.requests, [])

    def models_reply(self, *ids):
        return lambda request: streamed(200, {
            "object": "list", "data": [{"id": i, "object": "model"} for i in ids]})

    def test_the_openai_compat_test_is_one_get_of_the_model_list(self):
        # R2.5: GET {base}/models once for all the provider's models, no
        # body, no key without one; a pass resets the breaker.
        pid = self.add_private_provider()
        db._conn().execute("UPDATE ai_providers SET model_quality = 'org/big:7b', "
                           "model_vision = 'assistant' WHERE id = ?", (pid,))
        self.upstream.reply = self.models_reply("assistant:latest", "org/big:7b", "other")
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        # R2.6: no key set, so the pass says nothing about a key.
        self.assertEqual(response.get_json(), {"ok": True,
                                               "message": app_module._TEST_SENTENCES["ok_no_key"]})
        [request] = self.upstream.requests
        self.assertEqual((request.method, str(request.url)),
                         ("GET", "http://10.0.0.1:8080/v1/models"))
        self.assertEqual(request.read(), b"")
        self.assertNotIn("authorization", {k.lower() for k in request.headers})
        self.assertNotIn("content-type", {k.lower() for k in request.headers})
        # A model the list does not name: its own sentence, not "Key invalid".
        self.upstream.requests.clear()
        self.upstream.reply = self.models_reply("assistant:latest", "other")
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {
            "ok": False, "message": app_module._TEST_SENTENCES["model_not_found"]})
        self.assertEqual(len(self.upstream.requests), 1)
        # No model list at the base URL (404): the base URL sentence.
        self.upstream.reply = lambda request: streamed(404, {"error": "not found"})
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {
            "ok": False, "message": app_module._TEST_SENTENCES["bad_base_url"]})
        # A 401 with no key set: the server asks for one (R2.6); with a
        # key set it is still the key sentence.
        self.upstream.reply = lambda request: streamed(401, {"error": "no"})
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {"ok": False,
                                               "message": app_module._TEST_NEEDS_KEY})
        name = app_settings.provider_key_name("openai_compat", pid)
        app_settings.set_env({name: "sk-routes-compat-0123456789"})  # fake fixture  gitleaks:allow
        self.addCleanup(app_settings.set_env, {name: ""})
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {"ok": False,
                                               "message": app_module._TEST_KEY_INVALID})

    def test_the_test_probes_the_nutrition_model(self):
        # 4.3.0: the nutrition model is probed with the other models, in the
        # same single GET of the model list.
        pid = self.add_private_provider()
        db.kv_set(store.nutrition_model_kv_key(pid), "gemma3:12b")
        self.upstream.reply = self.models_reply("assistant:latest")
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {
            "ok": False, "message": app_module._TEST_SENTENCES["model_not_found"]})
        self.assertEqual(len(self.upstream.requests), 1)
        self.upstream.requests.clear()
        self.upstream.reply = self.models_reply("assistant:latest", "gemma3:12b")
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {
            "ok": True, "message": app_module._TEST_SENTENCES["ok_no_key"]})
        self.assertEqual(len(self.upstream.requests), 1)

    def test_the_test_does_not_probe_a_stray_model_on_a_hosted_row(self):
        # The router ignores a nutrition model stored on a hosted provider
        # (a hand-written row: the store refuses one), so its Test does not
        # ask for it either.
        now = datetime.now(timezone.utc).isoformat()
        cursor = db._conn().execute(
            "INSERT INTO ai_providers (kind, label, base_url, address_class, "
            "model_fast, daily_cap_fast, enabled, priority, created_at, updated_at) "
            "VALUES ('openai_compat', 'Paid', 'https://llm.example/v1', 'hosted', "
            "'assistant', 50, 1, 2, ?, ?)", (now, now))
        pid = int(cursor.lastrowid)
        db.kv_set(store.nutrition_model_kv_key(pid), "stray")
        self.assertEqual(store.provider(pid).nutrition_model, "stray")
        self.upstream.reply = self.models_reply("assistant:latest")
        limiter.reset()
        response = self.post(f"/api/ai/providers/{pid}/test")
        self.assertEqual(response.get_json(), {
            "ok": True, "message": app_module._TEST_SENTENCES["ok_no_key"]})
        [request] = self.upstream.requests
        self.assertEqual((request.method, str(request.url)),
                         ("GET", "https://llm.example/v1/models"))

    def test_the_openai_compat_test_sends_the_key_when_one_is_set(self):
        pid = self.add_private_provider()
        name = app_settings.provider_key_name("openai_compat", pid)
        app_settings.set_env({name: "sk-routes-compat-0123456789"})  # fake fixture  gitleaks:allow
        self.addCleanup(app_settings.set_env, {name: ""})
        self.upstream.reply = self.models_reply("assistant")
        limiter.reset()
        self.assertTrue(self.post(f"/api/ai/providers/{pid}/test").get_json()["ok"])
        [request] = self.upstream.requests
        self.assertEqual(request.headers["authorization"],
                         "Bearer sk-routes-compat-0123456789")  # fake fixture  gitleaks:allow

    def test_a_provider_without_models_cannot_be_tested(self):
        self.set_key()
        self.patch({"models": {"fast": None, "quality": None}})
        limiter.reset()
        response = self.post(f"/api/ai/providers/{self.gemini.id}/test")
        self.assertEqual(response.get_json(),
                         {"ok": False, "message": "Set a model for at least one role first."})
        self.assertEqual(self.upstream.requests, [])

    def test_provider_states(self):
        def state():
            return self.client.get("/api/ai/providers").get_json()["providers"][0]["state"]
        self.assertEqual(state(), "no_key")
        self.set_key()
        self.assertEqual(state(), "closed")
        self.misconfigure()
        self.assertEqual(state(), "misconfigured")
        self.patch({"enabled": False})
        self.assertEqual(state(), "disabled")
        db._conn().execute("UPDATE ai_providers SET enabled = 1, "
                           "boundary_violation_at = '2026-12-09T00:00:00+00:00'")
        self.assertEqual(state(), "boundary_violation")

    def test_a_model_id_for_another_kind_may_carry_a_tag(self):
        pid = self.add_private_provider()
        self.assertEqual(self.patch({"models": {"fast": "org/model:7b"}},
                                    provider_id=pid).status_code, 200)
        self.assertEqual(store.provider(pid).model("fast"), "org/model:7b")
        for bad in ("org model", "m#1", "m$x", "a\\b", "'m'"):
            with self.subTest(bad=bad):
                self.assertEqual(self.patch({"models": {"fast": bad}},
                                            provider_id=pid).status_code, 400)


# ---------------------------------------------------------------- from-url


class FromUrlReasonTests(RoutesTestCase):
    URL = "https://recipes.example/leek-soup"

    def from_url(self, reason):
        side_effect = ai.AIUnavailable(reason)
        with mock.patch.object(app_module.recipes_scrape, "scrape", return_value=None), \
                mock.patch.object(ai_import, "_fetch_main", return_value="Leek soup"), \
                mock.patch.object(ai, "run", side_effect=side_effect):
            return self.post("/api/recipes/from-url", {"url": self.URL})

    def test_busy_and_cap_reached_answer_their_sentences(self):
        response = self.from_url("cap_reached")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {"error": R.REASONS["cap_reached"]})
        response = self.from_url("busy")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": R.REASONS["busy"]})

    def test_the_other_reasons_still_read_could_not_parse(self):
        for reason in ("not_configured", "all_failed", "invalid_output"):
            with self.subTest(reason):
                response = self.from_url(reason)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.get_json()["error"], "could not parse this URL")


# ------------------------------------------------- health, export, redaction


class HealthTests(RoutesTestCase):

    def test_ai_state_never_enters_health(self):
        self.set_key()
        self.misconfigure()
        for _ in range(2):
            response = self.client.get("/health")
            self.assertEqual(set(response.get_json()),
                             {"status", "checks", "schema_version"})
            self.assertEqual(set(response.get_json()["checks"]), {"database", "nutrition"})
            text = response.get_data(as_text=True).lower()
            for word in ("gemini", "ai_", "provider", "breaker", "misconfigured"):
                self.assertNotIn(word, text)
            self.set_key("")  # with and without a key alike
        self.assertEqual(self.upstream.requests, [])


class ExportNoteTests(RoutesTestCase):

    def test_the_excluded_note_names_ai_settings_and_activity(self):
        add_row(provider_id=self.gemini.id, run_id="exported?")
        payload = data_portability.portable_payload()
        excluded = payload["privacy"]["excluded"]
        self.assertIn("AI provider settings", excluded)
        self.assertIn("AI activity", excluded)
        self.assertNotIn("LLM call logs", excluded)
        self.assertNotIn("ai_providers", payload["tables"])
        self.assertNotIn("ai_calls", payload["tables"])
        with zipfile.ZipFile(io.BytesIO(data_portability.portable_csv_zip_bytes())) as z:
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual(manifest["privacy"]["excluded"], excluded)
            self.assertFalse([n for n in z.namelist() if n.startswith("ai_")])
        body = self.client.get("/api/data/export.json").get_data(as_text=True)
        self.assertNotIn("exported?", body)


class RedactionTests(unittest.TestCase):

    def fmt(self, msg, *args, exc_info=None):
        record = logging.LogRecord("x", logging.WARNING, __file__, 1, msg, args, exc_info)
        return json.loads(app_module._JSONFormatter().format(record))

    def test_secret_names_with_values_are_redacted(self):
        for msg in (f"GEMINI_API_KEY={KEY}", f"AI_PROVIDER_3_API_KEY={KEY}",
                    f"AI_PROVIDER_12_API_KEY = {KEY}",
                    f"env {{'AI_PROVIDER_7_API_KEY': '{KEY}'}}",
                    f"{{'GEMINI_API_KEY': '{KEY}'}}", "SMTP_PASS=x",
                    "ADMIN_PASS_HASH=x", f"headers x-goog-api-key: {KEY}",
                    f"{{'X-Goog-Api-Key': '{KEY}'}}",
                    f"Authorization: Bearer {KEY}", f"authorization={KEY}",
                    f"sent bearer {KEY}", "SECRET_KEY=abc", "{'SECRET_KEY': 'abc'}",
                    f"headers [('x-goog-api-key', '{KEY}')]",
                    f"headers [(b'x-goog-api-key', b'{KEY}')]",
                    f"headers [('authorization', 'Bearer {KEY}')]",
                    "headers [(b'Authorization', b'Basic dXNlcjpwYXNz')]",
                    "the value was AIzaSyD0123456789abcdefghijklmnopqrstu"):
            with self.subTest(msg=msg[:30]):
                self.assertEqual(self.fmt(msg)["msg"], "<redacted>")

    def test_ordinary_lines_are_kept(self):
        for msg in ("ai key source failed for provider 1",
                    "ai provider test 1: misconfigured",
                    "ai transport: misconfigured (HTTP 401) host=example.test",
                    "GEMINI_API_KEY is not set", "AI_PROVIDER_2_API_KEY saved",
                    # over-redaction: prose and short or unrelated values stay
                    "missing bearer token", "bearer short", "authorization failed",
                    "SECRET_KEY must be set in app.env",
                    "x-goog-api-key header missing", "AIza", "AIzaShort-123",
                    "aizasyd0123456789abcdefghijklmnopqrstu lower case",
                    "('content-type', 'application/json')"):
            with self.subTest(msg=msg):
                self.assertEqual(self.fmt(msg)["msg"], msg)

    def test_a_traceback_with_a_key_is_redacted(self):
        try:
            raise RuntimeError(f"AI_PROVIDER_4_API_KEY={KEY}")
        except RuntimeError:
            out = self.fmt("failed", exc_info=sys.exc_info())
        self.assertEqual(out["msg"], "failed")
        self.assertEqual(out["exc"], "<redacted>")
        try:
            raise RuntimeError("plain failure")
        except RuntimeError:
            out = self.fmt("failed", exc_info=sys.exc_info())
        self.assertIn("plain failure", out["exc"])


# ------------------------------------------------------ Settings and pages


class SettingsPageTests(RoutesTestCase):

    def test_the_sections_are_renamed(self):
        page = self.client.get("/settings").get_data(as_text=True)
        self.assertIn('<span class="label">AI providers</span>', page)
        self.assertIn('<span class="label">AI activity</span>', page)
        self.assertNotIn("LLM Budget", page)
        self.assertNotIn('<span class="label">Secrets</span>', page)
        self.assertIn('data-section="ai-providers"', page)
        self.assertIn('data-section="ai-activity"', page)

    def test_the_script_draws_the_new_sections(self):
        source = (REPO / "static/js/settings.js").read_text(encoding="utf-8")
        # R2.6 (owner H6): the local-only hint under the provider list.
        self.assertIn('"Disable every internet provider to use local AI only."', source)
        for route in ("/api/ai/providers", "/api/ai/status", "/api/ai/usage",
                      "/api/ai/providers/order"):
            self.assertIn(route, source)
        self.assertIn('"ai-providers":', source)
        self.assertIn('"ai-activity":', source)
        self.assertNotIn("5/day", source)
        self.assertNotIn("/api/llm/budget", source)  # the alias is for old clients

    def test_refused_rows_show_no_token_counts(self):
        source = (REPO / "static/js/settings.js").read_text(encoding="utf-8")
        self.assertIn('refused ? "—" : String(r.in_t)', source)
        self.assertIn('refused ? "—" : String(r.out_t)', source)

    def test_the_not_configured_sentence_names_the_settings_section(self):
        self.assertEqual(R.REASONS["not_configured"],
                         "AI is not set up. Set it up in Settings → AI providers.")
        page = self.client.get("/settings").get_data(as_text=True)
        self.assertIn('<span class="label">AI providers</span>', page)

    def test_the_generation_field_has_the_sent_to_line(self):
        page = self.client.get("/recipes").get_data(as_text=True)
        self.assertIn('id="genSentTo"', page)
        self.assertNotIn("Pro model", page)
        source = (REPO / "static/js/recipes.js").read_text(encoding="utf-8")
        self.assertIn('`Sent to: ${task.provider}${local ? " (your local AI only)" : ""}`',
                      source)
        self.assertIn("king.generateTask()", source)  # R3.6: the task the route runs
        shared = (REPO / "static/js/app.js").read_text(encoding="utf-8")
        self.assertIn('king.fetchJSON("/api/ai/status")', shared)


if __name__ == "__main__":
    unittest.main()
