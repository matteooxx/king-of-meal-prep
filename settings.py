"""In-process settings overlay over BOTH app.env (secrets) AND settings_kv (knobs).

Two different storage layers because they have different lifecycles:

  * app.env — provider secrets. Written via persist_env() with
    fcntl, mode 0600, and a marker file. Compose reads it directly on start;
    cron validates its permissions and clears the marker.

  * settings_kv (SQLite table) — long-tail editable knobs from the design
    doc. No file lock needed because SQLite handles concurrency. No marker
    file needed because the values are read from the DB on every request.

Public surface:
    get(key) -> any            — reads overlay → app.env → kv → ""
    set_env(values: dict)      — in-process only, app.env-shaped keys
    persist_env(values: dict)  — writes app.env + marker (returns bool)
    provider_key_name(kind, id) / is_provider_key_name(name) / valid_key(v)
    set_provider_key(name, value|None) — an AI provider key (or its removal)
                                 through persist_env, then set_env
    kv_get(key)                — direct DB read (no overlay)
    kv_set(key, value)         — DB write, is_default=False
    kv_reset(key)              — DB write back to KV_DEFAULTS, is_default=True
"""
from __future__ import annotations

import fcntl
import logging
import os
import re
import threading
from datetime import datetime

import config
import db

log = logging.getLogger("king-of-meal-prep.settings")

ENV_PATH = config.APP_ENV_PATH
MARKER_PATH = config.ENV_MARKER_PATH
_LOCK_PATH = ENV_PATH + ".lock"

# AI provider keys (plan §3.2, C2): the Gemini provider's key is
# GEMINI_API_KEY; every other provider's is AI_PROVIDER_<n>_API_KEY, where
# <id> is its ai_providers id (AUTOINCREMENT: never reused, Decision 8).
GEMINI_KEY_NAME = "GEMINI_API_KEY"
_PROVIDER_KEY_NAME_RE = re.compile(r"AI_PROVIDER_[1-9][0-9]{0,18}_API_KEY\Z")
# A key as written to app.env: printable ASCII without whitespace, quotes
# (' " `), '#', '$' or a backslash, which Compose's env_file parsing could
# read differently (comments, interpolation, escapes; plan §5).
MAX_KEY_LENGTH = 4096
_KEY_FORBIDDEN = frozenset("'\"`#$\\")
KEY_INVALID = ("The key may contain only printable characters without spaces, "
               "quotes, #, $ or backslashes.")

_overlay: dict[str, str] = {}
_lock = threading.Lock()


def provider_key_name(kind: str, provider_id: int) -> str:
    """The app.env name of an AI provider's key: GEMINI_API_KEY for the
    Gemini provider, AI_PROVIDER_<n>_API_KEY for any other."""
    if kind == "gemini":
        return GEMINI_KEY_NAME
    if type(provider_id) is not int or provider_id < 1:
        raise ValueError("provider_id must be a positive int")
    return f"AI_PROVIDER_{provider_id}_API_KEY"


def is_provider_key_name(name: object) -> bool:
    """True for GEMINI_API_KEY and AI_PROVIDER_<n>_API_KEY."""
    return isinstance(name, str) and (
        name == GEMINI_KEY_NAME or bool(_PROVIDER_KEY_NAME_RE.match(name)))


def valid_key(value: object) -> bool:
    """A key that may be written to app.env: 1..MAX_KEY_LENGTH printable
    ASCII characters (0x21-0x7E) other than quotes, '#', '$' and '\\'.
    Callers strip surrounding whitespace first."""
    return (isinstance(value, str) and 1 <= len(value) <= MAX_KEY_LENGTH
            and all("!" <= ch <= "~" and ch not in _KEY_FORBIDDEN for ch in value))


def set_provider_key(name: str, value: str | None) -> bool:
    """Write an AI provider key to app.env (persist_env: flock, mode 0600,
    every other line kept) and, once written, to the in-process overlay
    (set_env). `value` None or "" writes the empty line `NAME=`: the key is
    removed (Decision 8: a deleted provider's line stays, empty). Raises
    ValueError(KEY_INVALID) for a value valid_key refuses, ValueError for a
    name that is not a provider key name; nothing is written then. Returns
    False, and changes nothing in memory, when the file write failed."""
    if not is_provider_key_name(name):
        raise ValueError("not an AI provider key name")
    value = value or ""
    if value and not valid_key(value):
        raise ValueError(KEY_INVALID)
    if not persist_env({name: value}):
        return False
    set_env({name: value})
    return True


def get(key: str) -> str:
    """Read order: in-process overlay → config attr (which read os.environ
    at startup) → empty string. KV knobs go through kv_get() instead."""
    with _lock:
        if key in _overlay:
            return _overlay[key]
    val = getattr(config, key, "") or os.environ.get(key, "")
    return val or ""


def set_env(values: dict[str, str]) -> None:
    with _lock:
        for k, v in values.items():
            _overlay[k] = v or ""


def persist_env(values: dict[str, str]) -> bool:
    """Write keys into app.env on disk + touch the marker.

    flock-protected; mode 0600. Cron 6 (sync-king-env.sh) picks up the
    marker file. Compose reads this file directly on the next container start;
    values are also applied to the running process through the overlay.
    """
    try:
        if any(
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key)
            or not isinstance(value, str)
            or any(char in value for char in ("\n", "\r", "\0"))
            for key, value in values.items()
        ):
            raise ValueError("invalid environment key or multiline value")
        with open(_LOCK_PATH, "w") as lock:
            os.chmod(_LOCK_PATH, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    with open(ENV_PATH) as f:
                        lines = f.readlines()
                except FileNotFoundError:
                    lines = []
                seen: set[str] = set()
                for i, line in enumerate(lines):
                    m = re.match(r"\s*([A-Z_][A-Z0-9_]*)\s*=", line)
                    if not m:
                        continue
                    key = m.group(1)
                    if key in values:
                        lines[i] = f"{key}={values[key]}\n"
                        seen.add(key)
                for k, v in values.items():
                    if k not in seen:
                        lines.append(f"{k}={v}\n")
                tmp = ENV_PATH + ".tmp"
                with open(tmp, "w") as f:
                    f.writelines(lines)
                os.chmod(tmp, 0o600)
                os.replace(tmp, ENV_PATH)
                try:
                    with open(MARKER_PATH, "w") as f:
                        f.write(datetime.utcnow().isoformat())
                    os.chmod(MARKER_PATH, 0o644)
                except Exception as e:
                    log.warning("env-changed marker write failed: %s", e)
                return True
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    except Exception as e:
        log.error("persist_env to %s failed: %s", ENV_PATH, e)
        return False


# Re-export the kv helpers from db so callers have one settings module to import
kv_get = db.kv_get
kv_set = db.kv_set
kv_reset = db.kv_reset
kv_all = db.kv_all
