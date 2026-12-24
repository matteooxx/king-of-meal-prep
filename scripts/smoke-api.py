#!/usr/bin/env python3
"""Run an isolated Flask/API smoke test without external services."""
from __future__ import annotations

import os
from datetime import timedelta
from io import BytesIO
import sqlite3
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _nutrition_fixture(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE ingredients (
              key TEXT PRIMARY KEY,
              name TEXT NOT NULL,
              category TEXT,
              kcal_100g REAL,
              protein_100g REAL,
              carbs_100g REAL,
              fat_100g REAL,
              fiber_100g REAL,
              source TEXT NOT NULL
            );
            CREATE TABLE barcodes (
              ean TEXT PRIMARY KEY,
              ingredient_key TEXT NOT NULL
            );
            INSERT INTO ingredients
              (key, name, kcal_100g, protein_100g, carbs_100g,
               fat_100g, fiber_100g, source)
            VALUES ('fixture:rice', 'Rice', 365, 7, 80, 1, 1, 'usda');
            INSERT INTO barcodes (ean, ingredient_key)
            VALUES ('3017620422003', 'fixture:rice');
            """
        )
        connection.commit()
    finally:
        connection.close()


# Schema 8 objects that schema 9 replaced (as tests/test_data_trust.py
# rebuilds them): the smoke database starts as a schema-8 file holding one
# llm_calls row from today, so the upgrade path runs at start-up.
_V8_LLM_CALLS = """CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  model TEXT NOT NULL,
  purpose TEXT NOT NULL,
  input_tokens INTEGER,
  output_tokens INTEGER,
  status TEXT NOT NULL CHECK (status IN ('ok','rate_limited','error'))
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls(ts);"""
_V8_TRANSLATIONS = """CREATE TABLE IF NOT EXISTS translations (
  english TEXT PRIMARY KEY,
  italian TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('static','gemini'))
)"""
LEGACY_MODEL = "gemini-2.5-flash"
# A made-up key: it must never come back in any response.
SENTINEL_KEY = "AIzaSMOKE-sentinel-key-0123456789abcde"  # fake fixture  gitleaks:allow


def _schema_eight_database(path: Path) -> None:
    import db
    from datetime import datetime, timezone
    v8 = db.SCHEMA
    for new, old in (
        (db._AI_PROVIDERS_SQL + ";", ""),
        (db._AI_PROVIDERS_GEMINI_INDEX_SQL + ";", ""),
        (db._AI_CALLS_SQL + ";", _V8_LLM_CALLS),
        (db._TRANSLATIONS_SQL, _V8_TRANSLATIONS),
    ):
        assert new in v8, new[:40]
        v8 = v8.replace(new, old)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(v8)
        connection.execute(
            "INSERT INTO llm_calls (ts, model, purpose, input_tokens, "
            "output_tokens, status) VALUES (?, ?, 'translate', 12, 34, 'ok')",
            (datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
             LEGACY_MODEL),
        )
        connection.execute("PRAGMA user_version = 8")
        connection.commit()
    finally:
        connection.close()


PROVIDER_KEY = "sk-SMOKE-provider-key-0123456789"  # fake fixture  gitleaks:allow
# An IP-literal private address: classified without a lookup; the smoke
# test never sends anything to it.
LAN_URL = "http://10.0.0.1:8080/v1"


def _setup_mode_checks(client, headers) -> int:
    """R2.6: while setup is unfinished, the wizard's AI card lists the
    providers, adds a local server, sets its key and runs a Test without a
    409; nothing else of the AI routes opens (no widening). Returns the id
    of the provider added (deleted once setup is done)."""
    import db
    assert not db.setup_completed()
    assert client.get("/today").status_code == 302  # pages go to /setup
    settings = client.get("/api/settings")
    assert settings.status_code == 200, settings.get_data(as_text=True)
    assert "env" not in settings.get_json(), sorted(settings.get_json())
    listed = client.get("/api/ai/providers")
    assert listed.status_code == 200, listed.get_data(as_text=True)
    gemini = next(p for p in listed.get_json()["providers"] if p["kind"] == "gemini")
    # Gemini has no key: its Test answers without any network.
    tested = client.post(f"/api/ai/providers/{gemini['id']}/test", json={}, headers=headers)
    assert tested.status_code == 200, tested.get_data(as_text=True)
    assert tested.get_json() == {"ok": False, "message": "No key set."}
    created = client.post("/api/ai/providers", json={
        "kind": "openai_compat", "label": "Local AI server", "base_url": LAN_URL,
        "models": {"fast": "assistant", "quality": "assistant"}, "enabled": True},
        headers=headers)
    assert created.status_code == 201, created.get_data(as_text=True)
    pid = created.get_json()["provider"]["id"]
    keyed = client.patch(f"/api/ai/providers/{pid}", json={"key": PROVIDER_KEY},
                         headers=headers)
    assert keyed.status_code == 200, keyed.get_data(as_text=True)
    assert keyed.get_json()["provider"]["key"] == {"set": True, "length": len(PROVIDER_KEY)}
    assert PROVIDER_KEY not in keyed.get_data(as_text=True)
    # Not widened: the rest stays behind the setup gate.
    for method, path, body in (
            ("DELETE", f"/api/ai/providers/{pid}", None),
            ("POST", "/api/ai/providers/order", {"ids": [gemini["id"], pid]}),
            ("GET", "/api/ai/status", None),
            ("GET", "/api/ai/usage", None),
            ("POST", "/api/recipes/generate", {"prompt": "leek soup"}),
            ("PUT", f"/api/ai/providers/{pid}", {}),
            ("GET", f"/api/ai/providers/{pid}/test", None)):
        response = client.open(path, method=method, json=body, headers=headers)
        assert response.status_code == 409, (method, path, response.status_code)
        assert response.get_json() == {"error": "setup_required"}, (method, path)
    return pid


def _removed_routes(client, headers) -> None:
    """R2.6 (plan H7): the deprecated routes and field are gone in 4.0.0."""
    assert client.get("/api/llm/budget").status_code == 404
    assert client.patch("/api/settings/secrets", json={"GEMINI_API_KEY": SENTINEL_KEY},
                        headers=headers).status_code == 404
    assert client.post("/api/settings/test/gemini", json={},
                       headers=headers).status_code == 404
    assert "env" not in client.get("/api/settings").get_json()


def _ai_checks(client, headers) -> None:
    """R1.8: AI routes with no key, the generate refusal, the migrated
    legacy row in AI activity. No network: no key is set."""
    from ai.router import REASONS
    status = client.get("/api/ai/status")
    assert status.status_code == 200, status.get_data(as_text=True)
    tasks = status.get_json()["tasks"]
    assert set(tasks) == {"recipe_generate", "recipe_import_page",
                          "translate_terms", "household_self_test",
                          "recipe_generate_local", "ingredient_normalize",
                          "nutrition_estimate", "nutrition_pick"}, tasks
    for name, task in tasks.items():
        # R3.4: a personal task needs a confirmed local server.
        reason = "local_ai_required" if task["privacy"] == "personal" else "not_configured"
        assert task["state"] == "off", (name, task)
        assert task["reason"] == reason, (name, task)
        assert task["message"] == REASONS[reason], (name, task)

    generated = client.post("/api/recipes/generate",
                            json={"prompt": "a quick leek soup"}, headers=headers)
    assert generated.status_code == 503, generated.get_data(as_text=True)
    assert generated.get_json() == {"error": REASONS["not_configured"]}

    usage = client.get("/api/ai/usage")
    assert usage.status_code == 200
    assert any(group["task"] == "translate" and group["provider"] == "Gemini"
               and (group["n"], group["in_t"], group["out_t"]) == (1, 12, 34)
               for group in usage.get_json()["today"]), usage.get_json()

    providers = client.get("/api/ai/providers").get_json()["providers"]
    gemini = next(p for p in providers if p["kind"] == "gemini")
    assert gemini["key_set"] is False
    tested = client.post(f"/api/ai/providers/{gemini['id']}/test",
                         json={}, headers=headers)
    assert tested.status_code == 200, tested.get_data(as_text=True)
    assert tested.get_json() == {"ok": False, "message": "No key set."}


def _key_never_returned(client, headers) -> None:
    """With a key saved, no response carries it (checked last: nothing
    after this may reach a provider)."""
    gemini = next(p for p in client.get("/api/ai/providers").get_json()["providers"]
                  if p["kind"] == "gemini")
    saved = client.patch(f"/api/ai/providers/{gemini['id']}",
                         json={"key": SENTINEL_KEY}, headers=headers)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    responses = [saved]
    for path in ("/api/settings", "/api/ai/status", "/api/ai/providers",
                 "/api/ai/usage", "/api/data/export.json",
                 "/health", "/settings", "/recipes"):
        response = client.get(path)
        assert response.status_code == 200, (path, response.status_code)
        responses.append(response)
    for response in responses:
        body = response.get_data(as_text=True)
        assert SENTINEL_KEY not in body, response.request.path
        assert SENTINEL_KEY[:12] not in body, response.request.path
    status = client.get("/api/ai/status").get_json()["tasks"]
    assert status["recipe_generate"]["state"] == "ready", status
    assert status["recipe_generate"]["provider"] == "Gemini", status
    providers = client.get("/api/ai/providers").get_json()["providers"]
    assert next(p for p in providers if p["kind"] == "gemini")["key_set"] is True


# The no-AI pass (owner rule 2026-12-10: no AI is mandatory; nothing may
# fail without it): every page, and the APIs they read.
NO_AI_PAGES = ("/today", "/week", "/recipes", "/recipes/{rid}", "/recipes/{rid}/cook",
               "/pantry", "/log", "/shopping", "/scan", "/settings", "/health")
NO_AI_APIS = ("/api/recipes", "/api/recipes/{rid}", "/api/pantry", "/api/prepared",
              "/api/settings", "/api/plan/week", "/api/shopping", "/api/receipts",
              "/api/recognition-inbox", "/api/preferences/term-matches",
              "/api/ai/status", "/api/ai/usage", "/api/ai/providers",
              "/api/data/export.json")


def _provider_crud_then_no_ai(client, headers, env_file: Path) -> None:
    """R2.4: a provider and its key through the CRUD routes (an IP-literal
    private address: no lookup, nothing sent), then every provider deleted:
    every AI task is off and the app still works (owner rule: no AI is
    mandatory; nothing may fail without it)."""
    import stat
    import settings
    from ai.router import REASONS
    created = client.post("/api/ai/providers", json={
        "kind": "openai_compat", "label": "Smoke LAN server",
        "base_url": f" {LAN_URL} ", "models": {"fast": "assistant"},
        "key": PROVIDER_KEY}, headers=headers)
    assert created.status_code == 201, created.get_data(as_text=True)
    provider = created.get_json()["provider"]
    assert provider["key"] == {"set": True, "length": len(PROVIDER_KEY)}, provider
    assert provider["base_url"] == "http://10.0.0.1:8080/v1", provider
    # R2.5: an openai_compat provider is routed (its breaker starts closed).
    assert provider["state"] == "closed", provider
    name = settings.provider_key_name("openai_compat", provider["id"])
    assert f"{name}={PROVIDER_KEY}" in env_file.read_text(encoding="utf-8").splitlines()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    for path in ("/api/ai/providers", "/api/settings", "/api/data/export.json"):
        assert PROVIDER_KEY not in client.get(path).get_data(as_text=True), path

    for p in client.get("/api/ai/providers").get_json()["providers"]:
        deleted = client.delete(f"/api/ai/providers/{p['id']}", headers=headers)
        assert deleted.status_code == 200, deleted.get_data(as_text=True)
    assert client.get("/api/ai/providers").get_json()["providers"] == []
    env = env_file.read_text(encoding="utf-8")
    # No message: a failure must not print app.env (keys).
    assert f"{name}=" in env.splitlines() and "GEMINI_API_KEY=" in env.splitlines()
    assert PROVIDER_KEY not in env and SENTINEL_KEY not in env

    _no_ai_pass(client, headers)


def _no_ai_pass(client, headers) -> None:
    """With zero providers: every AI task is off with the not_configured
    sentence (a personal one with local_ai_required's), every AI entry
    point's API answers a fixed sentence (or works
    without AI), and every page and the APIs they read answer 200."""
    import threading
    from unittest import mock
    from ai.router import REASONS
    from i18n import translate
    from recipes import ai_import
    tasks = client.get("/api/ai/status").get_json()["tasks"]
    assert set(tasks) == {"recipe_generate", "recipe_import_page", "translate_terms",
                          "household_self_test", "recipe_generate_local",
                          "ingredient_normalize", "nutrition_estimate",
                          "nutrition_pick"}
    for task_name, task in tasks.items():
        # R3.4: a personal task needs a confirmed local server.
        reason = "local_ai_required" if task["privacy"] == "personal" else "not_configured"
        assert (task["state"], task["reason"]) == ("off", reason), (task_name, task)
        assert task["message"] == REASONS[reason], (task_name, task)
    # "Generate with AI" (Recipes) and "Or generate one with AI." (Today).
    generated = client.post("/api/recipes/generate", json={"prompt": "leek soup"},
                            headers=headers)
    assert generated.status_code == 503, generated.get_data(as_text=True)
    assert generated.get_json() == {"error": REASONS["not_configured"]}
    # The URL import's AI fallback: recipe-scrapers finds nothing, the AI
    # task is reached and refuses (no network: both readers are stubbed).
    with mock.patch("app.recipes_scrape.scrape", return_value=None), \
            mock.patch.object(ai_import, "_fetch_main", return_value="Leek soup page"):
        imported = client.post("/api/recipes/from-url",
                               json={"url": "https://example.com/leek-soup"},
                               headers=headers)
    assert imported.status_code == 422, imported.get_data(as_text=True)
    assert imported.get_json()["error"] == "could not parse this URL", imported.get_json()
    # Translations: a recipe with ingredient lines is saved; its
    # background translation finds no AI and leaves the names as they are.
    started = []
    real_thread = threading.Thread

    def joined_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        started.append(thread)
        return thread
    with mock.patch.object(threading, "Thread", joined_thread):
        recipe = client.post("/api/recipes", json={
            "name": "Smoke charred leeks", "source": "manual", "servings": 1,
            "steps": ["Char the leeks."], "ingredients": ["2 charred leek halves"],
            "accept_incomplete_nutrition": True}, headers=headers)
    assert recipe.status_code == 201, recipe.get_data(as_text=True)
    for thread in started:
        thread.join(timeout=30)
        assert not thread.is_alive()
    rid = recipe.get_json()["id"]
    assert translate.translate_many(["charred leek halves"]) is not None
    # The AI nutrition pass (4.2.0): the save left the recipe pending; with
    # no AI the worker's pass does nothing and counts nothing.
    import db
    from nutrition import ai_worker
    assert ai_worker.run_once() is None
    row = db._conn().execute(
        "SELECT nutrition_ai_pending_at, nutrition_ai_attempts FROM recipes "
        "WHERE id = ?", (rid,)).fetchone()
    assert row["nutrition_ai_pending_at"] is not None and row["nutrition_ai_attempts"] == 0
    # The provider routes with nothing to show or order.
    assert client.post("/api/ai/providers/order", json={"ids": []},
                       headers=headers).get_json() == {"ok": True, "providers": []}
    for path in NO_AI_PAGES + NO_AI_APIS:
        response = client.get(path.format(rid=rid))
        assert response.status_code == 200, (path, response.status_code)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="king-smoke-") as tmp:
        root = Path(tmp)
        nutrition_path = root / "nutrition.db"
        _nutrition_fixture(nutrition_path)
        os.environ.update({
            "SECRET_KEY": "smoke-test-secret-key-not-for-production",
            "TRUSTED_HOSTS": "localhost,127.0.0.1",
            "DB_PATH": str(root / "data.db"),
            "DB_BACKUP_DIR": str(root / "backups"),
            "NUTRITION_DB": str(nutrition_path),
            "APP_ENV_PATH": str(root / "app.env"),
            "ENV_MARKER_PATH": str(root / ".env-changed"),
        })
        (root / "app.env").write_text("", encoding="utf-8")

        import db
        _schema_eight_database(root / "data.db")
        from app import app

        app.config.update(TESTING=True)
        client = app.test_client()
        setup_csrf = client.get("/api/csrf-token").get_json()["csrf_token"]
        setup_headers = {"X-Requested-With": "XMLHttpRequest",
                         "X-CSRF-Token": setup_csrf}
        wizard_provider = _setup_mode_checks(client, setup_headers)
        db.mark_setup_completed()
        # The wizard's provider goes: the checks below start from Gemini
        # alone, without a key.
        removed = client.delete(f"/api/ai/providers/{wizard_provider}",
                                headers=setup_headers)
        assert removed.status_code == 200, removed.get_data(as_text=True)

        health = client.get("/health")
        assert health.status_code == 200, health.get_data(as_text=True)
        assert health.get_json()["schema_version"] == db.SCHEMA_VERSION
        assert "Content-Security-Policy" in health.headers
        # AI state never enters /health (plan §3.2).
        assert set(health.get_json()) == {"status", "checks", "schema_version"}
        assert set(health.get_json()["checks"]) == {"database", "nutrition"}

        # No sign-in exists, and the routes that implemented it are gone.
        for removed in ("/login", "/reset-password", "/api/me"):
            assert client.get(removed).status_code == 404, removed

        # A write is refused without the custom header and the session token.
        no_token = client.post(
            "/api/recipes", json={},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert no_token.status_code == 403, no_token.get_data(as_text=True)
        csrf = client.get("/api/csrf-token").get_json()["csrf_token"]
        no_header = client.post(
            "/api/recipes", json={}, headers={"X-CSRF-Token": csrf},
        )
        assert no_header.status_code == 403
        wrong_host = client.get("/today", headers={"Host": "evil.example"})
        assert wrong_host.status_code == 400

        today = client.get("/today")
        assert today.status_code == 200
        assert b'id="todayRoot"' in today.data
        assert b"/static/js/today.js" in today.data
        assert b'data-prepared-shelf-life="4"' in today.data
        assert b'data-frozen-shelf-life="90"' in today.data
        ingredient_preview = client.post(
            "/api/nutrition/ingredients/preview",
            json={
                "ingredients": [{
                    "display_name": "My rice",
                    "quantity": 50,
                    "unit": "g",
                    "ingredient_key": "fixture:rice",
                }],
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert ingredient_preview.status_code == 200
        preview_payload = ingredient_preview.get_json()
        assert preview_payload["summary"]["complete"]
        assert preview_payload["items"][0]["kcal"] == 182.5
        recipe_created = client.post(
            "/api/recipes",
            json={
                "name": "Smoke timer pasta",
                "source": "manual",
                "servings": 2,
                "meal_slot": "dinner",
                "steps": [
                    "Boil the pasta for 10 minutes.",
                    "Drain and serve.",
                ],
                "ingredients": [],
                "accept_incomplete_nutrition": True,
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert recipe_created.status_code == 201, recipe_created.get_data(
            as_text=True
        )
        recipe_id = recipe_created.get_json()["id"]
        guided = client.get(f"/recipes/{recipe_id}/cook")
        assert guided.status_code == 200
        assert b'id="guidedCookRoot"' in guided.data
        assert b"/static/js/guided_cook.js" in guided.data
        feedback = client.patch(
            f"/api/recipes/{recipe_id}/feedback",
            json={"rating": 5, "preference": "make_again"},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert feedback.status_code == 200, feedback.get_data(as_text=True)
        assert feedback.get_json()["feedback"]["rating"] == 5
        assert client.get(
            f"/api/recipes/{recipe_id}"
        ).get_json()["feedback"]["preference"] == "make_again"
        invalid_feedback = client.patch(
            f"/api/recipes/{recipe_id}/feedback",
            json={"rating": 6},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert invalid_feedback.status_code == 422
        # Swap (B1 step 12): a future dinner lists the new dinner recipe.
        import clock
        swap_day = (clock.today() + timedelta(days=7)).isoformat()
        alternatives = client.get(f"/api/plan/{swap_day}/dinner/alternatives")
        assert alternatives.status_code == 200, alternatives.get_data(
            as_text=True
        )
        assert recipe_id in [
            item["recipe_id"]
            for item in alternatives.get_json()["alternatives"]
        ], alternatives.get_json()
        prepared = client.get("/api/prepared")
        assert prepared.status_code == 200
        assert prepared.get_json()["total_batches"] == 0
        barcode = client.post(
            "/api/pantry/from-barcode",
            json={"ean": "3017620422003"},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert barcode.status_code == 200, barcode.get_data(as_text=True)
        assert barcode.get_json()["source"] == "off_index"
        barcode_proposal = barcode.get_json()["proposal"]
        known_food = client.post(
            "/api/pantry",
            json={
                **barcode_proposal,
                "source": "barcode",
                "ean": "3017620422003",
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert known_food.status_code == 201, known_food.get_data(as_text=True)
        known_food_id = known_food.get_json()["id"]
        nutrition_preview = client.post(
            "/api/log/pantry-preview",
            json={
                "pantry_item_id": known_food_id,
                "quantity": 50,
                "unit": "g",
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert nutrition_preview.status_code == 200
        assert nutrition_preview.get_json()["nutrition"]["kcal"] == 182.5
        logged_food = client.post(
            "/api/log/ad-hoc",
            json={
                "date": "2026-07-18",
                "slot": "snack",
                "pantry_item_id": known_food_id,
                "quantity": 50,
                "unit": "g",
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert logged_food.status_code == 200, logged_food.get_data(as_text=True)
        day_log = client.get("/api/log/2026-07-18").get_json()
        assert day_log["totals"]["kcal"] == 182.5
        assert day_log["ad_hoc"][0]["pantry_item_id"] == known_food_id

        db.kv_set("barcode_online_lookup", False, is_default=False)
        local_miss = client.post(
            "/api/pantry/from-barcode",
            json={"ean": "123456"},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert local_miss.status_code == 404
        assert "online lookup is disabled" in local_miss.get_json()["error"]
        assert local_miss.get_json()["inbox_item"]["status"] == "open"
        inbox = client.get("/api/recognition-inbox")
        assert inbox.status_code == 200
        assert len(inbox.get_json()["items"]) == 1

        reviewed = client.post(
            "/api/pantry",
            json={
                "display_name": "Reviewed product",
                "quantity": 1,
                "unit": "piece",
                "source": "barcode",
                "ean": "123456",
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert reviewed.status_code == 201, reviewed.get_data(as_text=True)
        assert client.get(
            "/api/recognition-inbox"
        ).get_json()["items"] == []

        portioned = client.post(
            "/api/pantry",
            json={
                "display_name": "Turkey mince",
                "quantity": 400,
                "unit": "g",
                "portions": 2,
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert portioned.status_code == 201, portioned.get_data(as_text=True)
        portioned_id = portioned.get_json()["id"]
        pantry = client.get("/api/pantry").get_json()
        pantry_items = [
            item
            for bucket in pantry["buckets"].values()
            for item in bucket
        ]
        turkey = next(item for item in pantry_items if item["id"] == portioned_id)
        assert turkey["portion_quantity"] == 200
        assert turkey["portions_remaining"] == 2
        consumed = client.post(
            f"/api/pantry/{portioned_id}/consume-portion",
            json={},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert consumed.status_code == 200, consumed.get_data(as_text=True)
        assert consumed.get_json()["item"]["quantity"] == 200
        assert consumed.get_json()["item"]["portions_remaining"] == 1

        invalid_barcode = client.post(
            "/api/pantry/from-barcode",
            json={"ean": "3017620422004"},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert invalid_barcode.status_code == 422
        assert invalid_barcode.get_json()["field"] == "ean"

        import receipts

        receipt = receipts.create(
            raw_text="1 x Rice 2.50\nTOTAL 2.50\nCARD 2.50\n",
            image_jpeg=None,
            image_sha256=None,
            merchant="Smoke Market",
            purchased_on="2026-07-18",
            currency="EUR",
        )
        receipt_read = client.get(f"/api/receipts/{receipt['id']}")
        assert receipt_read.status_code == 200
        assert receipt_read.get_json()["item_count"] == 1
        item = receipt_read.get_json()["items"][0]
        committed = client.post(
            f"/api/receipts/{receipt['id']}/commit",
            json={
                "items": [{
                    "id": item["id"],
                    "action": "add",
                    "display_name": item["display_name"],
                    "quantity": item["quantity"],
                    "unit": item["unit"],
                    "line_total": item["line_total"],
                    "ingredient_key": item["ingredient_key"],
                }],
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert committed.status_code == 200, committed.get_data(as_text=True)
        assert committed.get_json()["added"] == 1

        portable = client.get("/api/data/export.json")
        assert portable.status_code == 200
        assert portable.get_json()["privacy"]["contains_secrets"] is False
        assert portable.get_json()["tables"]["recipe_feedback"][0][
            "preference"
        ] == "make_again"
        assert "attachment" in portable.headers["Content-Disposition"]

        passphrase = "smoke backup passphrase"
        backup = client.post(
            "/api/data/backup",
            json={"passphrase": passphrase},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert backup.status_code == 200, backup.get_data(as_text=True)
        backup_bytes = backup.get_data()
        assert backup_bytes.startswith(b"KINGBK1\x00")
        backup.close()
        validation = client.post(
            "/api/data/backup/validate",
            data={
                "file": (BytesIO(backup_bytes), "smoke.kingbackup"),
                "passphrase": passphrase,
            },
            content_type="multipart/form-data",
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert validation.status_code == 200, validation.get_data(as_text=True)
        assert validation.get_json()["quick_check"] == "ok"

        rejected = client.patch(
            "/api/settings/kv/prepared_shelf_life_days",
            json={"value": 5},
        )
        assert rejected.status_code == 403
        accepted = client.patch(
            "/api/settings/kv/prepared_shelf_life_days",
            json={"value": 5},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf,
            },
        )
        assert accepted.status_code == 200, accepted.get_data(as_text=True)
        assert accepted.get_json()["value"] == 5

        ai_headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf}
        _removed_routes(client, ai_headers)
        _ai_checks(client, ai_headers)
        _key_never_returned(client, ai_headers)
        _provider_crud_then_no_ai(client, ai_headers, root / "app.env")
        db.close_thread_conn()

    # Nothing here starts the AI nutrition worker thread (gunicorn.conf.py
    # does, in the serving process only).
    import threading
    from nutrition import ai_worker
    assert not [t for t in threading.enumerate() if t.name == ai_worker.THREAD_NAME]
    print("API smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
