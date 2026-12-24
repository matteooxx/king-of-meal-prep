"""King of Meal Prep Flask application and HTTP API."""
from __future__ import annotations

import hmac
import json
import logging
import os
from io import BytesIO
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from flask import (
    Flask, jsonify, redirect, render_template, request, send_file,
    session,
)
from flask_limiter.errors import RateLimitExceeded
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

import ai
import clock
import config
import data_portability
import db
import image_processing
import meal_service
import prepared
import receipts
import recognition
import settings as app_settings
from ai import registry as ai_registry
from ai import router as ai_router
from ai import store as ai_store
from barcodes import service as barcode_service
from barcodes.gtin import BarcodeError, parse as parse_barcode
from extensions import limiter
from planner import targets as targets_mod
from planner import solver as planner_solver
from recipes import dao as recipes_dao
from recipes import scrape as recipes_scrape
from recipes import ai_import as recipes_ai_import
from recipes import text_import as recipes_text_import
from nutrition import resolve as nutrition_resolve
from nutrition import ai_fill as nutrition_ai_fill
from nutrition import ai_worker as nutrition_ai_worker
from i18n import translate as i18n_translate
from pantry import dao as pantry_dao
from pantry.units import (
    canonical_key,
    from_canonical,
    normalize_unit,
    to_canonical,
)
from validation import (
    ValidationError,
    enum,
    finite_number,
    http_url,
    integer,
    iso_date,
    object_body,
    reject_unknown,
    string_list,
    text,
)


# --- structured JSON logging (clone of recsbot-ui pattern) -----------------
class _JSONFormatter(logging.Formatter):
    # What must never appear in logs: a secret name with a value, as an env
    # line or dict item (NAME=..., 'NAME': ...) of the app.env secrets,
    # including SECRET_KEY and every AI provider key (GEMINI_API_KEY,
    # AI_PROVIDER_<n>_API_KEY); a key-bearing request header as a mapping
    # item or a header tuple (('x-goog-api-key', ...), (b'authorization',
    # ...)); a bearer token; a bare Google API key value (AIza...). Cheap
    # belt-and-suspenders against an accidental f-string of an env-shaped
    # dict or a request's headers: a message (or traceback) that matches is
    # replaced whole. Prose ("missing bearer token") is kept.
    _SECRET_KEY_RE = re.compile(
        r"(?:GEMINI_API_KEY|AI_PROVIDER_\d+_API_KEY|SECRET_KEY|SMTP_PASS"
        r"|ADMIN_PASS_HASH|x-goog-api-key|authorization)['\"]?\s*[:=]"
        r"|\(\s*b?['\"](?:x-goog-api-key|authorization)['\"]\s*,"
        r"|\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"
        r"|(?-i:\bAIza[0-9A-Za-z_-]{30,})",
        re.IGNORECASE,
    )

    def format(self, record):
        msg = record.getMessage()
        if self._SECRET_KEY_RE.search(msg):
            msg = "<redacted>"
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "level": record.levelname,
            "logger": record.name,
            "msg": msg,
        }
        if record.exc_info:
            exc = self.formatException(record.exc_info)
            out["exc"] = "<redacted>" if self._SECRET_KEY_RE.search(exc) else exc
        return json.dumps(out, ensure_ascii=False)


_root = logging.getLogger()
_root.setLevel(logging.INFO)
for h in _root.handlers[:]:
    _root.removeHandler(h)
_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(_JSONFormatter())
_root.addHandler(_h)
log = logging.getLogger("king-of-meal-prep")


# --- Flask app -------------------------------------------------------------
app = Flask(__name__, static_folder="static", template_folder="templates")

BACKUP_UPLOAD_MAX_BYTES = 512 * 1024 * 1024

# The session cookie carries nothing but the CSRF token; SECRET_KEY signs it.
if not config.SECRET_KEY:
    raise RuntimeError("SECRET_KEY must be set in app.env")
if config.FORCE_HTTPS:
    # Hardened deployments expose Gunicorn behind one trusted reverse proxy.
    # ProxyFix therefore trusts exactly one forwarded value.
    app.wsgi_app = ProxyFix(
        app.wsgi_app, x_for=1, x_proto=1, x_host=1
    )

app.config.update(
    SECRET_KEY=config.SECRET_KEY,
    SESSION_COOKIE_HTTPONLY=True,
    # Strict (was Lax) — there's no cross-site link flow that needs the
    # cookie carried over (no OAuth callbacks, no public sharing of pages).
    # Strict denies the cookie on any cross-site navigation, closing the
    # tailnet-adjacent CSRF amplifier.
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=config.FORCE_HTTPS,
    PERMANENT_SESSION_LIFETIME=24 * 3600,
    JSON_AS_ASCII=False,
    # Encrypted backup validation needs a larger multipart envelope. A
    # route-specific guard below retains the 8 MiB cap everywhere else.
    MAX_CONTENT_LENGTH=BACKUP_UPLOAD_MAX_BYTES + 64 * 1024,
    MAX_FORM_MEMORY_SIZE=1024 * 1024,
    MAX_FORM_PARTS=20,
    TRUSTED_HOSTS=list(config.TRUSTED_HOSTS),
    PREFERRED_URL_SCHEME="https" if config.FORCE_HTTPS else "http",
)
limiter.init_app(app)

# DB init runs once per process. Idempotent.
db.init()


def _ai_key(provider) -> str | None:
    """The AI layer's key source (ai.configure): GEMINI_API_KEY for the
    Gemini provider, AI_PROVIDER_<n>_API_KEY for any other (plan §3.2),
    read through the settings overlay on every run, so a key saved in
    Settings works at once. An empty line is no key."""
    return app_settings.get(
        app_settings.provider_key_name(provider.kind, provider.id))


def _ai_housekeeping() -> None:
    """Start-up maintenance of the AI log (plan §3.6): close stale `started`
    rows, prune rows older than 90 days. A failure is logged and never stops
    the app from starting."""
    try:
        closed, pruned = ai_store.housekeeping()
    except Exception as exc:  # never fatal; no exception text logged
        log.warning("ai housekeeping skipped (%s)", type(exc).__name__)
        return
    if closed or pruned:
        log.info("ai housekeeping: %d stale rows closed, %d old rows pruned",
                 closed, pruned)


ai.configure(key_source=_ai_key)
_ai_housekeeping()


@app.context_processor
def _template_runtime_config():
    return {
        "app_timezone": app_settings.kv_get("timezone") or "Europe/Dublin",
        "prepared_shelf_life_days": (
            app_settings.kv_get("prepared_shelf_life_days") or 4
        ),
        "frozen_shelf_life_days": (
            app_settings.kv_get("frozen_shelf_life_days") or 90
        ),
    }


@app.errorhandler(ValidationError)
def _validation_error(exc):
    return jsonify(exc.as_dict()), 422


@app.errorhandler(sqlite3.IntegrityError)
def _integrity_error(exc):
    log.warning("database constraint rejected request: %s", exc)
    return jsonify({"error": "request conflicts with existing data"}), 409


# Flask-Limiter answers 429 with an HTML page by default; every client of the
# limited routes reads `error` from a JSON body (static/js/app.js fetchJSON,
# fetchBlob, fetchMultipart), so it showed "HTTP 429".
TOO_MANY_REQUESTS = "Too many requests. Try again in a while."


@app.errorhandler(RateLimitExceeded)
def _rate_limited(_exc):
    return jsonify({"error": TOO_MANY_REQUESTS}), 429


@app.errorhandler(RequestEntityTooLarge)
def _request_too_large(_exc):
    return jsonify({"error": "upload exceeds the allowed size"}), 413


# --- CSRF + setup-gate middleware ------------------------------------------

# The app has no sign-in: whoever can reach it over the network is the owner.
# What still separates the owner's browser from a hostile web page open in
# that same browser is this section plus TRUSTED_HOSTS: writes need a custom
# header and a per-session token that a cross-origin page can neither read
# nor send, and a request for a host name outside TRUSTED_HOSTS is refused
# (DNS rebinding).

# Pages that don't require setup to be done:
_SETUP_EXEMPT_PATHS = (
    "/setup", "/api/csrf-token", "/health", "/favicon.svg",
)
# API endpoints that the setup wizard itself needs to call. These are exempt
# from the setup-gate so the profile / prefs / kv knobs can be filled in
# even though setup_completed_at is still null. Anything NOT in this set
# returns 409 setup_required while the wizard is unfinished.
_SETUP_API_ALLOWED = (
    "/api/settings",
    "/api/settings/profile",
    "/api/settings/preferences",
    "/api/settings/recompute-targets",
    "/api/setup/finish",
)
# The wizard's AI card (R2.6: none / local server / hosted key) lists the
# providers, adds one or edits one (its key above all), then tests it:
# exactly these methods on these paths. Deleting, reordering, status and
# activity wait until setup is finished.
_SETUP_AI_ALLOWED = (
    ("GET", re.compile(r"/api/ai/providers\Z")),
    ("POST", re.compile(r"/api/ai/providers\Z")),
    ("PATCH", re.compile(r"/api/ai/providers/[0-9]+\Z")),
    ("POST", re.compile(r"/api/ai/providers/[0-9]+/test\Z")),
)


def _setup_api_allowed(method: str, path: str) -> bool:
    if path in _SETUP_API_ALLOWED:
        return True
    # KV PATCH/reset endpoints have a key suffix; allow those too.
    if path.startswith("/api/settings/kv/"):
        return True
    return any(method == allowed and pattern.match(path)
               for allowed, pattern in _SETUP_AI_ALLOWED)


@app.after_request
def _security_headers(resp):
    """Set defensive headers on every response.

    - CSP locks scripts to self (drops the unpkg.com surface from earlier).
      'unsafe-inline' is needed for the small <script> block in
      _shell.html; could be removed by extracting it.
    - Tighten cookie scope to same-site Strict — cross-site links won't
      carry the king cookie even if the user clicks them.
    - Ban framing entirely.
    """
    csp = (
        "default-src 'self'; "
        "img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    resp.headers.setdefault("Content-Security-Policy", csp)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Permissions-Policy",
        "camera=(self), microphone=(), screen-wake-lock=(self)",
    )
    if config.FORCE_HTTPS or request.is_secure:
        resp.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    # Don't cache API responses (avoid stale data after writes)
    if request.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    started = getattr(request, "_king_started", None)
    if started is not None:
        log.info(
            "request method=%s path=%s status=%s duration_ms=%.1f",
            request.method,
            request.path,
            resp.status_code,
            (time.monotonic() - started) * 1000,
        )
    return resp


@app.before_request
def _start_request_timer():
    request._king_started = time.monotonic()


@app.before_request
def _route_size_limit():
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    limit = (
        BACKUP_UPLOAD_MAX_BYTES + 64 * 1024
        if request.path == "/api/data/backup/validate"
        else image_processing.MAX_INPUT_BYTES + 64 * 1024
    )
    if request.content_length is not None and request.content_length > limit:
        raise RequestEntityTooLarge()
    return None


@app.before_request
def _csrf_check():
    """Every non-GET /api/* call must carry the per-session CSRF token in
    X-CSRF-Token, matching session.csrf_token, plus X-Requested-With.

    There is no exemption: a browser gets its token from /api/csrf-token
    (a GET), so a write without a session token is refused.
    """
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    if not request.path.startswith("/api/"):
        return None
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        return jsonify({"error": "CSRF: missing X-Requested-With"}), 403
    sent = request.headers.get("X-CSRF-Token") or ""
    expected = session.get("csrf_token") or ""
    if not expected:
        return jsonify({"error": "CSRF: no token for this session"}), 403
    # Constant-time compare to avoid timing oracles
    if not hmac.compare_digest(sent, expected):
        return jsonify({"error": "CSRF: token mismatch"}), 403
    return None


@app.route("/api/csrf-token")
def csrf_token():
    """Issue (or echo) this browser session's CSRF token. No CORS header is
    ever sent, so another site can neither read the response nor attach the
    SameSite=Strict cookie the token belongs to."""
    if not session.get("csrf_token"):
        session["csrf_token"] = secrets.token_urlsafe(32)
        session.permanent = True
    return jsonify({"csrf_token": session["csrf_token"]})


@app.before_request
def _setup_gate():
    """Send every page to /setup until the wizard is finished, and away
    from /setup once it is."""
    if request.path in _SETUP_EXEMPT_PATHS or request.path.startswith("/static/"):
        if request.path == "/setup" and db.setup_completed():
            return redirect("/")
        return None
    if not db.setup_completed():
        if request.path.startswith("/api/"):
            # Wizard-needed endpoints pass through; everything else 409.
            if _setup_api_allowed(request.method, request.path):
                return None
            return jsonify({"error": "setup_required"}), 409
        return redirect("/setup")
    return None


# --- pages -----------------------------------------------------------------

@app.route("/")
def index():
    """Default landing → /today. The week grid moved to /week as part of
    the daily-ritual redesign — `/` should answer the user's #1 question
    ("what am I cooking tonight?") in 1 second, not show a 7×4 grid."""
    return redirect("/today")


@app.route("/today")
def today_page():
    return render_template("today.html")


@app.route("/week")
def week_page():
    return render_template("week.html")


@app.route("/setup")
def setup_page():
    return render_template("setup.html")


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/recipes")
def recipes_page():
    return render_template("recipes.html")


@app.route("/recipes/<int:rid>")
def recipe_page(rid: int):
    return render_template("recipe_detail.html", rid=rid)


@app.route("/recipes/<int:rid>/cook")
def guided_cook_page(rid: int):
    return render_template("guided_cook.html", rid=rid)


@app.route("/pantry")
def pantry_page():
    return render_template("pantry.html")


@app.route("/log")
def log_page():
    return render_template("log.html")


@app.route("/shopping")
def shopping_page():
    return render_template("shopping.html")


@app.route("/scan")
def scan_page():
    return render_template("scan.html")


@app.route("/health")
def health():
    checks = {"database": False, "nutrition": False}
    try:
        db._conn().execute("SELECT 1").fetchone()
        checks["database"] = True
        uri = f"file:{config.NUTRITION_DB}?mode=ro&immutable=1"
        nutrition = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            nutrition.execute("SELECT 1 FROM ingredients LIMIT 1").fetchone()
            checks["nutrition"] = True
        finally:
            nutrition.close()
    except (OSError, sqlite3.Error):
        log.exception("readiness check failed")
    ready = all(checks.values())
    return jsonify({
        "status": "ok" if ready else "degraded",
        "checks": checks,
        "schema_version": db.SCHEMA_VERSION,
    }), 200 if ready else 503


@app.route("/favicon.svg")
def favicon():
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="4" fill="#0a0a0a"/>'
        '<text x="16" y="22" text-anchor="middle" font-size="20" '
        'font-family="Helvetica" font-weight="700" fill="#f5d90a">K</text>'
        "</svg>",
        200,
        {"Content-Type": "image/svg+xml"},
    )


# --- API: settings ---------------------------------------------------------

@app.route("/api/settings", methods=["GET"])
def get_settings():
    """Full settings view: profile + preferences + KV. AI provider keys are
    in GET /api/ai/providers ({set, length} only); the `env` field went in
    4.0.0 (plan H7)."""
    return jsonify({
        "profile": db.get_user_profile(),
        "preferences": db.get_preferences(),
        "kv": app_settings.kv_all(),
        "setup_completed": db.setup_completed(),
    })


@app.route("/api/settings/profile", methods=["PATCH"])
def patch_profile():
    body = object_body(request)
    allowed = {"weight_kg", "height_cm", "age_years", "sex",
               "activity_level", "goal",
               "training_kcal_delta", "training_protein_delta"}
    reject_unknown(body, allowed)
    payload = {}
    number_fields = {
        "weight_kg": (20, 500),
        "height_cm": (80, 260),
        "age_years": (14, 120),
        "training_kcal_delta": (-1000, 3000),
        "training_protein_delta": (-200, 500),
    }
    for key, (minimum, maximum) in number_fields.items():
        if key in body:
            parser = integer if key in {
                "age_years", "training_kcal_delta", "training_protein_delta"
            } else finite_number
            payload[key] = parser(
                body[key], key, required=True, minimum=minimum, maximum=maximum
            )
    choices = {
        "sex": {"m", "f"},
        "activity_level": {"sedentary", "light", "moderate", "active", "very_active"},
        "goal": {"cut", "maintain", "bulk"},
    }
    for key, values in choices.items():
        if key in body:
            payload[key] = enum(body[key], key, values, required=True)
    if not payload:
        raise ValidationError("no fields")
    db.update_user_profile(**payload)
    # Recompute targets if all stats are present.
    profile = db.get_user_profile()
    required = ("weight_kg", "height_cm", "age_years", "sex",
                "activity_level", "goal")
    if all(profile.get(k) is not None for k in required):
        t = targets_mod.compute(profile)
        db.update_user_profile(
            rest_kcal_target=t["rest_kcal"],
            rest_protein_g=t["rest_protein_g"],
            rest_carbs_g=t["rest_carbs_g"],
            rest_fat_g=t["rest_fat_g"],
        )
    return jsonify({"ok": True, "profile": db.get_user_profile()})


@app.route("/api/settings/preferences", methods=["PATCH"])
def patch_preferences():
    body = object_body(request)
    allowed = {"equipment", "dislikes", "allergies", "favorites", "supermarkets"}
    reject_unknown(body, allowed)
    payload = {}
    for key in ("equipment", "dislikes", "allergies", "supermarkets"):
        if key in body:
            payload[key] = string_list(
                body[key], key, max_items=50, item_length=100
            )
    if "favorites" in body:
        if not isinstance(body["favorites"], list) or len(body["favorites"]) > 500:
            raise ValidationError("must be a list of recipe IDs", field="favorites")
        favorites = [
            integer(value, f"favorites[{index}]", required=True, minimum=1)
            for index, value in enumerate(body["favorites"])
        ]
        existing = {
            row["id"] for row in db._conn().execute(
                "SELECT id FROM recipes WHERE archived_at IS NULL"
            ).fetchall()
        }
        if any(value not in existing for value in favorites):
            raise ValidationError("contains an unknown recipe ID", field="favorites")
        payload["favorites"] = list(dict.fromkeys(favorites))
    if not payload:
        raise ValidationError("no fields")
    # One transaction: removing an allergy term and dropping the exceptions
    # that lifted it either both happen or neither does.
    with db.tx():
        db.update_preferences(**payload)
        if "allergies" in payload:
            _drop_stale_allergy_exceptions(payload["allergies"])
    return jsonify({"ok": True, "preferences": db.get_preferences()})


def _drop_stale_allergy_exceptions(allergies: list[str]) -> None:
    """Keep only exception terms that are still allergy terms (lowercase).

    Runs inside the caller's transaction (kv_set writes through the same
    per-thread connection and does not commit on its own).
    """
    current, _ = planner_solver.preference_terms({"allergies": allergies})
    stored = db.kv_get(planner_solver.ALLERGY_EXCEPTIONS_KEY)
    if not isinstance(stored, dict) or not stored:
        return
    kept = {}
    for recipe_id, terms in stored.items():
        if not isinstance(terms, list):
            continue
        remaining = [
            term for term in terms
            if isinstance(term, str) and term.strip().lower() in current
        ]
        if remaining:
            kept[recipe_id] = remaining
    if kept != stored:
        db.kv_set(planner_solver.ALLERGY_EXCEPTIONS_KEY, kept, is_default=False)


@app.route("/api/preferences/term-matches", methods=["GET"])
def get_preference_term_matches():
    """Per allergy and dislike term, the recipes the planner excludes.

    Same matcher as the planner (planner.solver.term_hits)."""
    return jsonify(planner_solver.term_matches())


_EDITABLE_KV = {
    "slot_kcal_split", "cook_time_budget_min", "rotation_window_days",
    "favorites_bypass_mode", "default_servings", "leftover_behavior",
    "prepared_shelf_life_days", "frozen_shelf_life_days",
    "aisle_order", "shopping_include_optional", "barcode_online_lookup",
    "translation_mode",
    "timezone", "planner_preserve_manual", "expiry_days_by_category",
    "macro_split_override", "difficulty_labels", "training_delta_per_slot",
    "weekday_set", "allergy_exceptions", "planner_slots",
    "ai_generate_local_only",
}


def _validated_planner_slots(value) -> dict:
    """{"mon": [slots], ..., "sun": [slots]} -> normalised copy, or 422.

    All seven weekdays ("mon".."sun", the planner's DAY_OF_WEEK) must be
    present: a missing day is an error rather than a silent default. Each
    is a list of meal slots (the planner's SLOTS), without duplicates; an
    empty list plans nothing that day. Slots are stored in meal order.
    """
    days = planner_solver.DAY_OF_WEEK
    slots = planner_solver.SLOTS
    if not isinstance(value, dict):
        raise ValidationError(
            "must be an object of weekdays to meal slots", field="value"
        )
    if any(day not in days for day in value):
        raise ValidationError(
            "weekdays must be mon, tue, wed, thu, fri, sat, sun", field="value"
        )
    if set(value) != set(days):
        raise ValidationError("must define all seven days", field="value")
    parsed: dict[str, list[str]] = {}
    for day in days:
        listed = value[day]
        if not isinstance(listed, list):
            raise ValidationError(
                "must be a list of meal slots", field=f"value.{day}"
            )
        seen: set[str] = set()
        for index, slot in enumerate(listed):
            if not isinstance(slot, str) or slot not in slots:
                raise ValidationError(
                    "must be breakfast, lunch, dinner or snack",
                    field=f"value.{day}[{index}]",
                )
            if slot in seen:
                raise ValidationError(
                    "is listed twice", field=f"value.{day}[{index}]"
                )
            seen.add(slot)
        parsed[day] = [slot for slot in slots if slot in seen]
    return parsed


_MAX_EXCEPTION_RECIPES = 50
_MAX_EXCEPTION_TERMS = 20


def _validated_allergy_exceptions(value) -> dict:
    """{"<recipe_id>": [allergy terms]} -> normalised copy, or 422.

    Recipe ids must exist (archived recipes included: deletion archives and
    their exceptions are kept). Terms are lowercased and must be current
    allergy terms. Empty lists are dropped.
    """
    if not isinstance(value, dict):
        raise ValidationError(
            "must be an object of recipe IDs to allergy terms", field="value"
        )
    if len(value) > _MAX_EXCEPTION_RECIPES:
        raise ValidationError(
            f"must have at most {_MAX_EXCEPTION_RECIPES} recipes", field="value"
        )
    allergies, _ = planner_solver.preference_terms(db.get_preferences())
    parsed: dict[int, list[str]] = {}
    for recipe_key, terms in value.items():
        recipe_id = planner_solver.exception_recipe_id(recipe_key)
        if recipe_id is None:
            raise ValidationError(
                "recipe IDs must be positive whole numbers", field="value"
            )
        field = f"value.{recipe_key}"
        if not isinstance(terms, list):
            raise ValidationError("must be a list of allergy terms", field=field)
        if len(terms) > _MAX_EXCEPTION_TERMS:
            raise ValidationError(
                f"must have at most {_MAX_EXCEPTION_TERMS} terms", field=field
            )
        cleaned: list[str] = []
        for index, term in enumerate(terms):
            if not isinstance(term, str):
                raise ValidationError("must be text", field=f"{field}[{index}]")
            term = term.strip().lower()
            if term not in allergies:
                raise ValidationError(
                    "is not one of your allergy terms", field=f"{field}[{index}]"
                )
            if term not in cleaned:
                cleaned.append(term)
        if not db._conn().execute(
            "SELECT 1 FROM recipes WHERE id = ?", (recipe_id,)
        ).fetchone():
            raise ValidationError("contains an unknown recipe ID", field=field)
        if cleaned:
            parsed[recipe_id] = sorted(cleaned)
    return {str(recipe_id): parsed[recipe_id] for recipe_id in sorted(parsed)}


def _validated_kv_value(key: str, value):
    if key == "allergy_exceptions":
        return _validated_allergy_exceptions(value)
    if key == "planner_slots":
        return _validated_planner_slots(value)
    if key == "slot_kcal_split":
        if not isinstance(value, dict) or set(value) != set(meal_service.SLOTS):
            raise ValidationError("must define all four meal slots", field="value")
        parsed = {
            slot: finite_number(
                value[slot], f"value.{slot}", required=True, minimum=0, maximum=1
            )
            for slot in meal_service.SLOTS
        }
        if abs(sum(parsed.values()) - 1.0) > 0.001:
            raise ValidationError("slot split must total 1.0", field="value")
        return parsed
    if key == "cook_time_budget_min":
        days = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        if not isinstance(value, dict) or set(value) != days:
            raise ValidationError("must define all seven days", field="value")
        return {
            day: integer(
                value[day], f"value.{day}", required=True, minimum=0, maximum=480
            )
            for day in days
        }
    if key == "rotation_window_days":
        return integer(value, "value", required=True, minimum=0, maximum=365)
    if key == "favorites_bypass_mode":
        return enum(
            value, "value", {"always", "max_once_per_week", "off"}, required=True
        )
    if key == "default_servings":
        return finite_number(value, "value", required=True, minimum=0.1, maximum=50)
    if key == "leftover_behavior":
        return enum(
            value,
            "value",
            {"next_day_lunch", "same_day", "manual"},
            required=True,
        )
    if key in {"prepared_shelf_life_days", "frozen_shelf_life_days"}:
        return integer(value, "value", required=True, minimum=1, maximum=730)
    if key == "aisle_order":
        result = string_list(value, "value", max_items=20, item_length=30)
        if len(set(result)) != len(result) or "other" not in result:
            raise ValidationError(
                "aisle order must be unique and include other", field="value"
            )
        return result
    if key in {
        "shopping_include_optional",
        "barcode_online_lookup",
        "planner_preserve_manual",
        "ai_generate_local_only",
    }:
        if not isinstance(value, bool):
            raise ValidationError("must be true or false", field="value")
        return value
    if key == "translation_mode":
        return enum(
            value, "value", {"hover", "side_by_side", "italian_only"}, required=True
        )
    if key == "timezone":
        zone = text(value, "value", required=True, max_length=100)
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            raise ValidationError("unknown IANA timezone", field="value")
        return zone
    if key in {"difficulty_labels", "weekday_set"}:
        return string_list(value, "value", max_items=10, item_length=30)
    if key in {
        "expiry_days_by_category", "macro_split_override", "training_delta_per_slot"
    }:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValidationError("must be an object or null", field="value")
        # Every consumer does arithmetic on these values (expiry uses
        # timedelta(days=...), the planner scales macros), so a string or a
        # huge float here is an unhandled TypeError/OverflowError on an
        # unrelated request later. Validate at the gate instead.
        if len(value) > 50:
            raise ValidationError("must have at most 50 keys", field="value")
        parsed: dict = {}
        for name in sorted(value):
            label = text(
                name, f"value.{name}", required=True, max_length=60
            )
            if key == "expiry_days_by_category":
                parsed[label] = integer(
                    value[name], f"value.{name}", required=True,
                    minimum=0, maximum=3650,
                )
            else:
                parsed[label] = finite_number(
                    value[name], f"value.{name}", required=True,
                    minimum=-10_000, maximum=10_000,
                )
        return parsed
    raise ValidationError("setting is not editable")


@app.route("/api/settings/kv/<key>", methods=["PATCH"])
def patch_kv(key: str):
    if key not in _EDITABLE_KV:
        return jsonify({"error": "unknown key"}), 404
    body = object_body(request)
    reject_unknown(body, {"value"})
    if "value" not in body:
        raise ValidationError("missing value", field="value")
    # Validate and write in one transaction: allergy_exceptions is checked
    # against the current allergy terms and recipes, which a concurrent
    # request must not change in between.
    with db.tx():
        value = _validated_kv_value(key, body["value"])
        app_settings.kv_set(key, value, is_default=False)
    return jsonify({"ok": True, "value": value})


@app.route("/api/settings/kv/<key>/reset", methods=["POST"])
def reset_kv(key: str):
    if key not in _EDITABLE_KV:
        return jsonify({"error": "unknown key"}), 404
    ok = app_settings.kv_reset(key)
    if not ok:
        return jsonify({"error": "unknown key"}), 404
    return jsonify({"ok": True, "value": db.KV_DEFAULTS[key]})


# Fixed sentences of the manual provider Test (plan §3.2, Decision 14): an
# outcome code of ai.router.Router.test_provider picks one; no provider text
# is ever returned or logged.
_TEST_SENTENCES = {
    "ok": "Test passed. The key is valid and the models exist.",
    # R2.6: a pass of a provider with no key (a local server) says nothing
    # about a key.
    "ok_no_key": "Test passed. The server answered and the models exist.",
    "no_key": "No key set.",
    "no_model": "Set a model for at least one role first.",
    "unsupported": "This provider cannot be tested in this version.",
    "rate_limited": "Rate-limited. Try again in a minute.",
    "server_error": "The provider could not answer right now. Try again later.",
    "connect_failed": "Network error reaching the provider.",
    "connect_timeout": "Network error reaching the provider.",
    "timeout": "Network error reaching the provider.",
    "network_error": "Network error reaching the provider.",
    # R2.3 (plan §3.3): the provider's address, checked before every Test.
    "unresolvable": "The provider's address could not be resolved. "
                    "Check the network and try again.",
    "boundary_violation": "The provider's address no longer has the class it "
                          "was saved with, so King will not use it. Check the "
                          "address, or save it again.",
    # R2.5: the model-list probe of an OpenAI-compatible server.
    "model_not_found": "The server answered, but a model was not found. "
                       "Check the model names.",
    "bad_base_url": "The server has no model list at this address. Check the "
                    "base URL (it usually ends in /v1).",
}
_TEST_MISCONFIGURED = {
    403: "Key rejected (403). Check that the API is enabled for this key.",
    404: "A model was not found. Check the model names.",
}
_TEST_KEY_INVALID = "Key invalid. Check the key and try again."
# A 401/403 from a provider with no key set: it asks for one.
_TEST_NEEDS_KEY = "The server refused the request: it may need a key. Add its key and test again."
_TEST_FAILED = "Key test failed. Check the key and try again."
_TEST_FAILED_NO_KEY = "Test failed. Check the provider's settings and try again."
AI_PROVIDER_NOT_FOUND = "No such AI provider."
AI_SETTINGS_UNAVAILABLE = "AI settings are not available right now. Try again in a moment."


def _test_sentence(outcome, key_set: bool = True) -> str:
    """The fixed sentence of a Test outcome. `key_set`: the provider has a
    key, so a pass or a refusal may speak of it."""
    if outcome.code == "ok" and not key_set:
        return _TEST_SENTENCES["ok_no_key"]
    if outcome.code == "misconfigured":
        if outcome.http_status in (401, 403) and not key_set:
            return _TEST_NEEDS_KEY
        return _TEST_MISCONFIGURED.get(outcome.http_status, _TEST_KEY_INVALID)
    return _TEST_SENTENCES.get(outcome.code,
                               _TEST_FAILED if key_set else _TEST_FAILED_NO_KEY)


def _key_set(p) -> bool:
    """Whether provider `p` has a key (blank is none), for the sentences."""
    try:
        return bool((_ai_key(p) or "").strip())
    except Exception:
        return False


def _run_provider_test(provider_id: int):
    """The manual Test of a saved provider with its saved key, through the
    AI layer (adapter + transport rules); a JSON answer with a fixed
    sentence. Logs a class name only."""
    try:
        p = ai_store.provider(provider_id)
        if p is None:
            return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
        outcome = ai_router.default_router().test_provider(provider_id)
    except Exception as exc:  # a store error or a bug: no text, no traceback
        failed = type(exc).__name__
    else:
        if outcome.code == "not_found":
            return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
        return jsonify({"ok": outcome.ok,
                        "message": _test_sentence(outcome, _key_set(p))}), 200
    log.warning("ai provider test failed: %s", failed)
    return jsonify({"ok": False, "message": _TEST_FAILED}), 200


# --- API: AI providers and activity (plan §3.2, §3.4, §3.8; R1.8) -------

AI_STATUS_UNAVAILABLE = "AI status is not available right now. Try again in a moment."

# The HTTP status of an AIUnavailable reason (ai.router.REASONS) on a route
# that runs a task: the daily cap is 429, a text too long for every
# configured provider 422 (the request itself cannot be served; trying
# again will not help), anything else 503 (AI off or unavailable now).
AI_REASON_STATUS = {"cap_reached": 429, "too_long": 422}


def _ai_unavailable(e):
    """The JSON answer for an AIUnavailable: its fixed sentence only."""
    return jsonify({"error": e.message}), AI_REASON_STATUS.get(e.reason, 503)


def _cap_value(cap):
    """A task's daily_cap for JSON: its count, or None for UNLIMITED."""
    return cap if type(cap) is int else None


# R3.6 [owner H3]: the switch "Typed recipe requests stay on your local AI"
# (settings_kv, off by default) and the task POST /api/recipes/generate runs
# for each position: the personal task goes only to a local AI the owner
# confirmed (never a hosted or an unconfirmed private provider); the generic
# one to any eligible provider. Both share one 5-per-day count (§3.5).
GENERATE_LOCAL_ONLY_KEY = "ai_generate_local_only"
GENERATE_TASK = "recipe_generate"
GENERATE_LOCAL_TASK = "recipe_generate_local"
# The switch could not be read (review #62): generation fails closed, since
# the switch may be on, so nothing is run and nothing is sent.
GENERATE_UNAVAILABLE = "Recipe generation is not available right now. Try again in a moment."


def _generate_task() -> str:
    """The task "Generate with AI" runs now (raises sqlite3.Error)."""
    if app_settings.kv_get(GENERATE_LOCAL_ONLY_KEY):
        return GENERATE_LOCAL_TASK
    return GENERATE_TASK


def _provider_view(p) -> dict:
    """A provider as Settings shows it. The key never: only whether one is
    set and its length, {set, length} (from app.env, through the AI layer's
    key source); `key_set` repeats `key.set` for the Release 1 page.
    `context_tokens` is the figure in force (the owner's, else the class
    default), `context_tokens_set` the owner's (null: none),
    `context_tokens_default` the class default (null: none).
    `nutrition_model`: the model the nutrition tasks use on this provider
    in place of its fast model (4.3.0; null: none; private providers only).
    `rung`: the structured-output rung this worker would use next (R2.5
    ladder; null for a kind without one). `local_confirmed`: the owner
    confirmed it as local for the URL it has now (R3.1), with
    `local_confirmed_at` when (null otherwise); the URL the confirmation
    was given for is not shown (it is `base_url` while confirmed)."""
    try:
        key = (_ai_key(p) or "").strip()
    except Exception:
        key = ""
    router = ai_router.default_router()
    return {
        "id": p.id,
        "label": p.label,
        "kind": p.kind,
        "base_url": p.base_url,
        "locality": p.locality,
        "enabled": p.enabled,
        "priority": p.priority,
        "models": dict(p.models),
        "daily_caps": dict(p.daily_caps),
        "context_tokens": p.context_tokens,
        "context_tokens_set": p.context_tokens_set,
        "context_tokens_default": ai_store.default_context_tokens(p.address_class),
        "nutrition_model": p.nutrition_model,
        "key": {"set": bool(key), "length": len(key)},
        "key_set": bool(key),
        "state": router.provider_state(p),
        "rung": router.rung(p),
        "local_confirmed": p.confirmed,
        "local_confirmed_at": p.local_confirmed_at if p.confirmed else None,
    }


@app.route("/api/ai/status", methods=["GET"])
def ai_status():
    """Per task: `ready` / `offline` / `off` with the reason's fixed
    sentence and, when ready, the provider it would be sent to first (the
    "Sent to:" line, Decision 1). `generate_task`: the task "Generate with
    AI" runs now (R3.6: recipe_generate_local while typed requests stay on
    the local AI). From configuration, stored class and breaker only: no
    network I/O (§3.4)."""
    try:
        generate_task = _generate_task()
        tasks = {}
        for task in ai.registered_tasks():
            a = ai.available(task.name)
            tasks[task.name] = {
                "state": a.state,
                "reason": a.reason,
                "message": ai_router.REASONS.get(a.reason) if a.reason else None,
                "provider": a.provider_label,
                "role": task.role,
                "privacy": task.privacy,
                "daily_cap": _cap_value(task.daily_cap),
            }
    except sqlite3.Error as exc:
        log.warning("ai status unavailable: %s", type(exc).__name__)
        return jsonify({"error": AI_STATUS_UNAVAILABLE}), 503
    return jsonify({"tasks": tasks, "generate_task": generate_task})


@app.route("/api/ai/usage", methods=["GET"])
def ai_usage():
    """AI activity (§3.8): `today` (UTC day), `week` (7 days), `month` (30
    days), grouped by task, provider label, locality, privacy, status and
    refusal reason (ai.store.activity); `ledger` (R3.5): the same windows
    grouped by privacy, locality and whether anything was sent, each group
    with a fixed label (ai.store.ledger); `tasks`: each task's daily_cap and
    the runs counted today against it (those of every task sharing the
    count: Task.cap_tasks, §3.5); `providers`: each provider's cap per role and
    the attempts counted today. Days are UTC days."""
    try:
        now = datetime.now(timezone.utc)
        groups = ai_store.activity(now=now)
        ledger = ai_store.ledger(now=now)
        tasks = [{
            "task": task.name,
            "role": task.role,
            "daily_cap": _cap_value(task.daily_cap),
            "runs_today": ai_store.task_runs_today(task.cap_tasks),
        } for task in ai.registered_tasks()]
        providers = [{
            "id": p.id,
            "label": p.label,
            "role": role,
            "daily_cap": p.daily_cap(role),
            "used_today": ai_store.provider_attempts_today(p.id, role),
        } for p in ai_store.providers(enabled_only=False)
            for role in ("fast", "quality", "vision") if p.model(role)]
    except sqlite3.Error as exc:
        log.warning("ai usage unavailable: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    return jsonify({**groups, "ledger": ledger, "tasks": tasks,
                    "providers": providers})


@app.route("/api/ai/providers", methods=["GET"])
def ai_providers():
    """The stored AI providers in priority order (keys never returned:
    {set, length} only), the kinds that can be added, the daily cap the
    form suggests for an internet provider (§3.4: 50), and per kind the
    smallest context figure a provider may be given (_context_floor)."""
    try:
        providers = [_provider_view(p)
                     for p in ai_store.providers(enabled_only=False)]
    except sqlite3.Error as exc:
        log.warning("ai providers unavailable: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    return jsonify({"providers": providers,
                    "kinds": list(ai_store.CREATABLE_KINDS),
                    "suggested_daily_cap": ai_store.SUGGESTED_DAILY_CAP,
                    "context_tokens_min": {
                        kind: _context_floor(kind)
                        for kind in ai_store.CREATABLE_KINDS}})


# Provider writes (R2.4). A refused change answers 400 {error, field?} with
# a fixed sentence; a submitted value (a key above all) is never echoed.
AI_KEY_FIELD = "key"
AI_CREATE_FIELDS = (
    "Only kind, label, base_url, enabled, priority, models, daily_caps, "
    "context_tokens, nutrition_model and key can be set here.")
AI_EDIT_FIELDS = (
    "Only label, base_url, enabled, priority, models, daily_caps, "
    "context_tokens, nutrition_model and key can be changed here.")
AI_KEY_EMPTY = "The key is empty. To remove the key, send null."
AI_KEY_NOT_SAVED = "The key could not be saved. Try again."
AI_DELETE_NO_BODY = "Deleting takes no parameters."


def _context_floor(kind: str) -> int:
    """The smallest context figure a provider of `kind` may be given: the
    store's lower bound, or more when the shortest request of a registered
    task needs more (ai.router.Router.context_floor; R2.6, review #37b)."""
    try:
        need = ai_router.default_router().context_floor(kind)
    except Exception as exc:  # a task that cannot be built: the store's bound
        log.warning("ai context floor unavailable for %s: %s", kind,
                    type(exc).__name__)
        need = None
    return max(ai_store.MIN_CONTEXT_TOKENS, need or 0)


def _check_context_figure(kind, body: dict) -> None:
    """Refuse a context figure below _context_floor(kind) before anything is
    stored (InvalidChange, a fixed sentence naming the least figure).
    Absent, null (the class default) or not an integer: left to the store,
    which validates the type and the bounds."""
    value = body.get("context_tokens")
    if type(value) is not int or kind not in ai_store.CREATABLE_KINDS:
        return
    floor = _context_floor(kind)
    if ai_store.MIN_CONTEXT_TOKENS <= value < floor:
        raise ai_store.InvalidChange("context_tokens", (
            f"Must be at least {floor}: the shortest request of every AI "
            "feature needs that much. Leave it empty for the default."))


def _ai_refused(field: str | None, message: str):
    out = {"error": message}
    if field:
        out["field"] = field
    return jsonify(out), 400


def _ai_key_change(body: dict) -> tuple[bool, str | None]:
    """The `key` of a provider write: (given, value). Absent: (False,
    None), the key is left alone. null: (True, None), the key is removed
    (its app.env line written empty). A string: stripped, then it must pass
    settings.valid_key (printable, no spaces, quotes, #, $ or backslash);
    an empty one is refused (AI_KEY_EMPTY: removal is explicit)."""
    if AI_KEY_FIELD not in body:
        return False, None
    value = body[AI_KEY_FIELD]
    if value is None:
        return True, None
    if not isinstance(value, str):
        raise ai_store.InvalidChange(AI_KEY_FIELD, app_settings.KEY_INVALID)
    value = value.strip()
    if not value:
        raise ai_store.InvalidChange(AI_KEY_FIELD, AI_KEY_EMPTY)
    if not app_settings.valid_key(value):
        raise ai_store.InvalidChange(AI_KEY_FIELD, app_settings.KEY_INVALID)
    return True, value


def _save_provider_key(p, value: str | None) -> bool:
    """Write provider `p`'s key line (value None: the empty line) through
    settings.set_provider_key: app.env at 0600 with every other line kept,
    then the overlay."""
    return app_settings.set_provider_key(
        app_settings.provider_key_name(p.kind, p.id), value)


class _KeyNotSaved(Exception):
    """The new provider's key line could not be written: its creation is
    rolled back (ai_provider_create)."""


@app.route("/api/ai/providers", methods=["POST"])
@limiter.limit("30 per hour")
def ai_provider_create():
    """Add a provider (R2.4): {kind: gemini | openai_compat, label,
    base_url (openai_compat), enabled, priority, models, daily_caps,
    context_tokens, nutrition_model, key} (ai.store.create_provider; `key` optional). The
    base URL is classified before anything is stored: refused or
    unresolvable -> 400 with its sentence, nothing stored. The new id's key
    line is always written (empty without a key), inside the creating
    transaction before its commit (store.create_provider's before_commit):
    a new provider never inherits a stale line, and no committed provider
    can exist whose line was not written (R2.5: a crash in between leaves
    no row). A failed key write stores nothing (500). 201 {ok, provider}."""
    try:
        body = object_body(request)
        if any(name not in ai_store.CREATABLE and name != AI_KEY_FIELD
               for name in body):
            return _ai_refused(None, AI_CREATE_FIELDS)
        _, key = _ai_key_change(body)
        _check_context_figure(body.get("kind"), body)
        spec = {k: v for k, v in body.items() if k != AI_KEY_FIELD}

        def write_key(provider) -> None:
            if not _save_provider_key(provider, key):
                raise _KeyNotSaved()
        created = ai_store.create_provider(
            spec, resolver=ai_router.default_router().resolver,
            before_commit=write_key)
    except ValidationError as exc:
        return _ai_refused(exc.field, exc.message)
    except ai_store.InvalidChange as exc:
        return _ai_refused(exc.field, exc.message)
    except _KeyNotSaved:
        log.warning("ai provider create: key line not written; nothing stored")
        return jsonify({"error": AI_KEY_NOT_SAVED}), 500
    except sqlite3.Error as exc:
        log.warning("ai provider create failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    return jsonify({"ok": True, "provider": _provider_view(created)}), 201


@app.route("/api/ai/providers/<int:provider_id>", methods=["PATCH"])
@limiter.limit("60 per hour")
def ai_provider_patch(provider_id: int):
    """Edit a provider: label, base_url, enabled, priority, models,
    daily_caps, context_tokens, nutrition_model (ai.store.update_provider validates each;
    a new base URL is re-classified, its local confirmation and boundary
    violation cleared) and `key`: a string sets it, null removes it (the
    line written empty), absent leaves it. The key is never echoed.
    400 {error, field?} for a refused change, nothing written. A provider
    deleted while its key was being written gets its line emptied again
    and answers 404 (R2.6). 60 requests an hour."""
    try:
        body = object_body(request)
        if any(name not in ai_store.EDITABLE and name != AI_KEY_FIELD
               for name in body):
            return _ai_refused(None, AI_EDIT_FIELDS)
        key_given, key = _ai_key_change(body)
        changes = {k: v for k, v in body.items() if k != AI_KEY_FIELD}
        if type(changes.get("context_tokens")) is int:
            stored = ai_store.provider(provider_id)
            if stored is None:
                return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
            _check_context_figure(stored.kind, changes)
        if changes:
            updated = ai_store.update_provider(
                provider_id, changes, resolver=ai_router.default_router().resolver)
        elif key_given:
            updated = ai_store.provider(provider_id)
        else:
            return _ai_refused(None, ai_store.NOTHING_TO_CHANGE)
    except ValidationError as exc:
        return _ai_refused(exc.field, exc.message)
    except ai_store.InvalidChange as exc:
        return _ai_refused(exc.field, exc.message)
    except sqlite3.Error as exc:
        log.warning("ai provider update failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    if updated is None:
        return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
    if key_given:
        if not _save_provider_key(updated, key):
            return jsonify({"error": AI_KEY_NOT_SAVED}), 500
        # A DELETE between the update and this write emptied the line
        # first: the key just written must not outlive its provider.
        try:
            gone = ai_store.provider(provider_id) is None
        except sqlite3.Error as exc:
            log.warning("ai provider update failed: %s", type(exc).__name__)
            return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
        if gone:
            if not _save_provider_key(updated, None):
                log.warning("ai provider %s: key line of a deleted provider "
                            "not emptied", provider_id)
                return jsonify({"error": AI_KEY_NOT_SAVED}), 500
            return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
    return jsonify({"ok": True, "provider": _provider_view(updated)})


@app.route("/api/ai/providers/<int:provider_id>", methods=["DELETE"])
@limiter.limit("30 per hour")
def ai_provider_delete(provider_id: int):
    """Delete a provider (Gemini too: owner decision 2026-12-10). Its key
    line is written empty first (Decision 8; nothing is deleted when that
    write fails), then the row and its context figure go, then the line is
    written empty once more: a key PATCH that wrote the line in between
    and checked before the row went cannot leave its key behind (R2.6).
    Its AI activity stays. With no provider left every AI task is `off`
    and the app works without AI. 200 {ok, deleted: id}. 30 an hour."""
    if request.get_json(silent=True) not in (None, {}):
        return _ai_refused(None, AI_DELETE_NO_BODY)
    try:
        p = ai_store.provider(provider_id)
    except sqlite3.Error as exc:
        log.warning("ai provider delete failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    if p is None:
        return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
    if not _save_provider_key(p, None):
        return jsonify({"error": AI_KEY_NOT_SAVED}), 500
    try:
        deleted = ai_store.delete_provider(provider_id)
    except sqlite3.Error as exc:
        log.warning("ai provider delete failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    if deleted is None:
        return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
    if not _save_provider_key(p, None):
        log.warning("ai provider %s deleted; its key line was not emptied again",
                    provider_id)
    ai_router.default_router().reset_breaker(provider_id)
    return jsonify({"ok": True, "deleted": provider_id})


@app.route("/api/ai/providers/order", methods=["POST"])
@limiter.limit("60 per hour")
def ai_provider_order():
    """Set the order providers are tried in: {ids: [every provider id,
    once, first tried first]} -> priorities 1..n (ai.store
    .reorder_providers). An unknown, missing or repeated id -> 400, nothing
    changed. 200 {ok, providers} in the new order. 60 an hour."""
    try:
        body = object_body(request)
        if set(body) != {"ids"}:
            return _ai_refused("ids", ai_store.ORDER_SENTENCE)
        ordered = ai_store.reorder_providers(body["ids"])
    except ValidationError as exc:
        return _ai_refused(exc.field, exc.message)
    except ai_store.InvalidChange as exc:
        return _ai_refused(exc.field, exc.message)
    except sqlite3.Error as exc:
        log.warning("ai provider order failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    return jsonify({"ok": True, "providers": [_provider_view(p) for p in ordered]})


@app.route("/api/ai/providers/<int:provider_id>/test", methods=["POST"])
@limiter.limit("10 per hour")
def ai_provider_test(provider_id: int):
    """The manual Test of a saved provider with its saved key (§3.2): by id
    only; the body is an empty object. A pass resets the breaker (clears
    `misconfigured`). Answers {ok, message} with a fixed sentence."""
    body = request.get_json(silent=True)
    if body not in (None, {}):
        raise ValidationError("The test takes no parameters.")
    return _run_provider_test(provider_id)


AI_CONFIRM_NO_BODY = "Confirming takes no parameters."
AI_REVOKE_NO_BODY = "Revoking takes no parameters."


# R3.1. One path for the confirmation, POST to give it and DELETE to take
# it back, as POST / DELETE /api/ai/providers add and remove a provider.
# Neither is in the setup allow-list: the wizard never confirms (the
# owner does it in Settings once setup is done). 30 an hour, as the other
# provider writes that classify an address (create) or remove (delete).
@app.route("/api/ai/providers/<int:provider_id>/confirm-local", methods=["POST"])
@limiter.limit("30 per hour")
def ai_local_confirm(provider_id: int):
    """Confirm a private provider as local (§3.3): the owner states it runs
    on their own machines. The base URL is classified again now (a name
    lookup within the save-time timeout): refused for Gemini, for a
    provider with a boundary violation, and for any provider whose
    recomputed class is not private (ai.store.confirm_local; 400 with a
    fixed sentence, nothing stored). Stored with the URL it was given for:
    a later edit of the URL clears it. The body is an empty object.
    200 {ok, provider}."""
    if request.get_json(silent=True) not in (None, {}):
        return _ai_refused(None, AI_CONFIRM_NO_BODY)
    try:
        confirmed = ai_store.confirm_local(
            provider_id, resolver=ai_router.default_router().resolver)
    except ai_store.InvalidChange as exc:
        return _ai_refused(exc.field, exc.message)
    except sqlite3.Error as exc:
        log.warning("ai provider confirm failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    if confirmed is None:
        return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
    return jsonify({"ok": True, "provider": _provider_view(confirmed)})


@app.route("/api/ai/providers/<int:provider_id>/confirm-local", methods=["DELETE"])
@limiter.limit("30 per hour")
def ai_local_revoke(provider_id: int):
    """Revoke a provider's local confirmation (ai.store.revoke_local); a
    provider that has none is answered as it is. The body is empty.
    200 {ok, provider}."""
    if request.get_json(silent=True) not in (None, {}):
        return _ai_refused(None, AI_REVOKE_NO_BODY)
    try:
        revoked = ai_store.revoke_local(provider_id)
    except sqlite3.Error as exc:
        log.warning("ai provider revoke failed: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    if revoked is None:
        return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
    return jsonify({"ok": True, "provider": _provider_view(revoked)})


# R3.4: the household context preview. It shows the owner, in their own
# browser, the household blocks a personal task puts into its request,
# built by the same call an attempt makes (ai.router.Router
# .context_preview), so the preview is what is sent. It reads the database
# only: no provider is needed, nothing is sent, no name is resolved. Not in
# the setup allow-list (household data, shown once setup is done). 60 an
# hour, as the provider edits: it is a read, but it reads every block.
AI_PREVIEW_ARGS = ("needs", "days", "week_start", "receipt_id")
AI_PREVIEW_DEFAULT_DAYS = "7"
AI_PREVIEW_FIELDS = "Only needs, days, week_start and receipt_id can be given, each once."
AI_PREVIEW_INVALID = {
    "needs": "A comma-separated list of household blocks, each once: "
             + ", ".join(ai_registry.NEEDS) + ".",
    "days": "A whole number of days, from 1 to 14.",
    "week_start": "A date, written YYYY-MM-DD.",
    "receipt_id": "A receipt number.",
}
AI_PREVIEW_NOTE = (
    "This is the household data that AI features needing it put into their "
    "requests, exactly as written. It is sent only to an AI server confirmed "
    "as local. Nothing was sent to show it here.")


@app.route("/api/ai/context-preview", methods=["GET"])
@limiter.limit("60 per hour")
def ai_context_preview():
    """The household context blocks, as a personal task's request carries
    them (ai.router.Router.context_preview). Query: `needs` (a
    comma-separated list of ai.registry.NEEDS; default every block, the
    receipt only with a `receipt_id`), `days` (recent_meals; default 7),
    `week_start` (plan_week; default this week's Monday), `receipt_id`
    (receipt_text). 200 {blocks: [{need, text}] in the order asked, note};
    400 {error, field?} with a fixed sentence for anything else. Besides
    the blocks, only fixed sentences."""
    args = request.args
    if any(k not in AI_PREVIEW_ARGS or len(args.getlist(k)) != 1 for k in args):
        return _ai_refused(None, AI_PREVIEW_FIELDS)
    if "needs" in args:
        needs = args["needs"].split(",")
    else:
        needs = [n for n in ai_registry.NEEDS
                 if n != "receipt_text" or "receipt_id" in args]
    # A parameter given empty is checked as given (400), as any other value.
    params = {"days": args.get("days", AI_PREVIEW_DEFAULT_DAYS),
              "week_start": args.get("week_start", None)}
    if params["week_start"] is None:
        params["week_start"] = _monday_of("")
    if "receipt_id" in args:
        params["receipt_id"] = args["receipt_id"]
    try:
        blocks = ai_router.default_router().context_preview(needs, params)
    except ai_registry.InputError as exc:
        field = exc.field if exc.field in AI_PREVIEW_INVALID else "needs"
        return _ai_refused(field, AI_PREVIEW_INVALID[field])
    except sqlite3.Error as exc:
        log.warning("ai context preview unavailable: %s", type(exc).__name__)
        return jsonify({"error": AI_SETTINGS_UNAVAILABLE}), 503
    return jsonify({"blocks": [{"need": n, "text": t} for n, t in blocks.items()],
                    "note": AI_PREVIEW_NOTE})


# R3.4: "Test with household data". The pantry list goes to the confirmed
# local provider through the normal personal path (ai.router.Router
# .self_test); the answer is checked against the true count and only a
# fixed sentence comes back, never the model's text. Refused (409, nothing
# read or sent) for a provider not confirmed as local. 10 an hour, as the
# manual Test; the task itself has a daily cap. Not in the setup allow-list.
AI_SELF_TEST_NO_BODY = "The household data test takes no parameters."
AI_SELF_TEST_NOT_LOCAL = ("Only a provider confirmed as local can be tested with "
                          "household data. Confirm it as local first.")
AI_SELF_TEST_SENTENCES = {
    "passed": "Passed: this server read your pantry list and counted its items "
              "correctly.",
    "wrong_count": "Failed: the server answered with the wrong number of pantry "
                   "items. Its model may be too small for household data.",
    "empty_pantry": "Not tested: the pantry is empty, so there was nothing to "
                    "count. Add an item to the pantry and test again.",
    "no_answer": "Failed: the server did not answer. Check that it is running, "
                 "then test again.",
    "no_count": "Failed: the server answered, but not with a number. Test again, "
                "or try another model.",
    "unavailable": "Failed: this server cannot take the test now. Check that it "
                   "is enabled and has a fast model.",
    "too_long": "Failed: the pantry list is too long for this server's context. "
                "Raise its context in its settings.",
    "cap_reached": "Today's limit for this test has been reached. Try again tomorrow.",
    "busy": "AI is busy with other requests. Try again in a moment.",
}
AI_SELF_TEST_FAILED = "The test could not run. Try again later."


@app.route("/api/ai/providers/<int:provider_id>/self-test", methods=["POST"])
@limiter.limit("10 per hour")
def ai_local_self_test(provider_id: int):
    """Run the household self-test on a provider confirmed as local. The
    body is an empty object. 200 {ok, code, message} (a fixed sentence);
    404 for no such provider; 409 {error} when it is not confirmed as
    local (nothing read or sent)."""
    if request.get_json(silent=True) not in (None, {}):
        return _ai_refused(None, AI_SELF_TEST_NO_BODY)
    try:
        outcome = ai_router.default_router().self_test(provider_id)
    except Exception as exc:  # a store error or a bug: no text, no traceback
        failed = type(exc).__name__
    else:
        if outcome.code == "not_found":
            return jsonify({"error": AI_PROVIDER_NOT_FOUND}), 404
        if outcome.code == "not_local":
            return jsonify({"error": AI_SELF_TEST_NOT_LOCAL}), 409
        return jsonify({"ok": outcome.ok, "code": outcome.code,
                        "message": AI_SELF_TEST_SENTENCES[outcome.code]}), 200
    log.warning("ai self-test failed: %s", failed)
    return jsonify({"ok": False, "code": "internal_error",
                    "message": AI_SELF_TEST_FAILED}), 200


@app.route("/api/settings/recompute-targets", methods=["POST"])
def recompute_targets():
    profile = db.get_user_profile()
    required = ("weight_kg", "height_cm", "age_years", "sex",
                "activity_level", "goal")
    missing = [k for k in required if profile.get(k) is None]
    if missing:
        return jsonify({"error": "missing fields", "fields": missing}), 400
    t = targets_mod.compute(profile)
    db.update_user_profile(
        rest_kcal_target=t["rest_kcal"],
        rest_protein_g=t["rest_protein_g"],
        rest_carbs_g=t["rest_carbs_g"],
        rest_fat_g=t["rest_fat_g"],
    )
    return jsonify({"ok": True, "targets": t})


# --- API: setup wizard -----------------------------------------------------

# --- API: recipes ----------------------------------------------------------

def _resolve_ingredient_for_save(line_or_obj) -> dict:
    """Take either a string ('400 g chicken thigh') or a dict (already-parsed
    fields possibly with manual macros) and produce the dict shape recipes_dao
    expects. Manual values from the form take precedence over the resolver.

    Translation is NOT done here (was a per-ingredient sync Gemini call,
    which made saving a 15-ingredient recipe block a worker thread for ~3s).
    Caller should kick off `_translate_recipe_in_background(rid)` after save.
    """
    if isinstance(line_or_obj, str):
        parsed = nutrition_resolve.parse_line(
            text(line_or_obj, "ingredient", required=True, max_length=500)
        )
        if parsed.quantity is not None and parsed.quantity <= 0:
            raise ValidationError(
                "must be greater than zero", field="ingredient.quantity"
            )
        r = nutrition_resolve.resolve(parsed)
        r["ingredient_key"] = canonical_key(
            r["display_name"], r.get("ingredient_key")
        )
        r["display_name_it"] = None
        return r
    if not isinstance(line_or_obj, dict):
        raise ValidationError("ingredient must be text or an object")
    # nutrition_key, nutrition_grams and grams_estimated are accepted and
    # ignored: the preview with a recipe_id returns them (the carry-over,
    # nutrition.ai_fill.keep_provenance), so the edit form can send its
    # items back; only the carry-over stores them. nutrition_picked: below.
    reject_unknown(line_or_obj, {
        "display_name", "raw", "quantity", "unit", "ingredient_key",
        "kcal", "protein_g", "carbs_g", "fat_g", "fiber_g", "optional",
        "nutrition_source", "nutrition_confidence", "nutrition_basis",
        "display_name_it", "grams", "source", "resolved",
        "nutrition_status", "nutrition_picked", "nutrition_key",
        "nutrition_grams", "grams_estimated",
    })
    if (
        not line_or_obj.get("display_name")
        and line_or_obj.get("raw")
        and line_or_obj.get("quantity") in (None, "")
        and line_or_obj.get("unit") in (None, "")
    ):
        return _resolve_ingredient_for_save(line_or_obj["raw"])
    # Keep structured imports structured. Rebuilding "qty unit name" text here
    # used to discard the selected dataset identity and leave stale macros when
    # a user changed an amount or match.
    raw_value = line_or_obj.get("display_name") or line_or_obj.get("raw") or ""
    display_name = text(
        raw_value, "ingredient.display_name",
        required=True, max_length=_LIMITS["ingredient_name"],
    )
    quantity = None
    if line_or_obj.get("quantity") not in (None, ""):
        quantity = finite_number(
            line_or_obj["quantity"], "ingredient.quantity",
            minimum=0.000001, maximum=1_000_000,
        )
    unit = None
    if line_or_obj.get("unit") not in (None, ""):
        unit = normalize_unit(
            text(line_or_obj["unit"], "ingredient.unit", max_length=30)
        )
    proposed_key = text(
        line_or_obj.get("ingredient_key"),
        "ingredient.ingredient_key",
        max_length=160,
    )
    base = nutrition_resolve.resolve_fields(
        display_name=display_name,
        quantity=quantity,
        unit=unit,
        ingredient_key=proposed_key,
    )
    base["optional"] = line_or_obj.get("optional", False)

    # Explicit macro values are a deliberate override. Preserve trusted
    # provenance returned by our own import preview; otherwise label them as
    # user-entered rather than implying a dataset-backed calculation.
    supplied_macros = False
    for key in ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g"):
        if key in line_or_obj and line_or_obj.get(key) not in (None, ""):
            base[key] = finite_number(
                line_or_obj[key], f"ingredient.{key}",
                minimum=0, maximum=1_000_000,
            )
            supplied_macros = True
    if supplied_macros:
        provenance_source = line_or_obj.get("nutrition_source")
        if provenance_source in {"usda", "off"}:
            base["nutrition_source"] = provenance_source
            proposed_confidence = line_or_obj.get("nutrition_confidence")
            base["nutrition_confidence"] = (
                proposed_confidence
                if proposed_confidence in {"high", "medium", "low", "unknown"}
                else "low"
            )
            proposed_basis = text(
                line_or_obj.get("nutrition_basis"),
                "ingredient.nutrition_basis",
                max_length=120,
            )
            # An ai_* basis marks a line filled by the AI pass: only the
            # carry-over (keep_provenance) may store one, never a payload.
            if proposed_basis and proposed_basis.strip().lower().startswith("ai_"):
                proposed_basis = None
            base["nutrition_basis"] = proposed_basis or "imported_profile"
        else:
            base["nutrition_source"] = "user"
            base["nutrition_confidence"] = "low"
            base["nutrition_basis"] = "user_entered"
        base["nutrition_status"] = "counted"
        base["resolved"] = True
    if "optional" in line_or_obj and not isinstance(line_or_obj["optional"], bool):
        raise ValidationError("must be true or false", field="ingredient.optional")
    # The owner picked this dataset entry in the review now (4.2.0): only a
    # real true. Any other value (the 0/1 a stored line carries back through
    # the preview or GET) is no new pick: the carry-over keeps a stored one.
    # It stays true (not 1) in the preview's items, so the PATCH that sends
    # them back sees the same new pick.
    if line_or_obj.get("nutrition_picked") is True:
        base["nutrition_picked"] = True
    base["ingredient_key"] = canonical_key(
        base["display_name"], base.get("ingredient_key")
    )
    base.setdefault("display_name_it", None)
    return base


def _ingredient_nutrition_status(item: dict) -> str:
    explicit = item.get("nutrition_status")
    if explicit in {
        "counted", "missing_amount", "unknown_unit", "no_match", "no_nutrition",
    }:
        return explicit
    if any(
        item.get(key) is not None
        for key in ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")
    ):
        return "counted"
    if item.get("quantity") is None:
        return "missing_amount"
    if item.get("nutrition_basis") in {
        "amount_not_convertible", "unit_not_convertible",
    }:
        return "unknown_unit"
    if (
        item.get("nutrition_source") in {None, "unknown", "manual"}
        or item.get("nutrition_basis") == "no_dataset_match"
    ):
        return "no_match"
    return "no_nutrition"


def _nutrition_summary(items: list[dict]) -> dict:
    statuses = {
        "counted": 0,
        "missing_amount": 0,
        "unknown_unit": 0,
        "no_match": 0,
        "no_nutrition": 0,
    }
    confidence_rank = {"unknown": 0, "low": 1, "medium": 2, "high": 3}
    counted_confidences = []
    for item in items:
        status = _ingredient_nutrition_status(item)
        item["nutrition_status"] = status
        statuses[status] += 1
        if status == "counted":
            counted_confidences.append(
                item.get("nutrition_confidence") or "unknown"
            )
    counted = statuses["counted"]
    total = len(items)
    return {
        "confidence": (
            min(counted_confidences, key=confidence_rank.get)
            if counted_confidences else "unknown"
        ),
        "sourced": counted,
        "counted": counted,
        "total": total,
        "incomplete": total - counted,
        "complete": total > 0 and counted == total,
        "empty": total == 0,
        **statuses,
    }


def _translate_recipe_in_background(rid: int) -> None:
    """Kick off a background thread that batches all of recipe `rid`'s
    ingredient names through translate_many() and writes display_name_it
    back to recipe_ingredients. Idempotent — re-runs are safe."""
    import threading

    def _worker():
        try:
            recipe = db._conn().execute(
                "SELECT name, name_it FROM recipes WHERE id = ?", (rid,)
            ).fetchone()
            ings = db._conn().execute(
                "SELECT id, display_name FROM recipe_ingredients "
                "WHERE recipe_id = ? AND (display_name_it IS NULL OR display_name_it = '')",
                (rid,),
            ).fetchall()
            names = [r["display_name"] for r in ings if r["display_name"]]
            if recipe and recipe["name"] and not recipe["name_it"]:
                names.insert(0, recipe["name"])
            if not names:
                return
            translated = i18n_translate.translate_many(names)
            with db.tx() as c:
                if recipe and recipe["name"] and not recipe["name_it"]:
                    translated_title = translated.get(recipe["name"])
                    if translated_title:
                        c.execute(
                            "UPDATE recipes SET name_it = ? WHERE id = ?",
                            (translated_title, rid),
                        )
                for r in ings:
                    it = translated.get(r["display_name"])
                    if it:
                        c.execute(
                            "UPDATE recipe_ingredients SET display_name_it = ? WHERE id = ?",
                            (it, r["id"]),
                        )
        except Exception as e:
            log.warning("background translate failed for recipe %s: %s", rid, e)
        finally:
            db.close_thread_conn()

    threading.Thread(target=_worker, daemon=True).start()


def _nutrition_ai_after_save(rid: int) -> None:
    """After a save that wrote recipe `rid`'s lines (committed): the recipe
    waits for the AI nutrition pass, and the worker is woken with it first
    (nutrition/ai_worker.py; that pass may use a hosted provider). Nothing
    here calls the AI or waits for it; with no AI configured the recipe
    just stays pending. A failure here never fails the save, which is
    already committed."""
    try:
        nutrition_ai_worker.mark_pending(rid)
    except Exception as e:
        log.warning("ai nutrition: recipe %s not marked pending (%s)",
                    rid, type(e).__name__)
    nutrition_ai_worker.kick(rid)


def _coerce_int(value, default=None, min_val=None, max_val=None):
    """Lenient int coercion for JSON bodies. None on bad input."""
    if value is None or value == "":
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if min_val is not None and n < min_val:
        n = min_val
    if max_val is not None and n > max_val:
        n = max_val
    return n


def _coerce_float(value, default=None, min_val=None, max_val=None):
    if value is None or value == "":
        return default
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    import math
    if not math.isfinite(n):
        return default
    if min_val is not None and n < min_val:
        n = min_val
    if max_val is not None and n > max_val:
        n = max_val
    return n


# Hard caps on user-supplied strings. Refuse anything beyond — pages don't
# render multi-megabyte recipe names anyway, and unbounded LIKE queries are
# a DoS surface (#10).
_LIMITS = {
    "name": 200, "name_it": 200, "notes": 5000, "step": 2000,
    "ingredient_name": 200, "cuisine": 60, "search": 200,
    "free_text": 500,
}


def _cap(value: str, kind: str) -> str:
    if not isinstance(value, str):
        return value
    return value[:_LIMITS.get(kind, 1000)]


@app.route("/api/recipes", methods=["GET"])
def list_recipes():
    args = request.args
    items = recipes_dao.list_(
        search=_cap(args.get("search", "").strip(), "search"),
        cuisine=_cap(args.get("cuisine", "").strip(), "cuisine"),
        meal_slot=args.get("meal_slot", "").strip()[:20],
        favorites_only=(args.get("favorites") == "1"),
        limit=_coerce_int(args.get("limit"), default=200, min_val=1, max_val=500),
    )
    favs = set(db.get_preferences().get("favorites") or [])
    for it in items:
        it["favorite"] = it["id"] in favs
        it["prepared_portions"] = prepared.available(int(it["id"]))
    return jsonify({"items": items})


def _nutrition_ai_ready(*, allow_hosted: bool) -> bool:
    """Whether the AI nutrition pass could run now (allow_hosted=False: on
    a private provider, as the worker's retries and backlog). From
    configuration only (ai.available: no network). A failure reads as not
    ready and is logged by its type only: a recipe page never fails here."""
    try:
        return ai.available(
            "ingredient_normalize", allow_hosted=allow_hosted
        ).state == "ready"
    except Exception as e:
        log.warning("ai nutrition: availability unknown (%s)", type(e).__name__)
        return False


# Failed AI passes after which the recipe page says the AI pass will be
# tried again instead of "being completed" (4.2.0 plan, Task 3).
_NUTRITION_AI_RETRYING_AFTER = 3
RECALCULATE_UNAVAILABLE = (
    "Nutrition cannot be recalculated right now. Try again in a moment."
)


def _nutrition_ai_retrying(recipe: dict) -> bool:
    """Pending and failed at least _NUTRITION_AI_RETRYING_AFTER times, the
    attempts read as the worker reads them (any stored value, no raise)."""
    return (recipe.get("nutrition_ai_pending_at") is not None
            and nutrition_ai_worker.attempts_of(recipe.get("nutrition_ai_attempts"))
            >= _NUTRITION_AI_RETRYING_AFTER)


def _dataset_names(keys) -> dict:
    """nutrition.db row name per dataset key, read-only; a key with no row,
    or a dataset that cannot be read, has no name (never an error)."""
    names = {}
    for key in keys:
        if key in names:
            continue
        try:
            row = nutrition_resolve.by_key(key)
        except sqlite3.Error as e:
            log.warning("nutrition.db unreadable (%s)", type(e).__name__)
            row = None
        names[key] = row["display_name"] if row else None
    return names


@app.route("/api/recipes/<int:rid>", methods=["GET"])
def get_recipe(rid: int):
    r = recipes_dao.get(rid)
    if not r:
        return jsonify({"error": "not found"}), 404
    r["favorite"] = recipes_dao.is_favorite(rid)
    r["prepared_portions"] = prepared.available(rid)
    r["nutrition_summary"] = _nutrition_summary(r.get("ingredients") or [])
    # 4.2.0: the dataset row an AI-mapped line took its numbers from, and
    # what the page may say about the AI pass (no provider is named).
    lines = r.get("ingredients") or []
    names = _dataset_names([i["nutrition_key"] for i in lines if i.get("nutrition_key")])
    for item in lines:
        item["nutrition_match_name"] = names.get(item.get("nutrition_key"))
    r["nutrition_ai"] = {
        "pending": r.get("nutrition_ai_pending_at") is not None,
        "retrying": _nutrition_ai_retrying(r),
        "completes_in_background": _nutrition_ai_ready(allow_hosted=False),
        "can_recalculate": _nutrition_ai_ready(allow_hosted=True),
    }
    return jsonify(r)


@app.route("/api/recipes/<int:rid>/nutrition/recalculate", methods=["POST"])
@limiter.limit("10 per hour")
def recalculate_recipe_nutrition(rid: int):
    """Recalculate nutrition with AI (4.2.0): the recipe waits for a pass
    that sends every line the AI may fill (force: manual and picked lines
    stay as they are, ai_fill.eligible) and the worker is woken with it
    first (that pass may use a hosted provider). Answers at once, never
    waiting for the AI: 202 {"pending": true, "ai_ready": <any AI could
    run it now>}; with no AI the recipe just stays pending. The marker
    cannot be written (a locked database): 503 RECALCULATE_UNAVAILABLE,
    nothing kicked."""
    if not recipes_dao.get(rid):
        return jsonify({"error": "not found"}), 404
    try:
        nutrition_ai_worker.mark_pending(rid, force=True)
    except sqlite3.Error as e:
        log.warning("ai nutrition: recipe %s not marked for recalculation (%s)",
                    rid, type(e).__name__)
        return jsonify({"error": RECALCULATE_UNAVAILABLE}), 503
    nutrition_ai_worker.kick(rid)
    return jsonify({
        "pending": True,
        "ai_ready": _nutrition_ai_ready(allow_hosted=True),
    }), 202


@app.route("/api/nutrition/ingredients/preview", methods=["POST"])
def preview_ingredient_nutrition():
    """Resolve the review's lines. `recipe_id` (the recipe being edited, an
    integer): the lines the owner did not change show what that recipe
    stores (nutrition.ai_fill.keep_provenance, as its PATCH will keep
    them); 404 when it is missing or archived."""
    body = object_body(request)
    reject_unknown(body, {"ingredients", "recipe_id"})
    ingredients = body.get("ingredients")
    if not isinstance(ingredients, list):
        raise ValidationError("must be a list", field="ingredients")
    if len(ingredients) > 200:
        raise ValidationError(
            "must have at most 200 items", field="ingredients"
        )
    current = None
    recipe_id = body.get("recipe_id")
    if recipe_id is not None:
        if not isinstance(recipe_id, int) or isinstance(recipe_id, bool) \
                or recipe_id < 1:
            raise ValidationError("must be a recipe id", field="recipe_id")
        current = recipes_dao.get(recipe_id)
        if not current:
            return jsonify({"error": "not found"}), 404
    resolved = [_resolve_ingredient_for_save(item) for item in ingredients]
    if current is not None:
        resolved = nutrition_ai_fill.keep_provenance(
            current["ingredients"], ingredients, resolved)
    return jsonify({
        "items": resolved,
        "summary": _nutrition_summary(resolved),
    })


@app.route("/api/nutrition/search", methods=["GET"])
def search_nutrition():
    query = text(
        request.args.get("q"), "q", required=True,
        max_length=_LIMITS["ingredient_name"],
    )
    return jsonify({
        "items": nutrition_resolve.search(query, limit=8),
    })


def _recipe_payload_to_create_args(body: dict) -> dict:
    """Coerce a JSON body from POST /api/recipes (manual create) into the
    keyword args recipes_dao.create expects. Resolves ingredient lines.

    All user-supplied strings are capped per _LIMITS (#10). Lists are bounded
    so a hostile body can't try to write a million-element ingredients list.
    """
    allowed = {
        "name", "name_it", "source", "source_url", "servings",
        "total_time_min", "active_time_min", "difficulty", "cuisine",
        "meal_slot", "equipment", "steps", "notes", "ingredients",
        "accept_incomplete_nutrition",
    }
    reject_unknown(body, allowed)
    ings_raw = body.get("ingredients") or []
    if not isinstance(ings_raw, list):
        raise ValidationError("must be a list", field="ingredients")
    if len(ings_raw) > 200:
        raise ValidationError("must have at most 200 items", field="ingredients")
    ingredients = [_resolve_ingredient_for_save(x) for x in ings_raw]
    accept_incomplete = body.get("accept_incomplete_nutrition", False)
    if not isinstance(accept_incomplete, bool):
        raise ValidationError(
            "must be true or false",
            field="accept_incomplete_nutrition",
        )
    summary = _nutrition_summary(ingredients)
    if not summary["complete"] and not accept_incomplete:
        raise ValidationError(
            (
                "nutrition review required: "
                f"{summary['incomplete']} of {summary['total']} ingredients "
                "are not counted"
                if summary["total"]
                else "nutrition review required: add ingredients or confirm "
                "saving an empty recipe"
            ),
            field="ingredients",
        )
    # Final cap pass on resolved ingredients (the user could type a 10k-char
    # display name into the form; nutrition.resolve doesn't truncate).
    for ing in ingredients:
        ing["display_name"] = _cap(ing.get("display_name") or "", "ingredient_name")
        if ing.get("display_name_it"):
            ing["display_name_it"] = _cap(ing["display_name_it"], "ingredient_name")
    steps = string_list(
        body.get("steps") or [], "steps", max_items=100,
        item_length=_LIMITS["step"],
    )
    equipment = string_list(
        body.get("equipment") or [], "equipment", max_items=30, item_length=100
    )
    name = text(
        body.get("name"), "name", required=True, max_length=_LIMITS["name"]
    )
    source = enum(
        body.get("source") or "manual", "source",
        {"manual", "url", "ocr", "llm"}, required=True,
    )
    source_url = None
    if body.get("source_url"):
        source_url = http_url(body["source_url"], "source_url")
    return dict(
        name=name,
        name_it=text(
            body.get("name_it"), "name_it", max_length=_LIMITS["name_it"]
        ) or None,
        source=source,
        source_url=source_url,
        servings=integer(
            body.get("servings", 1), "servings",
            required=True, minimum=1, maximum=99,
        ),
        total_time_min=integer(
            body.get("total_time_min"), "total_time_min", minimum=0, maximum=999
        ),
        active_time_min=integer(
            body.get("active_time_min"), "active_time_min", minimum=0, maximum=999
        ),
        difficulty=integer(
            body.get("difficulty"), "difficulty", minimum=1, maximum=5
        ),
        cuisine=text(
            body.get("cuisine"), "cuisine", max_length=_LIMITS["cuisine"]
        ) or None,
        meal_slot=enum(
            body.get("meal_slot"), "meal_slot", meal_service.SLOTS
        ),
        equipment=equipment,
        steps=steps,
        notes=text(body.get("notes"), "notes", max_length=_LIMITS["notes"]) or None,
        ingredients=ingredients,
    )


@app.route("/api/recipes", methods=["POST"])
def create_recipe():
    body = object_body(request)
    args = _recipe_payload_to_create_args(body)
    rid = recipes_dao.create(**args)
    _translate_recipe_in_background(rid)
    _nutrition_ai_after_save(rid)
    return jsonify({"ok": True, "id": rid}), 201


@app.route("/api/recipes/<int:rid>", methods=["PATCH"])
def update_recipe(rid: int):
    body = object_body(request)
    current = recipes_dao.get(rid)
    if not current:
        return jsonify({"error": "not found"}), 404
    allowed = {
        "name", "name_it", "servings", "total_time_min", "active_time_min",
        "difficulty", "cuisine", "meal_slot", "notes", "source_url",
        "equipment", "steps", "ingredients",
        "accept_incomplete_nutrition",
    }
    reject_unknown(body, allowed)
    fields = {}
    text_fields = {
        "name": ("name", True),
        "name_it": ("name_it", False),
        "cuisine": ("cuisine", False),
        "notes": ("notes", False),
    }
    for key, (kind, required) in text_fields.items():
        if key in body:
            fields[key] = text(
                body[key], key, required=required, max_length=_LIMITS[kind]
            ) or None
    for key, minimum, maximum in (
        ("servings", 1, 99),
        ("total_time_min", 0, 999),
        ("active_time_min", 0, 999),
        ("difficulty", 1, 5),
    ):
        if key in body:
            fields[key] = integer(
                body[key], key, minimum=minimum, maximum=maximum
            )
    if "meal_slot" in body:
        fields["meal_slot"] = enum(
            body["meal_slot"], "meal_slot", meal_service.SLOTS
        )
    if "source_url" in body:
        fields["source_url"] = (
            http_url(body["source_url"], "source_url")
            if body["source_url"] else None
        )
    if "equipment" in body:
        fields["equipment"] = string_list(
            body["equipment"], "equipment", max_items=30, item_length=100
        )
    if "steps" in body:
        fields["steps"] = string_list(
            body["steps"], "steps", max_items=100, item_length=_LIMITS["step"]
        )
    ingredients = None
    if "ingredients" in body:
        if not isinstance(body["ingredients"], list) or len(body["ingredients"]) > 200:
            raise ValidationError(
                "must be a list with at most 200 items", field="ingredients"
            )
        ingredients = [_resolve_ingredient_for_save(x) for x in body["ingredients"]]
        # A line the owner did not change keeps its AI or picked provenance
        # (4.2.0); before the summary, so a kept AI value counts.
        ingredients = nutrition_ai_fill.keep_provenance(
            current["ingredients"], body["ingredients"], ingredients)
        accept_incomplete = body.get("accept_incomplete_nutrition", False)
        if not isinstance(accept_incomplete, bool):
            raise ValidationError(
                "must be true or false",
                field="accept_incomplete_nutrition",
            )
        summary = _nutrition_summary(ingredients)
        if not summary["complete"] and not accept_incomplete:
            raise ValidationError(
                (
                    "nutrition review required: "
                    f"{summary['incomplete']} of {summary['total']} "
                    "ingredients are not counted"
                    if summary["total"]
                    else "nutrition review required: add ingredients or "
                    "confirm saving an empty recipe"
                ),
                field="ingredients",
            )
    recipes_dao.update(rid, fields=fields, ingredients=ingredients)
    if ingredients is not None:
        _translate_recipe_in_background(rid)
        _nutrition_ai_after_save(rid)
    return jsonify({"ok": True, "recipe": recipes_dao.get(rid)})


@app.route("/api/recipes/<int:rid>", methods=["DELETE"])
def delete_recipe(rid: int):
    ok = recipes_dao.delete(rid)
    if not ok:
        return jsonify({"error": "not found"}), 404
    # Clean up favorites referencing the deleted recipe
    favs = db.get_preferences().get("favorites") or []
    if rid in favs:
        db.update_preferences(favorites=[x for x in favs if x != rid])
    return jsonify({"ok": True})


@app.route("/api/recipes/<int:rid>/favorite", methods=["POST"])
def favorite_recipe(rid: int):
    if not recipes_dao.get(rid):
        return jsonify({"error": "not found"}), 404
    new_state = recipes_dao.toggle_favorite(rid)
    return jsonify({"ok": True, "favorite": new_state})


@app.route("/api/recipes/<int:rid>/feedback", methods=["PATCH"])
def update_recipe_feedback(rid: int):
    body = object_body(request)
    reject_unknown(body, {"rating", "preference"})
    if not body:
        raise ValidationError("no feedback fields")
    if not recipes_dao.get(rid):
        return jsonify({"error": "not found"}), 404
    current = recipes_dao.get_feedback(rid)
    rating = current["rating"]
    preference = current["preference"]
    if "rating" in body:
        rating = integer(
            body["rating"],
            "rating",
            minimum=1,
            maximum=5,
        )
    if "preference" in body:
        preference = enum(
            body["preference"],
            "preference",
            recipes_dao.FEEDBACK_PREFERENCES,
            required=True,
        )
    try:
        feedback = recipes_dao.set_feedback(
            rid,
            rating=rating,
            preference=preference,
        )
    except KeyError:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True, "feedback": feedback})


# A page too long for every AI provider that could read it (reason
# too_long, 422): the generic sentence asks for a shorter text, which a URL
# import cannot give; the way round is pasting the recipe part.
URL_IMPORT_TOO_LONG = (
    "This page is too long for the AI that is set up. Copy the recipe from "
    "the page and use Paste raw text instead, or add a provider with a "
    "larger context in Settings → AI providers.")


@app.route("/api/recipes/from-url", methods=["POST"])
@limiter.limit("30 per hour")
def import_recipe_from_url():
    """Try recipe-scrapers, fall back to the AI task recipe_import_page.
    Returns a *proposed* recipe (the caller's UI lets the user review + edit
    before POSTing to /api/recipes to actually save). No DB write happens
    here."""
    body = object_body(request)
    reject_unknown(body, {"url"})
    url = http_url(body.get("url"), "url", required=True)

    proposal = recipes_scrape.scrape(url)
    used_llm = False
    if not proposal:
        try:
            proposal = recipes_ai_import.parse_url(url)
        except ai.AIUnavailable as e:  # busy, cap_reached, too_long: say so
            if e.reason == "too_long":  # a page, not a typed text (R2.6)
                return jsonify({"error": URL_IMPORT_TOO_LONG}), AI_REASON_STATUS["too_long"]
            return _ai_unavailable(e)
        used_llm = bool(proposal)
    if not proposal:
        return jsonify({"error": "could not parse this URL", "tried": ["recipe-scrapers", "ai"]}), 422

    # Resolve each ingredient so the form can prefill macros + IT translations.
    resolved = [_resolve_ingredient_for_save(line) for line in (proposal.get("ingredients") or [])]
    return jsonify({
        "ok": True,
        "used_llm": used_llm,
        "proposal": {
            "name": proposal.get("name"),
            "source_url": url,
            "servings": proposal.get("servings", 1),
            "total_time_min": proposal.get("total_time_min"),
            "active_time_min": proposal.get("active_time_min"),
            "cuisine": proposal.get("cuisine"),
            "notes": proposal.get("notes"),
            "ingredients": resolved,
            "steps": proposal.get("steps") or [],
        },
    })


@app.route("/api/recipes/from-text", methods=["POST"])
def import_recipe_from_text():
    body = object_body(request)
    reject_unknown(body, {"text"})
    raw = text(body.get("text"), "text", required=True, max_length=30_000)
    try:
        proposal = recipes_text_import.parse(raw)
    except ValueError as exc:
        raise ValidationError(str(exc), field="text") from exc
    proposal["ingredients"] = [
        _resolve_ingredient_for_save(line)
        for line in proposal.get("ingredients") or []
    ]
    return jsonify({"ok": True, "proposal": proposal})


# --- API: pantry -----------------------------------------------------------

@app.route("/api/pantry", methods=["GET"])
def list_pantry():
    """Returns items grouped into expiry buckets."""
    from datetime import date
    today = clock.today()
    items = pantry_dao.list_active()
    buckets = {"urgent": [], "this_week": [], "stocked": [], "frozen_dry": []}
    for it in items:
        cat = pantry_dao.categorize(it["display_name"])
        it["category"] = cat
        exp = it.get("expires_on")
        if cat in ("frozen", "dry"):
            buckets["frozen_dry"].append(it)
            continue
        if exp:
            try:
                d = date.fromisoformat(exp)
                days = (d - today).days
                if days <= 1:
                    buckets["urgent"].append(it)
                elif days <= 7:
                    buckets["this_week"].append(it)
                else:
                    buckets["stocked"].append(it)
                continue
            except ValueError:
                pass
        buckets["stocked"].append(it)
    return jsonify({"buckets": buckets, "total": len(items)})


@app.route("/api/pantry", methods=["POST"])
def add_pantry():
    body = object_body(request)
    reject_unknown(body, {
        "raw", "ingredient_key", "display_name", "quantity", "unit",
        "expires_on", "source", "ean", "portions",
    })
    raw = text(body.get("raw"), "raw", max_length=500) or ""
    proposed_key = text(
        body.get("ingredient_key"),
        "ingredient_key",
        max_length=160,
    )
    if raw and not body.get("display_name"):
        # Parse "400 g chicken thigh" so the user can type free-form
        r = nutrition_resolve.resolve(raw)
        body["ingredient_key"] = r["ingredient_key"]
        body["display_name"]   = r["display_name"]
        body["quantity"]       = r["quantity"]
        body["unit"]           = r["unit"]
    name = text(
        body.get("display_name"), "display_name", required=True,
        max_length=_LIMITS["ingredient_name"],
    )
    qty = finite_number(
        body.get("quantity"), "quantity", required=True,
        minimum=0.000001, maximum=1_000_000,
    )
    portions = finite_number(
        body.get("portions"), "portions",
        minimum=0.01, maximum=1_000,
    )
    unit = normalize_unit(text(body.get("unit") or "g", "unit", max_length=30))
    expires_on = iso_date(body.get("expires_on"), "expires_on")
    source = enum(
        body.get("source") or "manual", "source",
        {"manual", "receipt_ocr", "barcode"}, required=True,
    )
    resolved = nutrition_resolve.resolve(name)
    ingredient_key = canonical_key(
        name,
        proposed_key or resolved.get("ingredient_key"),
    )
    ean = text(body.get("ean"), "ean", max_length=48) or ""
    barcode = None
    barcode_profile = None
    if ean:
        try:
            barcode = parse_barcode(ean)
        except BarcodeError as exc:
            raise ValidationError(str(exc), field="ean") from exc
        barcode_profile = barcode_service.local_nutrition_profile(barcode)
        if barcode_profile and not proposed_key:
            ingredient_key = canonical_key(
                name,
                barcode_profile.get("ingredient_key"),
            )
    with db.tx() as c:
        pid = pantry_dao.add(
            ingredient_key=ingredient_key,
            display_name=name,
            quantity=qty,
            unit=unit,
            expires_on=expires_on,
            source=source,
            portions=portions,
            ean=barcode.canonical if barcode else None,
            nutrition_profile=barcode_profile,
        )
        # Remember a locally named barcode in the same transaction.
        if barcode:
            barcode_service.remember_user_barcode(
                c,
                barcode,
                display_name=name,
                quantity=qty,
                unit=unit,
            )
            recognition.resolve_barcode_queue(
                c,
                barcode,
                display_name=name,
                ingredient_key=ingredient_key,
                quantity=qty,
                unit=unit,
            )
    return jsonify({"ok": True, "id": pid}), 201


@app.route("/api/pantry/<int:pid>", methods=["PATCH"])
def patch_pantry(pid: int):
    body = object_body(request)
    allowed = {"quantity", "unit", "expires_on", "display_name", "portions"}
    reject_unknown(body, allowed)
    if not body:
        raise ValidationError("no fields")
    kwargs = {}
    if "quantity" in body:
        kwargs["quantity"] = finite_number(
            body["quantity"], "quantity", required=True,
            minimum=0.000001, maximum=1_000_000,
        )
    if "unit" in body:
        kwargs["unit"] = normalize_unit(
            text(body["unit"], "unit", required=True, max_length=30)
        )
    if "expires_on" in body:
        kwargs["expires_on"] = iso_date(body["expires_on"], "expires_on")
    if "portions" in body:
        kwargs["portions"] = finite_number(
            body["portions"], "portions",
            minimum=0.01, maximum=1_000,
        )
    if "display_name" in body:
        name = text(
            body["display_name"], "display_name", required=True,
            max_length=_LIMITS["ingredient_name"],
        )
        kwargs["display_name"] = name
        kwargs["ingredient_key"] = nutrition_resolve.resolve(name).get(
            "ingredient_key"
        )
    if not pantry_dao.update(pid, **kwargs):
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


@app.route("/api/pantry/<int:pid>/consume-portion", methods=["POST"])
def consume_pantry_portion(pid: int):
    try:
        item = pantry_dao.consume_portion(pid)
    except pantry_dao.PortionError as exc:
        return jsonify({"error": exc.message}), 409
    if item is None:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True, "item": item})


@app.route("/api/pantry/<int:pid>", methods=["DELETE"])
def del_pantry(pid: int):
    if pantry_dao.remove(pid):
        return jsonify({"ok": True})
    return jsonify({"error": "not found"}), 404


@app.route("/api/pantry/from-barcode", methods=["POST"])
@limiter.limit("30 per minute")
def pantry_from_barcode():
    body = object_body(request)
    reject_unknown(body, {"ean"})
    ean = text(body.get("ean"), "ean", required=True, max_length=48)
    online_lookup = bool(
        app_settings.kv_get("barcode_online_lookup")
    )
    try:
        barcode = parse_barcode(ean)
        result = barcode_service.lookup(
            ean,
            online=online_lookup,
        )
    except BarcodeError as exc:
        raise ValidationError(str(exc), field="ean") from exc
    except barcode_service.OnlineLookupError:
        log.warning("Open Food Facts barcode lookup unavailable")
        inbox_item = recognition.record_barcode_miss(
            barcode,
            reason="Open Food Facts lookup unavailable",
        )
        return jsonify({
            "ok": False,
            "error": "Open Food Facts is temporarily unavailable",
            "retryable": True,
            "inbox_item": inbox_item,
        }), 503
    if result:
        return jsonify(result)
    inbox_item = recognition.record_barcode_miss(
        barcode,
        reason=(
            "Not found by Open Food Facts"
            if online_lookup
            else "Not found locally; online lookup disabled"
        ),
    )
    return jsonify({
        "ok": False,
        "error": (
            "barcode not found"
            if online_lookup
            else "barcode not found locally; online lookup is disabled"
        ),
        "online_checked": online_lookup,
        "inbox_item": inbox_item,
    }), 404


# --- API: prepared portions ----------------------------------------------

@app.route("/api/prepared", methods=["GET"])
def list_prepared():
    recipe_id = (
        integer(request.args.get("recipe_id"), "recipe_id", minimum=1)
        if request.args.get("recipe_id")
        else None
    )
    items = prepared.list_active(recipe_id)
    usable = [item for item in items if not item["expired"]]
    expired = [item for item in items if item["expired"]]
    return jsonify({
        "items": items,
        "total_batches": len(items),
        "total_portions": round(
            sum(float(item["portions_remaining"]) for item in usable), 2
        ),
        "expired_batches": len(expired),
        "expired_portions": round(
            sum(float(item["portions_remaining"]) for item in expired), 2
        ),
    })


@app.route("/api/prepared/<int:batch_id>", methods=["PATCH"])
def patch_prepared(batch_id: int):
    body = object_body(request)
    reject_unknown(body, {
        "portions_remaining", "expires_on", "frozen", "discard",
    })
    if not body:
        raise ValidationError("no fields")
    kwargs = {}
    if "portions_remaining" in body:
        kwargs["portions_remaining"] = finite_number(
            body["portions_remaining"],
            "portions_remaining",
            required=True,
            minimum=0,
            maximum=1000,
        )
    if "expires_on" in body:
        kwargs["expires_on"] = iso_date(
            body["expires_on"], "expires_on", required=True
        )
    for key in ("frozen", "discard"):
        if key in body:
            if not isinstance(body[key], bool):
                raise ValidationError("must be true or false", field=key)
            kwargs[key] = body[key]
    try:
        item = prepared.update_batch(batch_id, **kwargs)
    except ValueError as exc:
        raise ValidationError(str(exc), field="portions_remaining") from exc
    if not item:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True, "item": item})


# --- API: planner ---------------------------------------------------------

def _monday_of(d_iso: str) -> str:
    from datetime import date, timedelta
    d = date.fromisoformat(iso_date(d_iso, "start", required=True)) if d_iso else clock.today()
    return (d - timedelta(days=d.weekday())).isoformat()


@app.route("/api/plan/week", methods=["GET"])
def get_plan_week():
    start = _monday_of(request.args.get("start") or "")
    plan = planner_solver.list_week(start)
    return jsonify({
        "start": start,
        "plan": plan,
        "totals": planner_solver.week_totals(start, plan),
        "version": planner_solver.plan_version(start),
    })


@app.route("/api/plan/week/proposal", methods=["POST"])
def propose_plan_week():
    body = object_body(request)
    reject_unknown(body, {"start", "preserve_manual"})
    start = _monday_of(body.get("start") or "")
    preserve_manual = body.get("preserve_manual")
    if preserve_manual is not None and not isinstance(preserve_manual, bool):
        raise ValidationError("must be true or false", field="preserve_manual")
    try:
        proposal = planner_solver.create_proposal(
            start, preserve_manual=preserve_manual
        )
    except planner_solver.PlanConflictError as exc:
        return jsonify({"error": exc.message, "conflict": True}), 409
    return jsonify(proposal)


@app.route("/api/plan/week/commit", methods=["POST"])
def commit_plan_week():
    body = object_body(request)
    reject_unknown(body, {"proposal_id", "expected_version"})
    proposal_id = text(
        body.get("proposal_id"), "proposal_id", required=True, max_length=100
    )
    expected_version = integer(
        body.get("expected_version"), "expected_version",
        required=True, minimum=0,
    )
    try:
        result = planner_solver.commit_proposal(
            proposal_id, expected_version
        )
    except planner_solver.PlanConflictError as exc:
        return jsonify({"error": exc.message, "conflict": True}), 409
    except planner_solver.ProposalError as exc:
        return jsonify({"error": exc.message}), 422
    plan = planner_solver.list_week(result["start"])
    return jsonify({
        "ok": True,
        **result,
        "plan": plan,
        "totals": planner_solver.week_totals(result["start"], plan),
    })


@app.route("/api/plan/<date_str>/<slot>", methods=["PATCH"])
def patch_plan_cell(date_str: str, slot: str):
    date_str = iso_date(date_str, "date", required=True)
    if slot not in meal_service.SLOTS:
        raise ValidationError("invalid slot", field="slot")
    body = object_body(request)
    allowed = {
        "recipe_id", "status", "is_training_day", "servings", "locked",
        "expected_version", "idempotency_key", "cook_mode",
        "prepared_servings", "expires_on", "frozen",
    }
    reject_unknown(body, allowed)
    mutable_fields = {
        "recipe_id", "status", "is_training_day", "servings", "locked",
    }
    if not (set(body) & mutable_fields):
        raise ValidationError("no mutable fields")
    if body.get("status") == "cooked" and not body.get("idempotency_key"):
        raise ValidationError(
            "field is required when status is cooked",
            field="idempotency_key",
        )
    if "idempotency_key" in body and body.get("status") != "cooked":
        raise ValidationError(
            "is only valid when status is cooked",
            field="idempotency_key",
        )
    cooking_fields = {"cook_mode", "prepared_servings", "expires_on", "frozen"}
    if set(body) & cooking_fields and body.get("status") != "cooked":
        raise ValidationError(
            "cooking options require status=cooked", field="status"
        )
    kwargs = {}
    if "recipe_id" in body:
        kwargs["recipe_id"] = integer(
            body["recipe_id"], "recipe_id", required=True, minimum=1
        )
    if "status" in body:
        kwargs["status"] = enum(
            body["status"], "status", meal_service.STATUSES, required=True
        )
    if "servings" in body:
        kwargs["servings"] = finite_number(
            body["servings"], "servings", required=True, minimum=0.1, maximum=99
        )
    for key in ("is_training_day", "locked"):
        if key in body:
            if not isinstance(body[key], bool):
                raise ValidationError("must be true or false", field=key)
            kwargs[key] = body[key]
    if "expected_version" in body:
        kwargs["expected_version"] = integer(
            body["expected_version"], "expected_version",
            required=True, minimum=1,
        )
    if "idempotency_key" in body:
        kwargs["event_key"] = text(
            body["idempotency_key"], "idempotency_key",
            required=True, max_length=100,
        )
    if "cook_mode" in body:
        kwargs["cook_mode"] = enum(
            body["cook_mode"],
            "cook_mode",
            {"auto", "fresh", "prepared"},
            required=True,
        )
    if "prepared_servings" in body:
        kwargs["prepared_servings"] = finite_number(
            body["prepared_servings"],
            "prepared_servings",
            required=True,
            minimum=0.1,
            maximum=200,
        )
    if "expires_on" in body:
        kwargs["expires_on"] = (
            iso_date(body["expires_on"], "expires_on", required=True)
            if body["expires_on"]
            else None
        )
    if "frozen" in body:
        if not isinstance(body["frozen"], bool):
            raise ValidationError("must be true or false", field="frozen")
        kwargs["frozen"] = body["frozen"]
    try:
        result = meal_service.patch_slot(date_str, slot, **kwargs)
    except meal_service.NotFoundError as exc:
        return jsonify({"error": exc.message}), 404
    except meal_service.ConflictError as exc:
        return jsonify({"error": exc.message, "conflict": True}), 409
    return jsonify({"ok": True, **result})


@app.route("/api/plan/<date_str>/<slot>/alternatives", methods=["GET"])
def plan_cell_alternatives(date_str: str, slot: str):
    """Swap (B1 step 12): the best eligible recipes for one slot of the
    committed week, through the planner's rank_slot. Read-only; choosing
    one is the PATCH above (origin "manual")."""
    date_str = iso_date(date_str, "date", required=True)
    if slot not in meal_service.SLOTS:
        raise ValidationError("invalid slot", field="slot")
    try:
        result = planner_solver.swap_alternatives(date_str, slot)
    except planner_solver.SwapError as exc:
        raise ValidationError(exc.message, field=exc.field) from exc
    return jsonify(result)


# --- API: log -------------------------------------------------------------

def _pantry_log_nutrition(
    pantry_item_id,
    quantity,
    unit,
) -> tuple[dict, float, str, dict]:
    pid = integer(
        pantry_item_id, "pantry_item_id",
        required=True, minimum=1,
    )
    item = pantry_dao.get(pid)
    if not item:
        raise ValidationError(
            "pantry item not found", field="pantry_item_id"
        )
    amount = finite_number(
        quantity, "quantity", required=True,
        minimum=0.000001, maximum=1_000_000,
    )
    amount_unit = normalize_unit(
        text(unit or item["unit"], "unit", required=True, max_length=30)
    )
    nutrition = pantry_dao.nutrition_for_amount(
        item,
        quantity=amount,
        unit=amount_unit,
    )
    return item, amount, amount_unit, nutrition


@app.route("/api/log/pantry-preview", methods=["POST"])
def preview_pantry_log():
    body = object_body(request)
    reject_unknown(body, {"pantry_item_id", "quantity", "unit"})
    item, amount, amount_unit, nutrition = _pantry_log_nutrition(
        body.get("pantry_item_id"),
        body.get("quantity"),
        body.get("unit"),
    )
    return jsonify({
        "item": {"id": item["id"], "display_name": item["display_name"]},
        "quantity": amount,
        "unit": amount_unit,
        "nutrition": nutrition,
    })


@app.route("/api/log/<date_str>", methods=["GET"])
def get_log(date_str: str):
    """Today's planned + ad-hoc meals + macro totals vs target."""
    date_str = iso_date(date_str, "date", required=True)
    rows = db._conn().execute(
        "SELECT mp.*, r.name AS rname, r.kcal, r.protein_g, r.carbs_g, r.fat_g, "
        "r.servings AS recipe_servings, ce.cook_mode, ce.prepared_servings "
        "FROM meal_plan mp LEFT JOIN recipes r ON r.id = mp.recipe_id "
        "LEFT JOIN cook_events ce ON ce.date = mp.date AND ce.slot = mp.slot "
        "AND ce.undone_at IS NULL "
        "WHERE mp.date = ?",
        (date_str,),
    ).fetchall()
    planned = []
    totals = {"kcal": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0}
    training_today = False
    for r in rows:
        d = dict(r)
        if d["is_training_day"]:
            training_today = True
        planned.append({
            "slot": d["slot"], "recipe_id": d["recipe_id"], "name": d["rname"],
            "kcal": d["kcal"], "protein_g": d["protein_g"],
            "carbs_g": d["carbs_g"], "fat_g": d["fat_g"],
            "status": d["status"], "servings": d["servings"] or 1,
            "version": int(d["version"]),
            "recipe_servings": d["recipe_servings"] or 1,
            "prepared_portions": (
                prepared.available(int(d["recipe_id"]))
                if d["recipe_id"] else 0
            ),
            "cook_mode": d["cook_mode"],
            "prepared_servings": d["prepared_servings"],
        })
        if d["status"] == "cooked":
            mult = float(d["servings"] or 1)
            for k in totals:
                if d[k] is not None:
                    totals[k] += float(d[k]) * mult
    ah = db._conn().execute(
        "SELECT * FROM ad_hoc_meals WHERE date = ? ORDER BY logged_at",
        (date_str,),
    ).fetchall()
    ad_hoc = []
    for r in ah:
        d = dict(r)
        ad_hoc.append(d)
        for k in ("est_kcal", "est_protein_g", "est_carbs_g", "est_fat_g"):
            if d[k]:
                key = k.replace("est_", "")
                totals[key] += float(d[k])
    profile = db.get_user_profile()
    target = {
        "kcal": profile.get("rest_kcal_target") or 0,
        "protein_g": profile.get("rest_protein_g") or 0,
        "carbs_g": profile.get("rest_carbs_g") or 0,
        "fat_g": profile.get("rest_fat_g") or 0,
    }
    if training_today:
        target["kcal"] += int(profile.get("training_kcal_delta") or 0)
        target["protein_g"] += int(profile.get("training_protein_delta") or 0)
    return jsonify({"date": date_str, "planned": planned, "ad_hoc": ad_hoc,
                    "totals": totals, "target": target,
                    "is_training_day": training_today})


@app.route("/api/log/ad-hoc", methods=["POST"])
def add_ad_hoc():
    from datetime import datetime as _dt
    body = object_body(request)
    reject_unknown(body, {
        "recipe_id", "free_text", "servings", "kcal", "protein_g",
        "carbs_g", "fat_g", "date", "slot", "pantry_item_id",
        "quantity", "unit",
    })
    rid = (
        integer(body.get("recipe_id"), "recipe_id", minimum=1)
        if body.get("recipe_id") is not None else None
    )
    free_text = text(
        body.get("free_text"), "free_text", max_length=_LIMITS["free_text"]
    ) or ""
    servings = finite_number(
        body.get("servings", 1), "servings", required=True,
        minimum=0.1, maximum=99,
    )
    macros = {"est_kcal": None, "est_protein_g": None, "est_carbs_g": None, "est_fat_g": None}
    pantry_item_id = None
    food_quantity = None
    food_unit = None
    nutrition_source = "unknown"
    nutrition_confidence = "unknown"
    nutrition_basis = None
    if rid and body.get("pantry_item_id") is not None:
        raise ValidationError(
            "choose either a recipe or a pantry food",
            field="pantry_item_id",
        )
    if rid:
        r = recipes_dao.get(rid)
        if r:
            free_text = free_text or r["name"]
            for k in ("kcal", "protein_g", "carbs_g", "fat_g"):
                v = r.get(k)
                if v is not None:
                    macros[f"est_{k}"] = float(v) * servings
    elif body.get("pantry_item_id") is not None:
        item, food_quantity, food_unit, nutrition = _pantry_log_nutrition(
            body.get("pantry_item_id"),
            body.get("quantity"),
            body.get("unit"),
        )
        if nutrition["nutrition_status"] != "counted":
            raise ValidationError(
                "this pantry food has no usable nutrition for that amount",
                field="pantry_item_id",
            )
        pantry_item_id = int(item["id"])
        free_text = free_text or item["display_name"]
        for key in ("kcal", "protein_g", "carbs_g", "fat_g"):
            macros[f"est_{key}"] = nutrition.get(key)
        nutrition_source = nutrition["nutrition_source"]
        nutrition_confidence = nutrition["nutrition_confidence"]
        nutrition_basis = nutrition["nutrition_basis"]
    elif any(
        body.get(key) is not None
        for key in ("kcal", "protein_g", "carbs_g", "fat_g")
    ):
        for k in ("kcal", "protein_g", "carbs_g", "fat_g"):
            v = body.get(k)
            if v is not None:
                macros[f"est_{k}"] = finite_number(
                    v, k, minimum=0, maximum=1_000_000
                )
        nutrition_source = "user"
        nutrition_confidence = "low"
        nutrition_basis = "user_entered"
    if not free_text and not rid:
        return jsonify({"error": "free_text or recipe_id required"}), 400
    meal_date = iso_date(
        body.get("date") or clock.today_iso(), "date", required=True
    )
    slot = enum(
        body.get("slot") or "snack", "slot", meal_service.SLOTS, required=True
    )
    db._conn().execute(
        "INSERT INTO ad_hoc_meals "
        "(date, slot, recipe_id, free_text, servings, est_kcal, "
        "est_protein_g, est_carbs_g, est_fat_g, pantry_item_id, "
        "food_quantity, food_unit, nutrition_source, nutrition_confidence, "
        "nutrition_basis, logged_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (meal_date, slot, rid, free_text, servings,
         macros["est_kcal"], macros["est_protein_g"],
         macros["est_carbs_g"], macros["est_fat_g"],
         pantry_item_id, food_quantity, food_unit,
         nutrition_source, nutrition_confidence, nutrition_basis,
         _dt.now(timezone.utc).isoformat()),
    )
    return jsonify({"ok": True})


@app.route("/api/log/ad-hoc/<int:aid>", methods=["DELETE"])
def del_ad_hoc(aid: int):
    cur = db._conn().execute("DELETE FROM ad_hoc_meals WHERE id = ?", (aid,))
    if not cur.rowcount:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


# --- API: shopping --------------------------------------------------------

@app.route("/api/shopping", methods=["GET"])
def get_shopping():
    """Diff whole recipe batches against prepared portions and pantry stock."""
    start = _monday_of(request.args.get("start") or "")
    from datetime import date, timedelta
    end = (date.fromisoformat(start) + timedelta(days=7)).isoformat()
    today = clock.today_iso()
    demand_start = max(start, today)
    include_optional = bool(app_settings.kv_get("shopping_include_optional"))
    plan_rows = db._conn().execute(
        "SELECT mp.date, mp.slot, mp.recipe_id, mp.servings, "
        "r.servings AS recipe_yield "
        "FROM meal_plan mp "
        "JOIN recipes r ON r.id = mp.recipe_id "
        "WHERE mp.date >= ? AND mp.date < ? "
        "AND mp.status IN ('planned','substituted')",
        (demand_start, end),
    ).fetchall()
    # Prepared portions are allocated to the planned rows by date (dated
    # lots, earliest expiry first), never subtracted once from the week: a
    # row after its lot expires is cooked fresh and produces demand, and the
    # surplus of a fresh cook only covers rows within its shelf life.
    slot_order = {
        slot: index for index, slot in enumerate(planner_solver.SLOTS)
    }
    rows_by_recipe: dict[int, list] = {}
    for row in sorted(
        plan_rows,
        key=lambda r: (r["date"], slot_order.get(r["slot"], len(slot_order))),
    ):
        rows_by_recipe.setdefault(int(row["recipe_id"]), []).append(row)
    lots_by_recipe = prepared.real_lots()
    shelf_life = prepared.shelf_life_days()
    needs: dict[tuple, dict] = {}
    for recipe_id, rows in sorted(rows_by_recipe.items()):
        batches = prepared.batches_to_cook(
            [
                (date.fromisoformat(row["date"]), float(row["servings"] or 0))
                for row in rows
            ],
            lots_by_recipe.get(recipe_id, prepared.Lots()),
            recipe_yield=float(rows[0]["recipe_yield"] or 1),
            shelf_life=shelf_life,
        )
        if batches <= 0:
            continue
        ingredient_rows = db._conn().execute(
            "SELECT ingredient_key, display_name, quantity, unit, optional "
            "FROM recipe_ingredients WHERE recipe_id = ? "
            "AND (? = 1 OR optional = 0)",
            (recipe_id, 1 if include_optional else 0),
        ).fetchall()
        for row in ingredient_rows:
            ingredient_key = canonical_key(
                row["display_name"], row["ingredient_key"]
            )
            display_unit = normalize_unit(row["unit"])
            canonical_qty, canonical_unit, dimension = to_canonical(
                float(row["quantity"] or 0) * batches,
                display_unit,
            )
            key = (ingredient_key, dimension)
            slot = needs.setdefault(key, {
                "ingredient_key": ingredient_key,
                "display_name": row["display_name"],
                "unit": display_unit,
                "canonical_unit": canonical_unit,
                "canonical_quantity": 0.0,
                "aisle": pantry_dao.categorize(row["display_name"]),
            })
            slot["canonical_quantity"] += canonical_qty
    on_hand: dict[tuple, float] = {}
    for r in pantry_dao.list_active():
        key = (r["ingredient_key"], r["dimension"])
        on_hand[key] = on_hand.get(key, 0) + float(
            r["canonical_quantity"] or 0
        )
    aisle_order = app_settings.kv_get("aisle_order") or [
        "produce", "meat", "fish", "dairy", "dry", "frozen", "other"
    ]
    checks = {
        row["item_key"]: bool(row["checked"])
        for row in db._conn().execute(
            "SELECT item_key, checked FROM shopping_checks WHERE week_start = ?",
            (start,),
        ).fetchall()
    }
    out: dict = {a: [] for a in aisle_order}
    for key, need in needs.items():
        have = on_hand.get(key, 0)
        missing = need.pop("canonical_quantity") - have
        if missing <= 0.000001:
            continue
        item_key = f"{key[0]}|{key[1]}"
        need["item_key"] = item_key
        need["checked"] = checks.get(item_key, False)
        need["quantity"] = round(from_canonical(missing + have, need["unit"]), 2)
        need["have"] = round(from_canonical(have, need["unit"]), 2)
        need["missing"] = round(from_canonical(missing, need["unit"]), 2)
        bucket = need["aisle"] if need["aisle"] in out else "other"
        out.setdefault(bucket, []).append(need)
    for items in out.values():
        items.sort(key=lambda item: item["display_name"].casefold())
    return jsonify({
        "start": start,
        "demand_start": demand_start,
        "aisles": out,
        "aisle_order": aisle_order,
        "supermarkets": db.get_preferences().get("supermarkets") or [],
        "optional_included": include_optional,
    })


@app.route("/api/shopping/check", methods=["PATCH"])
def patch_shopping_check():
    body = object_body(request)
    reject_unknown(body, {"start", "item_key", "checked"})
    start = _monday_of(body.get("start") or "")
    item_key = text(
        body.get("item_key"), "item_key", required=True, max_length=260
    )
    if not isinstance(body.get("checked"), bool):
        raise ValidationError("must be true or false", field="checked")
    from datetime import datetime, timezone
    db._conn().execute(
        "INSERT INTO shopping_checks (week_start, item_key, checked, updated_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(week_start, item_key) DO UPDATE SET "
        "checked = excluded.checked, updated_at = excluded.updated_at",
        (
            start,
            item_key,
            1 if body["checked"] else 0,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return jsonify({"ok": True, "checked": body["checked"]})


@app.route("/api/shopping/done", methods=["POST"])
def shopping_done():
    """Mark items as added to pantry. Body: items: [{display_name, quantity, unit}]."""
    body = object_body(request)
    reject_unknown(body, {"items", "start"})
    start = _monday_of(body.get("start") or "")
    items = body.get("items")
    if not isinstance(items, list) or not items or len(items) > 200:
        raise ValidationError(
            "items must be a non-empty list with at most 200 entries",
            field="items",
        )
    validated = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValidationError("must be an object", field=f"items[{index}]")
        reject_unknown(item, {
            "item_key", "ingredient_key", "display_name", "quantity", "unit",
        })
        name = text(
            item.get("display_name"), f"items[{index}].display_name",
            required=True, max_length=_LIMITS["ingredient_name"],
        )
        quantity = finite_number(
            item.get("quantity"), f"items[{index}].quantity",
            required=True, minimum=0.000001, maximum=1_000_000,
        )
        unit = normalize_unit(text(
            item.get("unit") or "g", f"items[{index}].unit",
            required=True, max_length=30,
        ))
        proposed_key = text(
            item.get("ingredient_key"),
            f"items[{index}].ingredient_key",
            max_length=160,
        )
        item_key = text(
            item.get("item_key"),
            f"items[{index}].item_key",
            max_length=260,
        )
        validated.append((name, quantity, unit, canonical_key(
            name, proposed_key
        ), item_key))
    with db.tx() as c:
        for name, quantity, unit, key, item_key in validated:
            pantry_dao.add(
                ingredient_key=key,
                display_name=name,
                quantity=quantity,
                unit=unit,
                source="manual",
            )
            if item_key:
                c.execute(
                    "DELETE FROM shopping_checks "
                    "WHERE week_start = ? AND item_key = ?",
                    (start, item_key),
                )
    return jsonify({"ok": True, "added": len(validated)})


# --- API: scan / OCR -----------------------------------------------------

@app.route("/api/recipes/generate", methods=["POST"])
@limiter.limit("10 per hour")
def recipe_generate():
    """AI recipe generator: task recipe_generate, or recipe_generate_local
    while the owner's switch keeps typed requests on the local AI (R3.6;
    with no confirmed local AI that answers local_ai_required and nothing is
    sent). At most 5 runs a day for both together (their shared daily_cap).
    Returns a *proposed* recipe holding only the task's declared fields;
    errors are the AI layer's fixed sentences."""
    body = object_body(request)
    reject_unknown(body, {"prompt"})
    prompt_input = text(
        body.get("prompt"), "prompt", required=True, max_length=2000
    )
    try:
        task = _generate_task()
    except sqlite3.Error as exc:  # fail closed: never guess the switch is off
        log.warning("generate: switch unreadable (%s); nothing sent", type(exc).__name__)
        return jsonify({"error": GENERATE_UNAVAILABLE}), 503
    try:
        result = ai.run(task, request=prompt_input)
    except ai.AIUnavailable as e:
        return _ai_unavailable(e)
    return jsonify({"ok": True, "proposal": result.data})


def _uploaded_image(field: str = "file"):
    upload = request.files.get(field)
    if upload is None:
        raise ValidationError("file is required", field=field)
    raw = upload.stream.read(image_processing.MAX_INPUT_BYTES + 1)
    if len(raw) > image_processing.MAX_INPUT_BYTES:
        raise RequestEntityTooLarge()
    try:
        return image_processing.decode(raw)
    except image_processing.ImageValidationError as exc:
        raise ValidationError(str(exc), field=field) from exc


def _review_jpeg(image, field: str = "file") -> tuple[bytes, str]:
    try:
        return image_processing.review_jpeg(image)
    except image_processing.ImageValidationError as exc:
        raise ValidationError(str(exc), field=field) from exc


def _backup_failure(exc):
    """Answer a failed backup request without echoing a filesystem error."""
    if isinstance(exc, data_portability.BackupError):
        return jsonify({"error": exc.message}), 422
    log.error("backup storage failure: %s", exc)
    return jsonify({"error": "backup storage is unavailable"}), 500


def _receipt_ocr(image) -> str:
    """Run tesseract against a decoded image with bounded time and storage."""
    path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".png") as temporary:
            path = temporary.name
            image.save(temporary, format="PNG", optimize=True)
        result = subprocess.run(
            ["tesseract", path, "stdout", "-l", "eng+ita", "--psm", "6"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            log.warning(
                "tesseract failed returncode=%s stderr=%s",
                result.returncode,
                (result.stderr or "")[:300],
            )
            raise RuntimeError("OCR processing failed")
        return (result.stdout or "")[:20_000]
    finally:
        if path:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


# --- API: recognition review ------------------------------------------------

@app.route("/api/recognition-inbox", methods=["GET"])
def recognition_inbox_list():
    status = enum(
        request.args.get("status") or "open",
        "status",
        {"open", "resolved", "dismissed"},
        required=True,
    )
    limit = integer(
        request.args.get("limit") or 100,
        "limit",
        minimum=1,
        maximum=200,
    )
    return jsonify({
        "items": recognition.list_items(status=status, limit=limit),
    })


@app.route("/api/recognition-inbox/photo", methods=["POST"])
@limiter.limit("60 per hour")
def recognition_photo_create():
    image = _uploaded_image()
    try:
        image_jpeg, image_sha256 = _review_jpeg(image)
    finally:
        image.close()
    item = recognition.create_product_photo(
        image_jpeg=image_jpeg,
        image_sha256=image_sha256,
        note=text(request.form.get("note"), "note", max_length=500),
        suggested_name=text(
            request.form.get("suggested_name"),
            "suggested_name",
            max_length=200,
        ),
    )
    return jsonify({"ok": True, "item": item}), 201


@app.route(
    "/api/recognition-inbox/<int:item_id>/photo",
    methods=["POST"],
)
@limiter.limit("60 per hour")
def recognition_photo_attach(item_id: int):
    image = _uploaded_image()
    try:
        image_jpeg, image_sha256 = _review_jpeg(image)
    finally:
        image.close()
    item = recognition.attach_photo(
        item_id,
        image_jpeg=image_jpeg,
        image_sha256=image_sha256,
    )
    if not item:
        return jsonify({"error": "open review item not found"}), 404
    return jsonify({"ok": True, "item": item})


@app.route("/api/recognition-inbox/<int:item_id>/image", methods=["GET"])
def recognition_image(item_id: int):
    value = recognition.image(item_id)
    if value is None:
        return jsonify({"error": "image not found"}), 404
    return send_file(
        BytesIO(value),
        mimetype="image/jpeg",
        download_name=f"recognition-{item_id}.jpg",
        max_age=0,
    )


@app.route(
    "/api/recognition-inbox/<int:item_id>/suggestions",
    methods=["GET"],
)
def recognition_suggestions(item_id: int):
    query = text(
        request.args.get("q"),
        "q",
        required=True,
        max_length=120,
    )
    return jsonify({
        "suggestions": recognition.suggestions(item_id, query),
    })


@app.route(
    "/api/recognition-inbox/<int:item_id>/resolve",
    methods=["POST"],
)
def recognition_resolve(item_id: int):
    current = recognition.get(item_id)
    if not current:
        return jsonify({"error": "not found"}), 404
    if current["status"] != "open":
        return jsonify({"error": "review item is already closed"}), 409
    body = object_body(request)
    reject_unknown(body, {
        "display_name",
        "ingredient_key",
        "quantity",
        "unit",
        "expires_on",
        "add_to_pantry",
    })
    add_to_pantry = body.get(
        "add_to_pantry",
        current["kind"] != "receipt_line",
    )
    if not isinstance(add_to_pantry, bool):
        raise ValidationError(
            "must be true or false",
            field="add_to_pantry",
        )
    result = recognition.resolve_item(
        item_id,
        display_name=text(
            body.get("display_name"),
            "display_name",
            required=True,
            max_length=_LIMITS["ingredient_name"],
        ),
        ingredient_key=text(
            body.get("ingredient_key"),
            "ingredient_key",
            max_length=160,
        ),
        quantity=finite_number(
            body.get("quantity"),
            "quantity",
            required=True,
            minimum=0.000001,
            maximum=1_000_000,
        ),
        unit=normalize_unit(text(
            body.get("unit") or "piece",
            "unit",
            required=True,
            max_length=30,
        )),
        expires_on=iso_date(body.get("expires_on"), "expires_on"),
        add_to_pantry=add_to_pantry,
    )
    if not result:
        return jsonify({"error": "open review item not found"}), 404
    return jsonify({"ok": True, **result})


@app.route(
    "/api/recognition-inbox/<int:item_id>/dismiss",
    methods=["POST"],
)
def recognition_dismiss(item_id: int):
    if not recognition.dismiss(item_id):
        return jsonify({"error": "open review item not found"}), 404
    return jsonify({"ok": True})


# --- API: receipt reconciliation --------------------------------------------

@app.route("/api/scan/receipt", methods=["POST"])
@app.route("/api/receipts", methods=["POST"])
@limiter.limit("30 per hour")
def scan_receipt():
    image = _uploaded_image()
    try:
        image_jpeg, image_sha256 = _review_jpeg(image)
        try:
            raw_text = _receipt_ocr(image)
        except FileNotFoundError:
            return jsonify({"error": "tesseract not installed"}), 500
        except subprocess.TimeoutExpired:
            return jsonify({"error": "OCR timeout"}), 504
        except RuntimeError:
            return jsonify({"error": "OCR processing failed"}), 502
    finally:
        image.close()

    merchant = text(
        request.form.get("merchant"),
        "merchant",
        max_length=200,
    )
    purchased_on = iso_date(
        request.form.get("purchased_on"),
        "purchased_on",
    ) or None
    currency = (
        text(
            request.form.get("currency") or "EUR",
            "currency",
            required=True,
            max_length=3,
        )
        or "EUR"
    ).upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValidationError(
            "must be a three-letter currency code",
            field="currency",
        )
    receipt = receipts.create(
        raw_text=raw_text,
        image_jpeg=image_jpeg,
        image_sha256=image_sha256,
        merchant=merchant,
        purchased_on=purchased_on,
        currency=currency,
    )
    legacy_lines = [
        {
            "quantity": item["quantity"],
            "name": item["display_name"],
        }
        for item in receipt["items"]
    ]
    return jsonify({
        "ok": True,
        "receipt": receipt,
        "raw_text": raw_text[:5000],
        "lines": legacy_lines,
    }), 201


@app.route("/api/receipts", methods=["GET"])
def receipt_list():
    limit = integer(
        request.args.get("limit") or 20,
        "limit",
        minimum=1,
        maximum=100,
    )
    return jsonify({"receipts": receipts.list_receipts(limit=limit)})


@app.route("/api/receipts/<int:receipt_id>", methods=["GET"])
def receipt_get(receipt_id: int):
    receipt = receipts.get(receipt_id)
    if not receipt:
        return jsonify({"error": "not found"}), 404
    return jsonify(receipt)


@app.route("/api/receipts/<int:receipt_id>/image", methods=["GET"])
def receipt_image(receipt_id: int):
    value = receipts.image(receipt_id)
    if value is None:
        return jsonify({"error": "image not found"}), 404
    return send_file(
        BytesIO(value),
        mimetype="image/jpeg",
        download_name=f"receipt-{receipt_id}.jpg",
        max_age=0,
    )


@app.route("/api/receipts/<int:receipt_id>/commit", methods=["POST"])
def receipt_commit(receipt_id: int):
    body = object_body(request)
    reject_unknown(body, {"items"})
    values = body.get("items")
    if not isinstance(values, list):
        raise ValidationError("must be a list", field="items")
    if len(values) > 60:
        raise ValidationError("must have at most 60 items", field="items")
    items = []
    for index, value in enumerate(values):
        field = f"items[{index}]"
        if not isinstance(value, dict):
            raise ValidationError("must be an object", field=field)
        reject_unknown(value, {
            "id",
            "action",
            "display_name",
            "quantity",
            "unit",
            "line_total",
            "ingredient_key",
        })
        item = {
            "id": integer(
                value.get("id"),
                f"{field}.id",
                required=True,
                minimum=1,
            ),
            "action": enum(
                value.get("action"),
                f"{field}.action",
                {"add", "merge", "skip"},
                required=True,
            ),
        }
        if item["action"] != "skip":
            item.update({
                "display_name": text(
                    value.get("display_name"),
                    f"{field}.display_name",
                    required=True,
                    max_length=_LIMITS["ingredient_name"],
                ),
                "quantity": finite_number(
                    value.get("quantity"),
                    f"{field}.quantity",
                    required=True,
                    minimum=0.000001,
                    maximum=1_000_000,
                ),
                "unit": normalize_unit(text(
                    value.get("unit") or "piece",
                    f"{field}.unit",
                    required=True,
                    max_length=30,
                )),
                "line_total": finite_number(
                    value.get("line_total"),
                    f"{field}.line_total",
                    minimum=0,
                    maximum=1_000_000,
                ),
                "ingredient_key": text(
                    value.get("ingredient_key"),
                    f"{field}.ingredient_key",
                    max_length=160,
                ),
            })
        items.append(item)
    try:
        result = receipts.commit(receipt_id, items=items)
    except receipts.ReceiptConflictError as exc:
        return jsonify({"error": exc.message}), 409
    if result.get("not_found"):
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True, **result})


@app.route("/api/receipts/<int:receipt_id>/discard", methods=["POST"])
def receipt_discard(receipt_id: int):
    current = receipts.get(receipt_id)
    if not current:
        return jsonify({"error": "not found"}), 404
    if not receipts.discard(receipt_id):
        return jsonify({"error": "receipt is no longer editable"}), 409
    return jsonify({"ok": True})


# --- API: exports and encrypted backups -------------------------------------

def _download_name(label: str, extension: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"king-of-meal-prep-{label}-{stamp}.{extension}"


@app.route("/api/data/export.json", methods=["GET"])
@limiter.limit("30 per hour")
def data_export_json():
    return send_file(
        BytesIO(data_portability.portable_json_bytes()),
        mimetype="application/json",
        as_attachment=True,
        download_name=_download_name("export", "json"),
        max_age=0,
    )


@app.route("/api/data/export.csv.zip", methods=["GET"])
@limiter.limit("30 per hour")
def data_export_csv():
    return send_file(
        BytesIO(data_portability.portable_csv_zip_bytes()),
        mimetype="application/zip",
        as_attachment=True,
        download_name=_download_name("export-csv", "zip"),
        max_age=0,
    )


def _backup_temp_dir() -> Path:
    value = os.environ.get(
        "DB_BACKUP_DIR",
        str(Path(config.DB_PATH).parent / "backups"),
    )
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


@app.route("/api/data/backup", methods=["POST"])
@limiter.limit("5 per hour")
def data_backup():
    body = object_body(request)
    reject_unknown(body, {"passphrase"})
    passphrase = text(
        body.get("passphrase"),
        "passphrase",
        required=True,
        max_length=256,
        strip=False,
    )
    if len(passphrase) < 12:
        raise ValidationError(
            "must be at least 12 characters",
            field="passphrase",
        )
    with tempfile.NamedTemporaryFile(
        prefix=".king-download-",
        suffix=".kingbackup",
        dir=_backup_temp_dir(),
        delete=False,
    ) as temporary:
        path = Path(temporary.name)
    handle = None
    try:
        data_portability.create_encrypted_backup(path, passphrase)
        handle = open(path, "rb")
        response = send_file(
            handle,
            mimetype="application/octet-stream",
            as_attachment=True,
            download_name=_download_name("full-backup", "kingbackup"),
            max_age=0,
        )

        def cleanup() -> None:
            handle.close()
            try:
                path.unlink()
            except FileNotFoundError:
                pass

        response.call_on_close(cleanup)
        return response
    except (data_portability.BackupError, OSError) as exc:
        if handle is not None:
            handle.close()
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return _backup_failure(exc)


@app.route("/api/data/backup/validate", methods=["POST"])
@limiter.limit("10 per hour")
def data_backup_validate():
    upload = request.files.get("file")
    if upload is None:
        raise ValidationError("file is required", field="file")
    passphrase = text(
        request.form.get("passphrase"),
        "passphrase",
        required=True,
        max_length=256,
        strip=False,
    )
    path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".king-validate-",
            suffix=".kingbackup",
            dir=_backup_temp_dir(),
            delete=False,
        ) as temporary:
            path = Path(temporary.name)
            total = 0
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > BACKUP_UPLOAD_MAX_BYTES:
                    raise RequestEntityTooLarge()
                temporary.write(chunk)
        report = data_portability.validate_encrypted_backup(path, passphrase)
    except (data_portability.BackupError, OSError) as exc:
        return _backup_failure(exc)
    finally:
        if path is not None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
    return jsonify({
        "ok": True,
        "schema_version": report["schema_version"],
        "quick_check": report["quick_check"],
        "foreign_key_errors": report["foreign_key_errors"],
        "contains_app_env": report["contains_app_env"],
        "database_bytes": report["database_bytes"],
        "manifest": report["manifest"],
    })


@app.route("/api/setup/finish", methods=["POST"])
def finish_setup():
    """Validates required fields then marks setup complete."""
    profile = db.get_user_profile()
    required = ("weight_kg", "height_cm", "age_years", "sex",
                "activity_level", "goal")
    missing = [k for k in required if profile.get(k) is None]
    if missing:
        return jsonify({"error": "incomplete", "missing": missing}), 400
    prefs = db.get_preferences()
    if not prefs.get("equipment"):
        return jsonify({"error": "incomplete", "missing": ["equipment"]}), 400
    db.mark_setup_completed()
    return jsonify({"ok": True})
