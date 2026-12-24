"""AI providers and the per-attempt AI log (final plan §3.6, §3.7).

The one module of `ai/` besides `ai/personal.py` that imports `db`
(§3.3 import fence). It reads `ai_providers` for the router and keeps
`ai_calls`, where each attempt's row is written *before* the request is
sent and is the reservation against the daily caps.

    providers(enabled_only=True) -> list[Provider]   priority order
    provider(provider_id) -> Provider | None
    reserve(...) -> int          write-ahead `started` row, or CapReached /
                                 ProviderMismatch; may settle the run's
                                 previous attempt in the same transaction
    finish(call_id, status, ...) -> bool
    record_refusal(...) -> int   a final `refused` row (locality 'none'),
                                 never counted
    record_skip(...) -> int      a `refused` row of one provider skipped
                                 before anything was sent (the router's
                                 size check), never counted
    in_transaction() -> bool     the calling thread is inside a db transaction
    close_stale(now=None) -> int  open rows older than STALE_AFTER_S -> error
    prune(now=None) -> int        rows older than RETENTION_DAYS deleted
    housekeeping(now=None)        close_stale, then prune (at start-up)
    update_provider(id, changes, resolver=None, now=None) -> Provider | None
                                 the Settings edit (label, base URL,
                                 enabled, priority, models, caps, context
                                 figure, nutrition model); bumps updated_at
    create_provider(spec, resolver=None, now=None, before_commit=None)
                                 -> Provider   a new gemini /
                                 openai_compat provider; `before_commit`
                                 writes its key line inside the
                                 transaction
    delete_provider(id) -> Provider | None   the row, its context figure and
                                 its nutrition model
    reorder_providers(ids, now=None) -> list[Provider]   priorities 1..n
    classify_base_url(url, resolver=None) -> boundary.Classification
                                 the save-time verdict on a base URL, or
                                 InvalidChange('base_url', fixed sentence)
    set_base_url(id, url, resolver=None, now=None) -> Provider | None
                                 an edit of the base URL: re-classified,
                                 confirmation and boundary violation cleared
    confirm_local(id, resolver=None, now=None) -> Provider | None
                                 the owner's confirmation that a private
                                 provider runs on their own machines (R3.1),
                                 stored with the URL it was given for
    revoke_local(id, now=None) -> Provider | None   that confirmation cleared
    context_kv_key(id) -> str    where a provider's context figure is kept
    nutrition_model_kv_key(id) -> str   where a provider's nutrition model
                                 is kept

Provider writes (R2.4). Every write checks the row as it would be stored
against the hosted-caps rule (§3.4: an enabled hosted provider other than
Gemini needs a daily cap for every role it has a model for;
HOSTED_NEEDS_CAPS suggests SUGGESTED_DAILY_CAP). A base URL is classified
before the transaction (a lookup may wait up to boundary.LOOKUP_TIMEOUT_S)
and nothing is written when it is refused or does not resolve. Keys are
never here: they stay in app.env and the caller writes them.

Context figure (R2.4, for R2.5's pre-send size check): schema 9 has no
column for it, so it is a settings_kv row per provider
(context_kv_key(id)), written and deleted with the provider in one
transaction and left out of the portable export. Provider.context_tokens
is the owner's figure, else DEFAULT_PRIVATE_CONTEXT_TOKENS (4096) for a
private provider and None (no check) for a hosted one.

Nutrition model (4.3.0): likewise a settings_kv row per provider
(nutrition_model_kv_key(id)), a JSON string holding a model name, left out
of the portable export by the same `ai_provider_` prefix. A task with
Task.model_setting "nutrition" is sent it in place of the provider's fast
model when the provider is private (ai/router.py). Provider.nutrition_model
is the stored name, or None when there is none or the row is not a valid
model name (a hand-edited row is ignored, never trusted). It is written and
deleted with the provider in one transaction (update_provider,
create_provider, delete_provider), and only a private provider may have
one (NUTRITION_MODEL_PRIVATE): a hosted provider needs a daily cap for every
model it serves, and a second model under the fast cap would escape it. The
store refuses one on a hosted address and refuses moving a provider that
has one to a hosted address; a row written by hand on a hosted provider
does not block its other changes, and the router ignores it.
    mark_boundary_violation(id, base_url=, address_class=, now=None) -> bool
    clear_boundary_violation(id, base_url=, address_class=) -> bool
                                 drift (§3.3), set by the router at attempt
                                 time (or a 3xx from a confirmed provider),
                                 ending any local confirmation; cleared by
                                 a passing manual Test (unconfirmed then)
    activity(now=None) -> dict   AI activity: today / week / month groups
    ledger(now=None) -> dict     the privacy ledger (R3.5): the same windows
                                 grouped by privacy, locality and whether
                                 anything was sent, with fixed labels
    task_runs_today(tasks, now=None) -> int   runs counted against a cap
    provider_attempts_today(id, role, now=None) -> int   the same, per
                                 provider and role

Reservation (§3.7). One short `BEGIN IMMEDIATE` transaction (`db.tx()`)
takes SQLite's write lock first, closes stale `started` rows, checks the
caller's claims (kind, base URL, locality) against the stored provider
row, refuses a disabled provider,
counts today's rows, then inserts the `started` row and commits; the
caller sends only after `reserve` returned. The write lock is held by one
connection at a time, whatever thread or process it belongs to, so two
reservations can never both see the count below the cap. There is no
in-process lock.

What counts, per UTC day (§3.7):
- provider cap per role: attempts (rows) of that provider and role with
  status `started` or `ok`. A row stops counting once it ends as
  `error`, `timeout`, `rate_limited`, `invalid_output` or `refused`.
  NULL cap: no provider cap.
- task `daily_cap`: distinct `run_id`s of the task(s) with at least one
  row `started` or `ok`, excluding the current `run_id`, checked on every
  attempt: a run admitted under the cap can fall back to the next
  provider; a new run is refused once the cap is reached.
- legacy rows (migrated from `llm_calls`, `run_id` 'legacy-<id>') are
  ordinary rows: today's `ok` rows count, `error`/`rate_limited` don't.

The privacy/locality CHECK of `ai_calls` is not repeated here: an insert
of a personal row for a hosted or unconfirmed private provider raises
`sqlite3.IntegrityError` from SQLite, the transaction rolls back and
nothing may be sent (§3.3, enforcement point 3). What the CHECK cannot
see is whether the locality is true of the provider: reserve compares it
(and the kind) with the stored row, the confirmation bound to the URL it
was given for, and refuses a provider with a boundary violation.

Transactions: every write here runs on the calling thread's `db`
connection outside any caller transaction; called inside `db.tx()` it
raises RuntimeError (§3.4), so a usage row never rides on, and is never
rolled back with, a caller's transaction.

Times: rows are stamped in UTC (`ts`, ISO 8601). Days are UTC days;
ages for stale closing and pruning compare `ts` to the second, so the
legacy format (naive `datetime.utcnow().isoformat()`) and this module's
(`+00:00`) compare alike.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

import db  # §3.3 import fence: only ai/personal.py and ai/store.py import db

from ai import boundary as _boundary
from ai.adapters import STATUSES as _FAILED_STATUSES
from ai.adapters import gemini as _gemini
from ai.registry import MAX_TOTAL_TIMEOUT_S, ROLES, UNLIMITED

__all__ = [
    "COUNTED_STATUSES",
    "CapReached",
    "ProviderGone",
    "ProviderMismatch",
    "FINAL_STATUSES",
    "InvalidChange",
    "MAX_DAILY_CAP",
    "MAX_PRIORITY",
    "Outcome",
    "Provider",
    "REFUSAL_CODES",
    "SKIP_CODES",
    "RETENTION_DAYS",
    "STALE_AFTER_S",
    "STALE_ERROR_CODE",
    "close_stale",
    "finish",
    "finish_outcome",
    "housekeeping",
    "in_transaction",
    "provider",
    "providers",
    "prune",
    "record_refusal",
    "reserve",
    "activity",
    "LEDGER_LABELS",
    "ledger",
    "ledger_label",
    "BASE_URL_FIXED",
    "DEFAULT_PRIVATE_CONTEXT_TOKENS",
    "EDITABLE",
    "HOSTED_NEEDS_CAPS",
    "NUTRITION_MODEL_PRIVATE",
    "SUGGESTED_DAILY_CAP",
    "classify_base_url",
    "clear_boundary_violation",
    "confirm_local",
    "context_kv_key",
    "nutrition_model_kv_key",
    "create_provider",
    "default_context_tokens",
    "delete_provider",
    "mark_boundary_violation",
    "provider_attempts_today",
    "reorder_providers",
    "revoke_local",
    "set_base_url",
    "task_runs_today",
    "update_provider",
]

log = logging.getLogger("king-of-meal-prep.ai.store")

# H8: ai_calls rows are kept 90 days.
RETENTION_DAYS = 90
# §3.6: a `started` row older than twice the largest total budget was left
# by a crash; the largest a task may declare is MAX_TOTAL_TIMEOUT_S.
STALE_AFTER_S = 2 * MAX_TOTAL_TIMEOUT_S
STALE_ERROR_CODE = "stale"

# §3.7: the statuses that count against a cap.
COUNTED_STATUSES = ("started", "ok")
# What finish() may set: `ok` or one of the failure statuses of schema 9.
FINAL_STATUSES = frozenset({"ok"}) | _FAILED_STATUSES

# Why a run was refused before any provider was reached (record_refusal):
# the AIUnavailable reasons that leave a `refused` row (§3.6, §5).
REFUSAL_CODES = frozenset({"busy", "cap_reached", "local_ai_required"})
# Why one provider was skipped before anything was sent to it (record_skip):
# the router's size check found the prompt too long for its context figure.
SKIP_CODES = frozenset({"context_truncated"})
# ai_calls.provider_kind and .model of a refusal row (NOT NULL columns; no
# provider was reached, so there is none).
NO_PROVIDER_KIND = "none"
NO_MODEL = ""

# error_code is a short fixed token (ai.adapters.CODES or the router's
# own), never provider text.
_ERROR_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")

_MODEL_COLUMNS = MappingProxyType({r: f"model_{r}" for r in ROLES})
_CAP_COLUMNS = MappingProxyType({r: f"daily_cap_{r}" for r in ROLES})
# The context figure of a provider (R2.4) lives in settings_kv, one row per
# provider under this key (schema 9 is final: no column for it). It is
# provider-specific, so the portable export leaves these rows out
# (data_portability.PRIVATE_SETTING_PREFIXES).
CONTEXT_KV_PREFIX = "ai_provider_"
CONTEXT_KV_SUFFIX = "_context_tokens"
# The nutrition model of a provider (4.3.0), kept the same way under
# CONTEXT_KV_PREFIX + id + this suffix.
NUTRITION_KV_SUFFIX = "_nutrition_model"
_PROVIDER_COLUMNS = (
    "id, kind, label, base_url, address_class, "
    "model_fast, model_quality, model_vision, enabled, priority, "
    "local_confirmed_at, local_confirmed_url, boundary_violation_at, "
    "daily_cap_fast, daily_cap_quality, daily_cap_vision, updated_at, "
    "(SELECT value_json FROM settings_kv WHERE key = "
    f"'{CONTEXT_KV_PREFIX}' || ai_providers.id || '{CONTEXT_KV_SUFFIX}') "
    "AS context_json, "
    "(SELECT value_json FROM settings_kv WHERE key = "
    f"'{CONTEXT_KV_PREFIX}' || ai_providers.id || '{NUTRITION_KV_SUFFIX}') "
    "AS nutrition_json"
)


# ---------------------------------------------------------------- providers


@dataclass(frozen=True)
class Provider:
    """One `ai_providers` row as the router needs it. Keys are never here:
    they stay in app.env (§3.2, C2)."""

    id: int
    kind: str
    label: str
    base_url: str | None
    address_class: str                 # 'hosted' | 'private' (stored, §3.3)
    models: Mapping[str, str | None]   # role -> model id
    daily_caps: Mapping[str, int | None]  # role -> cap; None: no cap
    enabled: bool
    priority: int
    local_confirmed_at: str | None
    local_confirmed_url: str | None
    boundary_violation_at: str | None
    # Bumped by every settings change to the row; part of what the router's
    # breaker treats as "settings changed" (§3.2, `misconfigured`).
    updated_at: str | None = None
    # The owner's context figure for this provider (tokens), None when not
    # set: then context_tokens is the default for its class.
    context_tokens_set: int | None = None
    # The owner's nutrition model for this provider (4.3.0), None when not
    # set: the router uses it for a task with model_setting "nutrition" on
    # a private provider, in place of the fast model.
    nutrition_model: str | None = None

    @property
    def context_tokens(self) -> int | None:
        """The context window the router assumes for this provider (owner
        decision 2026-12-15: R2.5 refuses to send a prompt that cannot fit):
        the owner's figure, else DEFAULT_PRIVATE_CONTEXT_TOKENS for a
        private provider and None (no check) for a hosted one."""
        if self.context_tokens_set is not None:
            return self.context_tokens_set
        return default_context_tokens(self.address_class)

    def model(self, role: str) -> str | None:
        return self.models[_role(role)]

    def daily_cap(self, role: str) -> int | None:
        return self.daily_caps[_role(role)]

    @property
    def confirmed(self) -> bool:
        """Confirmed as local by the owner for the URL it now has (§3.3:
        the confirmation is bound to the URL it was given for)."""
        return (
            self.address_class == "private"
            and self.local_confirmed_at is not None
            and self.base_url is not None
            and self.local_confirmed_url == self.base_url
        )

    @property
    def locality(self) -> str:
        """The stored verdict as an `ai_calls.locality`: 'local',
        'private' or 'hosted'. The router still re-verifies the address
        for every attempt (§3.3) before using it."""
        if self.address_class != "private":
            return "hosted"
        return "local" if self.confirmed else "private"


def _role(role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    return role


def _provider_from_row(row: sqlite3.Row) -> Provider:
    return Provider(
        id=int(row["id"]),
        kind=row["kind"],
        label=row["label"],
        base_url=row["base_url"],
        address_class=row["address_class"],
        models=MappingProxyType({r: row[c] for r, c in _MODEL_COLUMNS.items()}),
        daily_caps=MappingProxyType({
            r: (None if row[c] is None else int(row[c]))
            for r, c in _CAP_COLUMNS.items()
        }),
        enabled=bool(row["enabled"]),
        priority=int(row["priority"]),
        local_confirmed_at=row["local_confirmed_at"],
        local_confirmed_url=row["local_confirmed_url"],
        boundary_violation_at=row["boundary_violation_at"],
        updated_at=row["updated_at"],
        context_tokens_set=_context_from_json(row["context_json"]),
        nutrition_model=_nutrition_model_from_json(row["nutrition_json"]),
    )


def _context_from_json(value: str | None) -> int | None:
    """A stored context figure, or None when absent or not a valid one (a
    hand-edited row is ignored, never trusted)."""
    if value is None:
        return None
    try:
        number = json.loads(value)
    except (TypeError, ValueError):
        return None
    if type(number) is not int or not MIN_CONTEXT_TOKENS <= number <= MAX_CONTEXT_TOKENS:
        return None
    return number


def _nutrition_model_from_json(value: str | None) -> str | None:
    """A stored nutrition model name, or None when absent or not a valid
    model name (a hand-edited row is ignored, never trusted)."""
    if value is None:
        return None
    try:
        name = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(name, str) or not _MODEL_ID_RE.match(name):
        return None
    return name


def default_context_tokens(address_class: str) -> int | None:
    """The context figure of a provider whose owner set none: 4096 tokens
    for a private provider (Step 0: Ollama's default window), None for a
    hosted one (its window is large and the router does not check)."""
    return DEFAULT_PRIVATE_CONTEXT_TOKENS if address_class == "private" else None


def context_kv_key(provider_id: int) -> str:
    """The settings_kv key holding provider `provider_id`'s context figure."""
    return f"{CONTEXT_KV_PREFIX}{int(provider_id)}{CONTEXT_KV_SUFFIX}"


def nutrition_model_kv_key(provider_id: int) -> str:
    """The settings_kv key holding provider `provider_id`'s nutrition model."""
    return f"{CONTEXT_KV_PREFIX}{int(provider_id)}{NUTRITION_KV_SUFFIX}"


def providers(*, enabled_only: bool = True) -> list[Provider]:
    """Providers in the owner's priority order (lowest first; id breaks
    ties). Enabled ones only unless `enabled_only` is False."""
    where = " WHERE enabled <> 0" if enabled_only else ""
    rows = db._conn().execute(
        f"SELECT {_PROVIDER_COLUMNS} FROM ai_providers{where} "
        "ORDER BY priority, id"
    ).fetchall()
    return [_provider_from_row(r) for r in rows]


def provider(provider_id: int) -> Provider | None:
    row = db._conn().execute(
        f"SELECT {_PROVIDER_COLUMNS} FROM ai_providers WHERE id = ?",
        (provider_id,),
    ).fetchone()
    return None if row is None else _provider_from_row(row)


# -------------------------------------------------------------- reservation


class CapReached(Exception):
    """The reservation was refused; no row was written and nothing may be
    sent. `reason` is TASK (the run is over: `cap_reached`) or PROVIDER
    (this provider is out for this role today; try the next one)."""

    TASK = "task_cap"
    PROVIDER = "provider_cap"

    def __init__(self, reason: str) -> None:
        if reason not in (self.TASK, self.PROVIDER):
            raise ValueError(f"unknown cap reason {reason!r}")
        self.reason = reason
        super().__init__(f"daily cap reached ({reason})")


def in_transaction() -> bool:
    """True when the calling thread is inside a db transaction (`db.tx()`
    or a raw BEGIN on its connection). `ai.run` refuses to start then
    (§3.4); the router reads it here because only this module and
    ai/personal.py import `db` (§3.3)."""
    return bool(getattr(db._local, "in_tx", False) or db._conn().in_transaction)


def _require_no_tx() -> None:
    """The store's writes never join a caller's transaction (§3.4)."""
    if in_transaction():
        raise RuntimeError("ai.store must not be used inside a db transaction")


class ProviderGone(LookupError):
    """The reservation was refused because no provider has this id (deleted
    after the router chose it). No row was written and nothing may be
    sent. A dedicated class, so the router skips only this case and never
    mistakes another lookup error (a bug) for a vanished provider."""

    def __init__(self, provider_id: int) -> None:
        self.provider_id = provider_id
        super().__init__(f"no AI provider with id {provider_id}")


class ProviderMismatch(Exception):
    """The reservation was refused because what the caller verified about
    the provider (its kind, base URL, locality) does not match the stored
    row, the provider is disabled, or it has a boundary violation (§3.3).
    No row was written and nothing may be sent. `field` names what
    disagreed; values are never echoed."""

    FIELDS = ("disabled", "provider_kind", "base_url", "locality",
              "boundary_violation")

    def __init__(self, field: str) -> None:
        if field not in self.FIELDS:
            raise ValueError(f"unknown mismatch field {field!r}")
        self.field = field
        super().__init__(f"reservation does not match the stored provider ({field})")


def _utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(timezone.utc)


def _stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds")


def _day_bounds(at: datetime) -> tuple[str, str]:
    """[start, end) of the UTC day of `at`, as text bounds for `ts`."""
    day = at.date()
    return day.isoformat(), (day + timedelta(days=1)).isoformat()


def _second(at: datetime) -> str:
    """`at` truncated to the second, as text: 'YYYY-MM-DDTHH:MM:SS'. A `ts`
    compares below it exactly when its first 19 characters (its time to
    the second, in either stored format) are earlier."""
    return at.strftime("%Y-%m-%dT%H:%M:%S")


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _count_task_runs(c: sqlite3.Connection, tasks: Sequence[str],
                     start: str, end: str, run_id: str) -> int:
    marks = ", ".join("?" for _ in tasks)
    return int(c.execute(
        "SELECT COUNT(DISTINCT run_id) FROM ai_calls "
        f"WHERE task IN ({marks}) AND status IN ('started', 'ok') "
        "AND ts >= ? AND ts < ? AND run_id <> ?",
        (*tasks, start, end, run_id),
    ).fetchone()[0])


def _stored_provider(c: sqlite3.Connection, provider_id: int) -> Provider:
    row = c.execute(
        f"SELECT {_PROVIDER_COLUMNS} FROM ai_providers WHERE id = ?",
        (provider_id,),
    ).fetchone()
    if row is None:
        raise ProviderGone(provider_id)
    return _provider_from_row(row)


def _check_claims(stored: Provider, provider_kind: str, base_url: str | None,
                  locality: str) -> None:
    """What the router chose and verified must still be the stored row:
    enabled, same kind, same base URL (a same-class URL change in between
    is refused), same locality with the confirmation bound to the current
    URL (Provider.locality); a provider with a boundary violation serves
    nothing (§3.3)."""
    if not stored.enabled:
        raise ProviderMismatch("disabled")
    if provider_kind != stored.kind:
        raise ProviderMismatch("provider_kind")
    if base_url != stored.base_url:
        raise ProviderMismatch("base_url")
    if locality != stored.locality:
        raise ProviderMismatch("locality")
    if stored.boundary_violation_at is not None:
        raise ProviderMismatch("boundary_violation")


def _close_stale(c: sqlite3.Connection, at: datetime, older_than_s: float) -> int:
    cutoff = _second(at - timedelta(seconds=older_than_s))
    cursor = c.execute(
        "UPDATE ai_calls SET status = 'error', error_code = ? "
        "WHERE status = 'started' AND ts < ?",
        (STALE_ERROR_CODE, cutoff),
    )
    return cursor.rowcount


def _log_closed(closed: int) -> None:
    if closed:
        log.info("closed %d stale ai_calls rows", closed)


def _count_provider_attempts(c: sqlite3.Connection, provider_id: int,
                             role: str, start: str, end: str) -> int:
    return int(c.execute(
        "SELECT COUNT(*) FROM ai_calls "
        "WHERE provider_id = ? AND role = ? AND status IN ('started', 'ok') "
        "AND ts >= ? AND ts < ?",
        (provider_id, role, start, end),
    ).fetchone()[0])


@dataclass(frozen=True)
class Outcome:
    """How one attempt ended: what finish() writes, or what reserve()
    writes for the run's previous attempt in its own transaction
    (`settle`). Checked when built: `status` is `ok` or a failure status
    of schema 9, `error_code` a short fixed token (never provider text;
    the value is not echoed), counts are integers >= 0."""

    call_id: int
    status: str
    error_code: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int | None = None

    def __post_init__(self) -> None:
        if type(self.call_id) is not int:
            raise ValueError("call_id must be an int")
        if self.status not in FINAL_STATUSES:
            raise ValueError(f"status must be one of {sorted(FINAL_STATUSES)}")
        if self.error_code is not None:
            # The value is not echoed: it could be the very text kept out.
            if not isinstance(self.error_code, str) or \
                    not _ERROR_CODE_RE.match(self.error_code):
                raise ValueError("error_code must be a short lower-case token")
            if self.status == "ok":
                raise ValueError("an ok row has no error_code")
        for name in ("input_tokens", "output_tokens", "duration_ms"):
            value = getattr(self, name)
            if value is not None and not _is_count(value):
                raise ValueError(f"{name} must be an integer >= 0 or None")


def _apply_outcome(c: sqlite3.Connection, outcome: Outcome) -> bool:
    """Close the open row `outcome.call_id`; False when it is not open."""
    cursor = c.execute(
        "UPDATE ai_calls SET status = ?, error_code = ?, input_tokens = ?, "
        "output_tokens = ?, duration_ms = ? WHERE id = ? AND status = 'started'",
        (outcome.status, outcome.error_code, outcome.input_tokens,
         outcome.output_tokens, outcome.duration_ms, outcome.call_id),
    )
    return cursor.rowcount == 1


def _log_not_open(outcome: Outcome) -> None:
    log.warning("ai_calls row %s was not open; outcome %s not recorded",
                outcome.call_id, outcome.status)


def reserve(
    *,
    run_id: str,
    attempt: int,
    task: str,
    role: str,
    privacy: str,
    provider_id: int,
    provider_kind: str,
    base_url: str | None,
    locality: str,
    model: str,
    task_cap: object,
    cap_tasks: Sequence[str] | None = None,
    settle: Outcome | None = None,
    now: datetime | None = None,
) -> int:
    """Reserve one attempt: return the id of its new `started` row.

    In one BEGIN IMMEDIATE transaction (db.tx()): close stale `started`
    rows (as close_stale, so a crash's leftovers never hold a cap slot
    for the rest of the day; they are logged only once committed); refuse
    with ProviderMismatch if the stored provider is disabled, if
    `provider_kind`, `base_url` (None for Gemini) or `locality` differ from
    it, or if it has a boundary violation; refuse with CapReached(TASK)
    if `task_cap` (a positive int, or registry.UNLIMITED) is reached by
    other runs of `cap_tasks` (default: just `task`; recipe_generate and
    recipe_generate_local share one count, §3.5); refuse with
    CapReached(PROVIDER) if the provider's cap for `role` is reached;
    otherwise insert the row and commit. Send only after this returned.

    `settle`: the outcome of this run's previous, failed attempt, written
    in the same transaction before the counts (so it no longer counts
    against its provider's cap) and committed only with the new row. The
    run therefore always holds a counting row while it falls back: a new
    run can never take the task-cap slot between a failed attempt and the
    next one (§3.7, "a run admitted under the cap can always fall back").
    When the reservation is refused the settle is rolled back with it and
    the caller still owns that row (finish it at the end of the run).

    Raises CapReached, ProviderMismatch, sqlite3.IntegrityError (the
    privacy/locality CHECK), ProviderGone (a LookupError: no such provider),
    sqlite3.OperationalError (database locked past the busy timeout),
    RuntimeError (inside a db transaction), ValueError (bad arguments).
    In every case the transaction is rolled back, no row is written
    (stale rows stay open too) and nothing may be sent."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise ValueError("run_id must be 1-64 characters of [A-Za-z0-9_-]")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt must be an integer >= 1")
    role = _role(role)
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    if task_cap is not UNLIMITED and not (_is_count(task_cap) and task_cap >= 1):
        raise ValueError("task_cap must be an integer >= 1 or UNLIMITED")
    tasks = (task,) if cap_tasks is None else tuple(cap_tasks)
    if task not in tasks:
        raise ValueError("cap_tasks must include the task itself")
    if settle is not None and not isinstance(settle, Outcome):
        raise ValueError("settle must be an Outcome or None")
    at = _utc(now)
    start, end = _day_bounds(at)
    _require_no_tx()
    with db.tx() as c:
        closed = _close_stale(c, at, STALE_AFTER_S)
        settled = settle is None or _apply_outcome(c, settle)
        stored = _stored_provider(c, provider_id)
        _check_claims(stored, provider_kind, base_url, locality)
        if task_cap is not UNLIMITED:
            if _count_task_runs(c, tasks, start, end, run_id) >= task_cap:
                raise CapReached(CapReached.TASK)
        cap = stored.daily_cap(role)
        if cap is not None:
            cap = max(0, cap)
            if _count_provider_attempts(c, provider_id, role, start, end) >= cap:
                raise CapReached(CapReached.PROVIDER)
        cursor = c.execute(
            "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
            "provider_id, provider_kind, locality, model, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'started')",
            (_stamp(at), run_id, attempt, task, role, privacy, provider_id,
             provider_kind, locality, model),
        )
        call_id = int(cursor.lastrowid)
    _log_closed(closed)  # committed: a refusal rolls the closes back
    if not settled:
        _log_not_open(settle)
    return call_id


def finish(
    call_id: int,
    status: str,
    *,
    error_code: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    duration_ms: int | None = None,
) -> bool:
    """Close an open (`started`) row with its outcome. Returns False, and
    changes nothing, when the row is not open any more (e.g. closed as
    stale). `error_code` is a short fixed token, never provider text."""
    outcome = Outcome(call_id, status, error_code=error_code,
                      input_tokens=input_tokens, output_tokens=output_tokens,
                      duration_ms=duration_ms)
    return finish_outcome(outcome)


def finish_outcome(outcome: Outcome) -> bool:
    """finish() for an Outcome already built."""
    if not isinstance(outcome, Outcome):
        raise ValueError("finish_outcome takes an Outcome")
    _require_no_tx()
    if not _apply_outcome(db._conn(), outcome):
        _log_not_open(outcome)
        return False
    return True


def record_refusal(
    *,
    run_id: str,
    attempt: int,
    task: str,
    role: str,
    privacy: str,
    error_code: str,
    settle: Outcome | None = None,
    now: datetime | None = None,
) -> int:
    """Write the final row of a run refused before any provider was
    reached (§3.6: status `refused`, locality 'none'; §5: `busy` rows in
    AI activity). `error_code` is one of REFUSAL_CODES. The row has no
    provider (provider_id NULL, provider_kind 'none', model ''), is never
    `started` and so never counts against a cap (§3.7). Returns its id.

    `settle`: the outcome of the run's last failed attempt (a run refused
    after falling back, e.g. `cap_reached` or a locked database), written in
    the same transaction, so the end of a run costs one write (one wait for
    SQLite's lock at most). Not written if the refusal row is refused."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise ValueError("run_id must be 1-64 characters of [A-Za-z0-9_-]")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt must be an integer >= 1")
    role = _role(role)
    if privacy not in ("generic", "personal"):
        raise ValueError("privacy must be 'generic' or 'personal'")
    if error_code not in REFUSAL_CODES:
        raise ValueError(f"error_code must be one of {sorted(REFUSAL_CODES)}")
    if not isinstance(task, str) or not task:
        raise ValueError("task must be a non-empty str")
    if settle is not None and not isinstance(settle, Outcome):
        raise ValueError("settle must be an Outcome or None")
    at = _utc(now)
    _require_no_tx()
    with db.tx() as c:
        settled = settle is None or _apply_outcome(c, settle)
        cursor = c.execute(
            "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
            "provider_id, provider_kind, locality, model, status, error_code) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 'none', ?, 'refused', ?)",
            (_stamp(at), run_id, attempt, task, role, privacy, NO_PROVIDER_KIND,
             NO_MODEL, error_code),
        )
        row_id = int(cursor.lastrowid)
    if not settled:
        _log_not_open(settle)
    return row_id


def record_skip(
    *,
    run_id: str,
    attempt: int,
    task: str,
    role: str,
    privacy: str,
    provider_id: int,
    provider_kind: str,
    model: str,
    error_code: str,
    now: datetime | None = None,
) -> int:
    """Write the row of a provider the router skipped before sending
    anything to it (R2.5: the size check found the prompt too long for the
    provider's context figure). Status `refused`, locality 'none' (nothing
    reached the provider, so the privacy CHECK holds for any task),
    `error_code` one of SKIP_CODES, with the provider's id, kind and the
    model it would have used, so AI activity shows which provider could not
    take the text and why. Never `started`, so never counted against a cap
    (§3.7). It settles nothing: the run's previous failed row keeps
    counting until its next reservation. Returns the row's id."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise ValueError("run_id must be 1-64 characters of [A-Za-z0-9_-]")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt must be an integer >= 1")
    role = _role(role)
    if privacy not in ("generic", "personal"):
        raise ValueError("privacy must be 'generic' or 'personal'")
    if error_code not in SKIP_CODES:
        raise ValueError(f"error_code must be one of {sorted(SKIP_CODES)}")
    if not isinstance(task, str) or not task:
        raise ValueError("task must be a non-empty str")
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    if not isinstance(provider_kind, str) or not provider_kind:
        raise ValueError("provider_kind must be a non-empty str")
    if not isinstance(model, str):
        raise ValueError("model must be a str")
    at = _utc(now)
    _require_no_tx()
    with db.tx() as c:
        cursor = c.execute(
            "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
            "provider_id, provider_kind, locality, model, status, error_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'none', ?, 'refused', ?)",
            (_stamp(at), run_id, attempt, task, role, privacy, provider_id,
             provider_kind, model, error_code),
        )
        return int(cursor.lastrowid)


# ------------------------------------------------------------- housekeeping


def close_stale(now: datetime | None = None, *,
                older_than_s: float = STALE_AFTER_S) -> int:
    """Close `started` rows older than `older_than_s` (left by a crash) as
    `error` with error_code 'stale', so they stop counting (§3.6). reserve()
    does the same in its own transaction. Returns the number closed."""
    _require_no_tx()
    closed = _close_stale(db._conn(), _utc(now), older_than_s)
    _log_closed(closed)
    return closed


def prune(now: datetime | None = None, *, keep_days: int = RETENTION_DAYS) -> int:
    """Delete rows older than `keep_days` days (H8: 90). A row exactly
    `keep_days` old (to the second) is kept. Returns the number deleted."""
    _require_no_tx()
    cutoff = _second(_utc(now) - timedelta(days=keep_days))
    cursor = db._conn().execute(
        "DELETE FROM ai_calls WHERE ts < ?", (cutoff,)
    )
    if cursor.rowcount:
        log.info("pruned %d ai_calls rows older than %d days",
                 cursor.rowcount, keep_days)
    return cursor.rowcount


def housekeeping(now: datetime | None = None) -> tuple[int, int]:
    """Start-up maintenance (§3.6): close stale rows, then prune.
    Returns (closed, pruned)."""
    at = _utc(now)
    return close_stale(at), prune(at)


# ------------------------------------------------------------ settings edit

# What PATCH /api/ai/providers/<id> may change in the row (R1.8: enabled,
# priority, models, daily_caps; R2.4: label, base_url, context_tokens).
# The key is not here: it stays in app.env (§3.2, C2).
EDITABLE = ("label", "base_url", "enabled", "priority", "models", "daily_caps",
            "context_tokens", "nutrition_model")
# What create_provider takes (POST /api/ai/providers, R2.4).
CREATABLE = ("kind", "label", "base_url", "enabled", "priority", "models",
             "daily_caps", "context_tokens", "nutrition_model")
# Decision 17: no native Ollama adapter; 'ollama' stays in the schema only.
CREATABLE_KINDS = ("gemini", "openai_compat")
MAX_PRIORITY = 1000
MAX_DAILY_CAP = 1_000_000
# §3.4, owner H8: the daily cap the form suggests for a paid provider.
SUGGESTED_DAILY_CAP = 50
MAX_LABEL_LENGTH = 60
MAX_BASE_URL_LENGTH = 2048
# The context figure (tokens): Step 0 measured 4096 as Ollama's default
# window on the reference deployment; the owner sets another figure per
# provider (e.g. a server with a larger num_ctx).
DEFAULT_PRIVATE_CONTEXT_TOKENS = 4096
MIN_CONTEXT_TOKENS = 512
MAX_CONTEXT_TOKENS = 10_000_000
GEMINI_LABEL = "Gemini"
# A model id as stored for any kind: visible ASCII without spaces, quotes,
# '#', '$', '?', '&' or a backslash; '/' and ':' allowed (an
# OpenAI-compatible server's "org/model:tag"). Each adapter may be stricter
# (Gemini: _gemini.valid_model), checked here at save time.
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}\Z")

# Fixed sentences of a refused change (the submitted value is never echoed).
NOTHING_TO_CHANGE = "Nothing to change."
EDIT_FIELDS_SENTENCE = ("Only label, base_url, enabled, priority, models, "
                        "daily_caps, context_tokens and nutrition_model can be "
                        "changed here.")
CREATE_FIELDS_SENTENCE = ("Only kind, label, base_url, enabled, priority, models, "
                          "daily_caps, context_tokens and nutrition_model can be "
                          "set here.")
KIND_SENTENCE = "The kind must be gemini or openai_compat."
GEMINI_EXISTS = "There is already a Gemini provider."
LABEL_SENTENCE = (f"The name must be 1 to {MAX_LABEL_LENGTH} characters on one line, "
                  "without invisible formatting characters.")
BASE_URL_REQUIRED = "This provider needs an address (base URL)."
BASE_URL_FIXED = "This provider's address is fixed and cannot be changed."
HOSTED_NEEDS_CAPS = ("An internet provider needs a daily limit for every role "
                     f"it has a model for ({SUGGESTED_DAILY_CAP} a day is a good "
                     "start). Set the limits first.")
CONTEXT_SENTENCE = (f"Must be a whole number from {MIN_CONTEXT_TOKENS} to "
                    f"{MAX_CONTEXT_TOKENS}, or empty for the default.")
ORDER_SENTENCE = "Send the id of every provider exactly once, in the new order."
NUTRITION_MODEL_PRIVATE = ("Only a provider on your own network can have a nutrition "
                           "model. Clear the nutrition model first to use an internet "
                           "address.")


class InvalidChange(ValueError):
    """A provider change or creation was refused: `field` names it and
    `message` is a fixed sentence (the submitted value is never echoed).
    Nothing was written."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        self.message = message
        super().__init__(message)


def _valid_model(kind: str, value: str) -> bool:
    if not _MODEL_ID_RE.match(value):
        return False
    return kind != "gemini" or _gemini.valid_model(value)


def _role_map(kind: str, name: str, value: object) -> dict[str, object]:
    """Check `models` or `daily_caps`: an object holding some of the roles.
    models: a model id, or null / "" for none. daily_caps: an integer
    0..MAX_DAILY_CAP, or null for no cap."""
    if not isinstance(value, dict) or not value:
        raise InvalidChange(name, "Must be an object with fast, quality or vision.")
    out: dict[str, object] = {}
    for role, item in value.items():
        if role not in ROLES:
            raise InvalidChange(name, "Only fast, quality and vision can be set.")
        where = f"{name}.{role}"
        if name == "models":
            if item is None or item == "":
                out[role] = None
            elif not isinstance(item, str) or not _valid_model(kind, item):
                raise InvalidChange(where, "Not a valid model name.")
            else:
                out[role] = item
        else:
            if item is None:
                out[role] = None
            elif type(item) is not int or not 0 <= item <= MAX_DAILY_CAP:
                raise InvalidChange(
                    where, f"Must be a whole number from 0 to {MAX_DAILY_CAP}, "
                    "or empty for no cap.")
            else:
                out[role] = item
    return out


def _label(value: object) -> str:
    """A display name: stripped, 1..MAX_LABEL_LENGTH characters, no control
    or format characters (line breaks, bidi overrides, zero-width joiners:
    two names that look the same must not differ invisibly)."""
    if not isinstance(value, str):
        raise InvalidChange("label", LABEL_SENTENCE)
    label = value.strip()
    if not 1 <= len(label) <= MAX_LABEL_LENGTH or any(
            unicodedata.category(ch).startswith("C") for ch in label):
        raise InvalidChange("label", LABEL_SENTENCE)
    return label


def _enabled(value: object) -> int:
    if type(value) is not bool:
        raise InvalidChange("enabled", "Must be true or false.")
    return 1 if value else 0


def _priority(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_PRIORITY:
        raise InvalidChange(
            "priority", f"Must be a whole number from 1 to {MAX_PRIORITY}.")
    return value


def _context(value: object) -> int | None:
    """A context figure: None (the class default) or an integer in
    MIN_CONTEXT_TOKENS..MAX_CONTEXT_TOKENS."""
    if value is None:
        return None
    if type(value) is not int or not MIN_CONTEXT_TOKENS <= value <= MAX_CONTEXT_TOKENS:
        raise InvalidChange("context_tokens", CONTEXT_SENTENCE)
    return value


def _nutrition_model(kind: str, value: object) -> str | None:
    """A nutrition model as submitted: None or "" for none; a model name
    as for `models` (_valid_model); anything else is
    InvalidChange('nutrition_model', 'Not a valid model name.')."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _valid_model(kind, value):
        raise InvalidChange("nutrition_model", "Not a valid model name.")
    return value


def _check_nutrition_private(address_class: str, nutrition_model: str | None) -> None:
    """4.3.0: only a private provider may have a nutrition model, enabled
    or not (NUTRITION_MODEL_PRIVATE). Checked on the class and model as
    they would be stored."""
    if nutrition_model is not None and address_class != _boundary.PRIVATE:
        raise InvalidChange("nutrition_model", NUTRITION_MODEL_PRIVATE)


def _stored_nutrition_model(c: sqlite3.Connection, provider_id: int) -> str | None:
    """Provider `provider_id`'s nutrition model as stored, read in the
    caller's transaction (None: none, or not a valid name)."""
    row = c.execute("SELECT value_json FROM settings_kv WHERE key = ?",
                    (nutrition_model_kv_key(provider_id),)).fetchone()
    return None if row is None else _nutrition_model_from_json(row["value_json"])


def _base_url_input(value: object) -> str:
    """Form input for a base URL: stripped (R2.3 note); missing or blank is
    BASE_URL_REQUIRED; not a string or too long is the bad_url sentence.
    Everything else is for classify_base_url."""
    if value is None:
        raise InvalidChange("base_url", BASE_URL_REQUIRED)
    if not isinstance(value, str):
        raise InvalidChange("base_url", _boundary.REFUSED_SENTENCES["bad_url"])
    url = value.strip()
    if not url:
        raise InvalidChange("base_url", BASE_URL_REQUIRED)
    if len(url) > MAX_BASE_URL_LENGTH:
        raise InvalidChange("base_url", _boundary.REFUSED_SENTENCES["bad_url"])
    return url


def _check_hosted_caps(state: Mapping[str, object]) -> None:
    """§3.4: a hosted provider other than Gemini, when enabled, needs a
    daily cap for every role it serves (has a model for). Checked on the
    row as it would be stored, so every path is covered: creating it
    enabled, enabling it, adding a model, removing a cap, moving its URL to
    a hosted address. Disabling is always accepted."""
    if (state["kind"] == "gemini" or state["address_class"] != _boundary.HOSTED
            or not state["enabled"]):
        return
    for role in sorted(ROLES):
        if state[_MODEL_COLUMNS[role]] and state[_CAP_COLUMNS[role]] is None:
            raise InvalidChange("daily_caps", HOSTED_NEEDS_CAPS)


def _base_url_columns(base_url: str,
                      verdict: _boundary.Classification) -> dict[str, object]:
    """The columns a changed base URL sets (§3.3): its class, and the local
    confirmation and boundary violation cleared."""
    return {"base_url": base_url, "address_class": verdict.address_class,
            "local_confirmed_at": None, "local_confirmed_url": None,
            "boundary_violation_at": None}


def _set_context(c: sqlite3.Connection, provider_id: int, value: int | None,
                 at: datetime) -> None:
    """Store (or, for None, remove) provider `provider_id`'s context figure
    in settings_kv, in the caller's transaction."""
    key = context_kv_key(provider_id)
    if value is None:
        c.execute("DELETE FROM settings_kv WHERE key = ?", (key,))
        return
    c.execute(
        "INSERT INTO settings_kv (key, value_json, updated_at, is_default) "
        "VALUES (?, ?, ?, 0) ON CONFLICT(key) DO UPDATE SET "
        "value_json = excluded.value_json, updated_at = excluded.updated_at, "
        "is_default = 0",
        (key, json.dumps(value), _stamp(at)))


def _set_nutrition_model(c: sqlite3.Connection, provider_id: int,
                         value: str | None, at: datetime) -> None:
    """Store (or, for None, remove) provider `provider_id`'s nutrition model
    in settings_kv, in the caller's transaction."""
    key = nutrition_model_kv_key(provider_id)
    if value is None:
        c.execute("DELETE FROM settings_kv WHERE key = ?", (key,))
        return
    c.execute(
        "INSERT INTO settings_kv (key, value_json, updated_at, is_default) "
        "VALUES (?, ?, ?, 0) ON CONFLICT(key) DO UPDATE SET "
        "value_json = excluded.value_json, updated_at = excluded.updated_at, "
        "is_default = 0",
        (key, json.dumps(value), _stamp(at)))


def _after(at: datetime, previous: str | None) -> datetime:
    """`at`, or one microsecond after `previous` when `at` is not later
    (same microsecond, or a clock step back): every saved change gets a new
    `updated_at`, so the breaker always sees a settings change."""
    try:
        before = datetime.fromisoformat(previous) if previous else None
    except ValueError:
        return at
    if before is None:
        return at
    if before.tzinfo is None:
        before = before.replace(tzinfo=timezone.utc)
    return at if at > before else before + timedelta(microseconds=1)


def _row(c: sqlite3.Connection, provider_id: int) -> sqlite3.Row | None:
    return c.execute("SELECT * FROM ai_providers WHERE id = ?",
                     (provider_id,)).fetchone()


def update_provider(provider_id: int, changes: Mapping[str, object], *,
                    resolver=None, now: datetime | None = None) -> Provider | None:
    """Apply a Settings edit to provider `provider_id` and return it, or
    None when there is no such provider. `changes` may hold only EDITABLE
    keys: `label` (a str, stripped), `base_url` (a str, stripped; not for
    Gemini), `enabled` (a bool), `priority` (an int 1..MAX_PRIORITY),
    `models` and `daily_caps` (role -> value, see _role_map; roles not
    given keep their value), `context_tokens` (an int, or None for the
    class default), `nutrition_model` (a model name, or None / "" for
    none). Raises InvalidChange (nothing written) for anything else, when
    the row as it would be stored breaks the hosted-caps rule
    (_check_hosted_caps, HOSTED_NEEDS_CAPS), and when a nutrition model is
    given to, or kept by, a provider whose class would not be private
    (NUTRITION_MODEL_PRIVATE; checked only when the nutrition model or the
    address class changes, so a hand-written value on a hosted row does
    not block its other changes).

    A base URL different from the stored one is classified first
    (classify_base_url, outside any transaction: the lookup may wait up to
    boundary.LOOKUP_TIMEOUT_S); then stored with its class, the local
    confirmation and boundary_violation_at cleared (§3.3). A base URL equal
    to the stored one is not an edit of the address: no lookup, the class,
    confirmation and any boundary violation stay (clearing that needs a
    passing Test). Every accepted change sets `updated_at`, part of the
    router breaker's fingerprint: a saved change clears `misconfigured`
    (§3.2). The key is not here (app.env)."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    if not isinstance(changes, Mapping) or not changes:
        raise InvalidChange("", NOTHING_TO_CHANGE)
    for name in changes:
        if name not in EDITABLE:
            raise InvalidChange("", EDIT_FIELDS_SENTENCE)
    _require_no_tx()
    stored = provider(provider_id)
    if stored is None:
        return None
    kind = stored.kind
    columns: dict[str, object] = {}
    if "label" in changes:
        columns["label"] = _label(changes["label"])
    if "enabled" in changes:
        columns["enabled"] = _enabled(changes["enabled"])
    if "priority" in changes:
        columns["priority"] = _priority(changes["priority"])
    if "models" in changes:
        for role, value in _role_map(kind, "models", changes["models"]).items():
            columns[_MODEL_COLUMNS[role]] = value
    if "daily_caps" in changes:
        for role, value in _role_map(kind, "daily_caps",
                                     changes["daily_caps"]).items():
            columns[_CAP_COLUMNS[role]] = value
    set_context = "context_tokens" in changes
    context = _context(changes.get("context_tokens"))
    set_nutrition = "nutrition_model" in changes
    nutrition = _nutrition_model(kind, changes.get("nutrition_model"))
    new_url = verdict = None
    if "base_url" in changes:
        if kind == "gemini":
            raise InvalidChange("base_url", BASE_URL_FIXED)
        url = _base_url_input(changes["base_url"])
        if url != stored.base_url:
            verdict = classify_base_url(url, resolver=resolver)
            new_url = url
    at = _utc(now)
    with db.tx() as c:
        row = _row(c, provider_id)
        if row is None:
            return None
        if new_url is not None and new_url != row["base_url"]:
            columns.update(_base_url_columns(new_url, verdict))
        address_class = columns.get("address_class", row["address_class"])
        if set_nutrition or address_class != row["address_class"]:
            _check_nutrition_private(
                address_class,
                nutrition if set_nutrition else _stored_nutrition_model(c, provider_id))
        _check_hosted_caps({**dict(row), **columns})
        columns["updated_at"] = _stamp(_after(at, row["updated_at"]))
        assignments = ", ".join(f"{name} = ?" for name in columns)
        c.execute(f"UPDATE ai_providers SET {assignments} WHERE id = ?",
                  (*columns.values(), provider_id))
        if set_context:
            _set_context(c, provider_id, context, at)
        if set_nutrition:
            _set_nutrition_model(c, provider_id, nutrition, at)
        updated = _stored_provider(c, provider_id)
    log.info("ai provider %s settings changed (%s)", provider_id,
             ", ".join(sorted(changes)))
    if "address_class" in columns:
        log.info("ai provider %s base URL changed (class %s)", provider_id,
                 columns["address_class"])
    return updated


def create_provider(spec: Mapping[str, object], *, resolver=None,
                    now: datetime | None = None,
                    before_commit: Callable[[Provider], None] | None = None
                    ) -> Provider:
    """Add a provider (POST /api/ai/providers) and return it. `spec` may
    hold only CREATABLE keys:

    - `kind`: 'gemini' or 'openai_compat' (required; Decision 17: no
      'ollama'). At most one Gemini provider exists (the partial unique
      index): a second one is GEMINI_EXISTS.
    - `label`: required for openai_compat; Gemini defaults to "Gemini".
    - `base_url`: required for openai_compat (stripped, then classified as
      update_provider does, outside any transaction: Unresolvable and
      Refused are InvalidChange with their sentence and nothing is stored);
      none for Gemini (BASE_URL_FIXED), which is always hosted.
    - `enabled` (default true), `priority` (default: after the last one),
      `models`, `daily_caps` (as update_provider; Gemini defaults to the
      fresh-install models and caps when not given), `context_tokens`,
      `nutrition_model` (as update_provider).

    The hosted-caps rule (_check_hosted_caps) applies: a hosted
    openai_compat provider created enabled needs a cap for every role it
    has a model for. A hosted provider cannot have a nutrition model
    (NUTRITION_MODEL_PRIVATE). Raises InvalidChange, nothing written.

    The key is not here (app.env). `before_commit(provider)` is where the
    caller writes the new id's key line: it is called inside the
    transaction, after the row is inserted and before the commit, so a
    committed row has always had its key line written (R2.5, review #35:
    no window in which an enabled provider exists while line N may still
    hold a stale key from before a database restore or reset). If it
    raises, the transaction is rolled back, nothing is stored and the
    exception propagates. It must not use the database itself (the write
    lock is held)."""
    if not isinstance(spec, Mapping):
        raise InvalidChange("", CREATE_FIELDS_SENTENCE)
    for name in spec:
        if name not in CREATABLE:
            raise InvalidChange("", CREATE_FIELDS_SENTENCE)
    kind = spec.get("kind")
    if kind not in CREATABLE_KINDS:
        raise InvalidChange("kind", KIND_SENTENCE)
    gemini = kind == "gemini"
    if gemini and spec.get("label") is None:
        label = GEMINI_LABEL
    else:
        label = _label(spec.get("label"))
    columns: dict[str, object] = {
        "kind": kind, "label": label,
        "enabled": _enabled(spec.get("enabled", True)),
        "local_confirmed_at": None,
    }
    priority = None if spec.get("priority") is None else _priority(spec["priority"])
    models: dict[str, object] = {r: None for r in ROLES}
    caps: dict[str, object] = {r: None for r in ROLES}
    if gemini:
        models.update(fast=db.GEMINI_MODEL_FAST, quality=db.GEMINI_MODEL_QUALITY)
        caps.update(fast=db.GEMINI_DEFAULT_DAILY_CAPS["flash"],
                    quality=db.GEMINI_DEFAULT_DAILY_CAPS["pro"])
    if "models" in spec:
        models.update(_role_map(kind, "models", spec["models"]))
    if "daily_caps" in spec:
        caps.update(_role_map(kind, "daily_caps", spec["daily_caps"]))
    for role in ROLES:
        columns[_MODEL_COLUMNS[role]] = models[role]
        columns[_CAP_COLUMNS[role]] = caps[role]
    context = _context(spec.get("context_tokens"))
    nutrition = _nutrition_model(kind, spec.get("nutrition_model"))
    _require_no_tx()
    if gemini:
        if spec.get("base_url") is not None:
            raise InvalidChange("base_url", BASE_URL_FIXED)
        columns.update(base_url=None, address_class=_boundary.HOSTED)
    else:
        url = _base_url_input(spec.get("base_url"))
        verdict = classify_base_url(url, resolver=resolver)
        columns.update(base_url=url, address_class=verdict.address_class)
    _check_nutrition_private(columns["address_class"], nutrition)
    _check_hosted_caps(columns)
    at = _utc(now)
    with db.tx() as c:
        if gemini and c.execute("SELECT 1 FROM ai_providers WHERE kind = 'gemini'"
                                ).fetchone() is not None:
            raise InvalidChange("kind", GEMINI_EXISTS)
        if priority is None:
            last = c.execute("SELECT COALESCE(MAX(priority), 0) FROM ai_providers"
                             ).fetchone()[0]
            priority = min(MAX_PRIORITY, int(last) + 1)
        stamp = _stamp(at)
        columns.update(priority=priority, created_at=stamp, updated_at=stamp)
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cursor = c.execute(f"INSERT INTO ai_providers ({names}) VALUES ({marks})",
                           tuple(columns.values()))
        provider_id = int(cursor.lastrowid)
        _set_context(c, provider_id, context, at)
        _set_nutrition_model(c, provider_id, nutrition, at)
        created = _stored_provider(c, provider_id)
        if before_commit is not None:
            before_commit(created)  # raises: rolled back, nothing stored
    log.info("ai provider %s created (kind %s, class %s)", provider_id, kind,
             created.address_class)
    return created


def delete_provider(provider_id: int) -> Provider | None:
    """Delete provider `provider_id`, its context figure and its nutrition
    model; return the
    deleted row, or None when there is none. Its `ai_calls` rows stay (AI
    activity shows them without a label); AUTOINCREMENT never gives the id
    to another provider (Decision 8). The caller empties the key line."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    _require_no_tx()
    with db.tx() as c:
        row = c.execute(f"SELECT {_PROVIDER_COLUMNS} FROM ai_providers WHERE id = ?",
                        (provider_id,)).fetchone()
        if row is None:
            return None
        c.execute("DELETE FROM ai_providers WHERE id = ?", (provider_id,))
        c.execute("DELETE FROM settings_kv WHERE key = ?",
                  (context_kv_key(provider_id),))
        c.execute("DELETE FROM settings_kv WHERE key = ?",
                  (nutrition_model_kv_key(provider_id),))
    log.info("ai provider %s deleted", provider_id)
    return _provider_from_row(row)


def reorder_providers(ids: object, *, now: datetime | None = None) -> list[Provider]:
    """Set the priority order (POST /api/ai/providers/order): `ids` lists
    every provider's id exactly once, first tried first; priorities become
    1..n. An unknown, missing or repeated id, or anything but a list of
    integers, is InvalidChange('ids', ORDER_SENTENCE) and nothing changes.
    A provider whose priority changes gets a new `updated_at` (as a PATCH
    of its priority). Returns the providers in the new order."""
    if (not isinstance(ids, list) or len(ids) > MAX_PRIORITY
            or any(type(i) is not int for i in ids) or len(set(ids)) != len(ids)):
        raise InvalidChange("ids", ORDER_SENTENCE)
    at = _utc(now)
    _require_no_tx()
    with db.tx() as c:
        current = {int(r["id"]): r for r in c.execute(
            "SELECT id, priority, updated_at FROM ai_providers").fetchall()}
        if set(current) != set(ids):
            raise InvalidChange("ids", ORDER_SENTENCE)
        for position, pid in enumerate(ids, start=1):
            if current[pid]["priority"] != position:
                c.execute("UPDATE ai_providers SET priority = ?, updated_at = ? "
                          "WHERE id = ?",
                          (position, _stamp(_after(at, current[pid]["updated_at"])),
                           pid))
        ordered = [_stored_provider(c, pid) for pid in ids]
    log.info("ai providers reordered (%d)", len(ordered))
    return ordered


# ------------------------------------------------- address class and drift


def classify_base_url(base_url: object, *,
                      resolver=None) -> _boundary.Classification:
    """The save-time verdict on a base URL (§3.3): its
    boundary.Classification (address_class to store), or InvalidChange
    ('base_url', sentence) and nothing may be stored: Refused -> its fixed
    sentence (exc.sentence); Unresolvable (NXDOMAIN, SERVFAIL, lookup
    timeout, 0.0.0.0 / :: answers) -> boundary.UNRESOLVABLE_SENTENCE. The
    name lookup waits up to boundary.LOOKUP_TIMEOUT_S: never call this
    inside a transaction. `resolver`: getaddrinfo's signature (tests)."""
    if not isinstance(base_url, str):
        raise InvalidChange("base_url", _boundary.REFUSED_SENTENCES["bad_url"])
    try:
        return _boundary.classify_url(base_url, resolver=resolver)
    except _boundary.Unresolvable as exc:
        log.info("base URL not saved: lookup failed (%s)", exc.code)
        raise InvalidChange("base_url", _boundary.UNRESOLVABLE_SENTENCE) from None
    except _boundary.Refused as exc:
        log.info("base URL not saved: refused (%s)", exc.code)
        raise InvalidChange("base_url", exc.sentence) from None


def set_base_url(provider_id: int, base_url: object, *, resolver=None,
                 now: datetime | None = None) -> Provider | None:
    """Change provider `provider_id`'s base URL alone (§3.3) and return the
    provider, or None when there is no such provider.

    The URL is classified first (classify_base_url, outside any
    transaction: the lookup may wait); InvalidChange and nothing written
    when it is refused or does not resolve. Then, in one transaction: a
    kind with a fixed base (Gemini) is refused (BASE_URL_FIXED); a URL
    equal to the stored one is not an edit (nothing changes: a boundary
    violation then still needs a passing Test); a stored nutrition model
    on a provider moving to a non-private class is refused
    (NUTRITION_MODEL_PRIVATE); the hosted-caps rule
    (_check_hosted_caps) is checked on the row as it would be stored;
    otherwise base_url and the new address_class are stored, the local
    confirmation and boundary_violation_at are cleared, and updated_at is
    bumped (the breaker sees a settings change). update_provider applies
    the same rules to a base URL edited together with other fields (the
    PATCH route)."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    verdict = classify_base_url(base_url, resolver=resolver)
    at = _utc(now)
    _require_no_tx()
    with db.tx() as c:
        row = _row(c, provider_id)
        if row is None:
            return None
        if row["kind"] == "gemini":
            raise InvalidChange("base_url", BASE_URL_FIXED)
        if row["base_url"] == base_url:
            return _stored_provider(c, provider_id)
        columns = _base_url_columns(base_url, verdict)
        _check_nutrition_private(columns["address_class"],
                                 _stored_nutrition_model(c, provider_id))
        _check_hosted_caps({**dict(row), **columns})
        columns["updated_at"] = _stamp(_after(at, row["updated_at"]))
        assignments = ", ".join(f"{name} = ?" for name in columns)
        c.execute(f"UPDATE ai_providers SET {assignments} WHERE id = ?",
                  (*columns.values(), provider_id))
        updated = _stored_provider(c, provider_id)
    log.info("ai provider %s base URL changed (class %s)", provider_id,
             verdict.address_class)
    return updated


# Fixed sentences of a refused confirmation (R3.1).
CONFIRM_GEMINI = "Gemini is an internet provider and cannot be confirmed as local."
CONFIRM_NOT_PRIVATE = ("Only a provider whose address is on your own network can be "
                       "confirmed as local.")
CONFIRM_UNRESOLVABLE = ("The address could not be resolved; confirm again when the "
                        "server is reachable.")
CONFIRM_VIOLATION = ("This provider is blocked because its address changed. Press "
                     "Test first: a pass clears it.")
CONFIRM_CHANGED = "The provider changed while it was being checked. Try again."


def confirm_local(provider_id: int, *, resolver=None,
                  now: datetime | None = None) -> Provider | None:
    """The owner's confirmation that provider `provider_id` runs on their
    own machines (§3.3, R3.1): return the provider, confirmed, or None when
    there is no such provider.

    Refused (InvalidChange, field '', a fixed sentence; nothing written):
    Gemini (CONFIRM_GEMINI; the schema CHECK forbids it too); a provider
    with a boundary violation (CONFIRM_VIOLATION: a passing Test first);
    a provider whose stored class is not private, or whose base URL,
    classified again now (boundary.classify_url, outside any transaction,
    a lookup of at most boundary.LOOKUP_TIMEOUT_S), is not private
    (CONFIRM_NOT_PRIVATE: hosted or Refused) or does not resolve
    (CONFIRM_UNRESOLVABLE). A refusal records no drift: the next attempt
    or Test classifies again and does that.

    Stored: local_confirmed_at (now) with local_confirmed_url, the base URL
    it was given for (Provider.confirmed holds only while base_url equals
    it; an edit of the URL clears both, _base_url_columns), in one
    transaction that checks the row still has the classified URL, the
    private class and no violation (else CONFIRM_CHANGED). updated_at is
    bumped: the confirmation is an owner's settings change."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    _require_no_tx()
    stored = provider(provider_id)
    if stored is None:
        return None
    if stored.kind == "gemini":
        raise InvalidChange("", CONFIRM_GEMINI)
    if stored.boundary_violation_at is not None:
        raise InvalidChange("", CONFIRM_VIOLATION)
    if stored.address_class != _boundary.PRIVATE or stored.base_url is None:
        raise InvalidChange("", CONFIRM_NOT_PRIVATE)
    try:
        verdict = _boundary.classify_url(stored.base_url, resolver=resolver)
    except _boundary.Unresolvable as exc:
        log.info("ai provider %s not confirmed: lookup failed (%s)", provider_id,
                 exc.code)
        raise InvalidChange("", CONFIRM_UNRESOLVABLE) from None
    except _boundary.Refused as exc:
        log.info("ai provider %s not confirmed: refused (%s)", provider_id, exc.code)
        raise InvalidChange("", CONFIRM_NOT_PRIVATE) from None
    if verdict.address_class != _boundary.PRIVATE:
        log.info("ai provider %s not confirmed: class %s", provider_id,
                 verdict.address_class)
        raise InvalidChange("", CONFIRM_NOT_PRIVATE)
    at = _utc(now)
    with db.tx() as c:
        row = _row(c, provider_id)
        if row is None:
            return None
        if (row["kind"] == "gemini" or row["base_url"] != stored.base_url
                or row["address_class"] != _boundary.PRIVATE
                or row["boundary_violation_at"] is not None):
            raise InvalidChange("", CONFIRM_CHANGED)
        c.execute("UPDATE ai_providers SET local_confirmed_at = ?, "
                  "local_confirmed_url = ?, updated_at = ? WHERE id = ?",
                  (_stamp(at), row["base_url"],
                   _stamp(_after(at, row["updated_at"])), provider_id))
        confirmed = _stored_provider(c, provider_id)
    log.warning("ai provider %s confirmed as local by the owner", provider_id)
    return confirmed


def revoke_local(provider_id: int, *, now: datetime | None = None) -> Provider | None:
    """Clear provider `provider_id`'s local confirmation (R3.1) and return
    the provider, or None when there is no such provider. Nothing is
    written when there is none to clear; otherwise updated_at is bumped
    (an owner's settings change)."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    at = _utc(now)
    _require_no_tx()
    with db.tx() as c:
        row = _row(c, provider_id)
        if row is None:
            return None
        cleared = (row["local_confirmed_at"] is not None
                   or row["local_confirmed_url"] is not None)
        if cleared:
            c.execute("UPDATE ai_providers SET local_confirmed_at = NULL, "
                      "local_confirmed_url = NULL, updated_at = ? WHERE id = ?",
                      (_stamp(_after(at, row["updated_at"])), provider_id))
        revoked = _stored_provider(c, provider_id)
    if cleared:
        log.warning("ai provider %s: local confirmation revoked", provider_id)
    return revoked


def mark_boundary_violation(provider_id: int, *, base_url: str | None,
                            address_class: str,
                            now: datetime | None = None) -> bool:
    """Record drift (§3.3): set boundary_violation_at on provider
    `provider_id` if it still has the `base_url` (None for Gemini) and the
    stored `address_class` the attempt compared against, and no violation
    yet. Persisted, so it survives a restart; the provider then serves
    nothing (router eligibility, reserve) until a passing manual Test that
    computes the stored class again (clear_boundary_violation) or an edit
    of the URL (set_base_url). Drift also ends a local confirmation (owner
    decision 2026-12-21): the same UPDATE sets local_confirmed_at and
    local_confirmed_url to NULL, so every drift path (attempt-time class
    change or refused address, a 3xx from a confirmed provider in a run or
    a Test) clears it in one write, and no clearing of the mark brings it
    back: the owner confirms again. updated_at is not touched (not a
    settings change). Returns True when the mark was written."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    at = _utc(now)
    _require_no_tx()
    cursor = db._conn().execute(
        "UPDATE ai_providers SET boundary_violation_at = ?, "
        "local_confirmed_at = NULL, local_confirmed_url = NULL WHERE id = ? "
        "AND base_url IS ? AND address_class = ? AND boundary_violation_at IS NULL",
        (_stamp(at), provider_id, base_url, address_class))
    if cursor.rowcount:
        log.warning("ai provider %s: boundary violation recorded", provider_id)
    return cursor.rowcount == 1


def clear_boundary_violation(provider_id: int, *, base_url: str | None,
                             address_class: str) -> bool:
    """Clear boundary_violation_at after a passing manual Test that
    computed `address_class`, the stored class, for `base_url` (§3.3);
    nothing changes when the row has another URL or class by now. The local
    confirmation the mark ended is not restored (mark_boundary_violation):
    the provider comes back unconfirmed. The same UPDATE also sets
    local_confirmed_at and local_confirmed_url to NULL, so a row that is
    both marked and confirmed (which the app never writes, but a hand-edited
    or restored database can hold) comes back unconfirmed too. Returns True
    when a mark was cleared."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    _require_no_tx()
    cursor = db._conn().execute(
        "UPDATE ai_providers SET boundary_violation_at = NULL, "
        "local_confirmed_at = NULL, local_confirmed_url = NULL WHERE id = ? "
        "AND base_url IS ? AND address_class = ? "
        "AND boundary_violation_at IS NOT NULL",
        (provider_id, base_url, address_class))
    return cursor.rowcount == 1


# ----------------------------------------------------------------- activity


def task_runs_today(tasks: Sequence[str], *, now: datetime | None = None) -> int:
    """Runs of `tasks` today (UTC) that count against a task's daily_cap
    (§3.7: at least one row `started` or `ok`)."""
    start, end = _day_bounds(_utc(now))
    return _count_task_runs(db._conn(), tuple(tasks), start, end, "")


def provider_attempts_today(provider_id: int, role: str, *,
                            now: datetime | None = None) -> int:
    """Attempts of provider `provider_id` for `role` today (UTC) that count
    against its daily cap for the role (§3.7: `started` or `ok`)."""
    start, end = _day_bounds(_utc(now))
    return _count_provider_attempts(db._conn(), provider_id, _role(role), start, end)


def activity(*, now: datetime | None = None) -> dict[str, list[dict]]:
    """AI activity for Settings (§3.8, R1.8): `today` (the UTC day), `week`
    (the last 7 days) and `month` (the last 30 days), each a list of groups
    {task, provider_id, provider, provider_deleted, provider_kind, locality,
    privacy, status, reason, n, in_t, out_t}, grouped by provider id (R2.6:
    two providers with the same label stay apart). `provider` is the
    provider's current label (None when no provider was reached, e.g. a
    refusal, or the provider was deleted); `provider_deleted` is true when
    the row names a provider that no longer exists; `reason` is
    the refusal code of a `refused` row (REFUSAL_CODES: busy, cap_reached,
    local_ai_required; or SKIP_CODES: context_truncated, a provider skipped
    by the size check, with its label), else None. `privacy` and `locality` are kept per group; ledger()
    groups by them. Rows `started` (in flight) are left out."""
    out: dict[str, list[dict]] = {}
    for name, (low, high) in _windows(_utc(now)).items():
        rows = db._conn().execute(
            "SELECT a.task AS task, a.provider_id AS provider_id, "
            "p.label AS provider, "
            "(a.provider_id IS NOT NULL AND p.id IS NULL) AS provider_deleted, "
            "a.provider_kind AS provider_kind, a.locality AS locality, "
            "a.privacy AS privacy, a.status AS status, "
            "CASE WHEN a.status = 'refused' THEN a.error_code END AS reason, "
            "COUNT(*) AS n, COALESCE(SUM(a.input_tokens), 0) AS in_t, "
            "COALESCE(SUM(a.output_tokens), 0) AS out_t "
            "FROM ai_calls a LEFT JOIN ai_providers p ON p.id = a.provider_id "
            "WHERE a.status <> 'started' AND substr(a.ts, 1, 19) >= ? "
            "AND a.ts < ? "
            "GROUP BY a.task, a.provider_id, p.label, a.provider_kind, "
            "a.locality, a.privacy, a.status, reason "
            "ORDER BY a.task, p.label, a.provider_id, a.status, reason",
            (low, high),
        ).fetchall()
        out[name] = [{**dict(r), "provider_deleted": bool(r["provider_deleted"])}
                     for r in rows]
    return out


def _windows(at: datetime) -> dict[str, tuple[str, str]]:
    """The [low, high) text bounds on `ts` of AI activity's windows: `today`
    (the UTC day of `at`), `week` (the last 7 days) and `month` (the last
    30 days), each ending at the end of that UTC day."""
    start, end = _day_bounds(at)
    return {
        "today": (start, end),
        "week": (_second(at - timedelta(days=7)), end),
        "month": (_second(at - timedelta(days=30)), end),
    }


# R3.5, the privacy ledger: where each try's data went, one ai_calls row
# per try (a retry, a fallback or a skip before a send are more rows of the
# same request), keyed by (privacy, locality, attempted). `attempted` is
# status <> 'refused': a try handed to a provider (ok, any failure such as
# a timeout or no_budget, or still `started`; part of it may have arrived,
# a prudent overcount). A `refused` row sent nothing. It is either
# - a row of locality 'none': a run refused (record_refusal) or a provider
#   skipped by the size check (record_skip), written refused; or
# - a reserved try (locality local, private or hosted) that ai/transport.py
#   refused before any byte of the request (ai.adapters.CODES `refused` and
#   `peer_mismatch`: the endpoint checks before connecting, the pinned
#   origin, the connected peer checked before TLS): the "stopped at the
#   connection check" sentences, one per destination (review of R3.8a).
# Fixed sentences only.
LEDGER_LABELS = MappingProxyType({
    ("personal", "local", True): "Household data → local AI you confirmed",
    ("personal", "local", False): ("Household data → local AI you confirmed: stopped "
                                   "at the connection check, nothing sent"),
    ("personal", "none", False): "Household data → nothing sent (refused or skipped)",
    ("generic", "local", True): "General request → local AI you confirmed",
    ("generic", "local", False): ("General request → local AI you confirmed: stopped "
                                  "at the connection check, nothing sent"),
    ("generic", "private", True): "General request → your network (not confirmed as local)",
    ("generic", "private", False): ("General request → your network (not confirmed as "
                                    "local): stopped at the connection check, nothing "
                                    "sent"),
    ("generic", "hosted", True): "General request → internet",
    ("generic", "hosted", False): ("General request → internet: stopped at the "
                                   "connection check, nothing sent"),
    ("generic", "none", False): "General request → nothing sent (refused or skipped)",
})
# Any other combination is a record the code never writes (e.g. a
# hand-edited row, or a database without the privacy CHECK): shown, never
# merged into an expected group, its words from fixed vocabularies. They
# are: personal with locality private or hosted, sent or not (the schema's
# CHECK privacy = 'generic' OR locality IN ('local','none') refuses the
# row); and locality 'none' with anything sent (a 'none' row is written
# `refused` by record_refusal / record_skip, and only `started` rows are
# ever closed with another status; reserve writes the provider's stored
# locality, never 'none').
LEDGER_UNEXPECTED = ("Unexpected record: {privacy} data, locality {locality}, "
                     "{attempted}. Please report it.")
_LEDGER_PRIVACY = frozenset({"generic", "personal"})
_LEDGER_LOCALITY = frozenset({"local", "private", "hosted", "none"})


def ledger_label(privacy: object, locality: object, attempted: bool) -> tuple[str, bool]:
    """The ledger's fixed sentence for one group, and whether the group is
    one the code writes (False: an unexpected record, labelled visibly)."""
    label = LEDGER_LABELS.get((privacy, locality, attempted))
    if label is not None:
        return label, True
    return LEDGER_UNEXPECTED.format(
        privacy=privacy if privacy in _LEDGER_PRIVACY else "unknown",
        locality=locality if locality in _LEDGER_LOCALITY else "unknown",
        attempted="sent to a provider" if attempted else "nothing sent"), False


def ledger(*, now: datetime | None = None) -> dict[str, list[dict]]:
    """The privacy ledger for Settings (R3.5): for each window of activity()
    (`today`, `week`, `month`), every ai_calls row (one try) counted once,
    grouped by {privacy, locality, attempted} with its `label`
    (ledger_label), `expected` and `n`. `attempted`: the row is not
    `refused`, so the try was handed to a provider, whatever its outcome; a
    refused row sent nothing (LEDGER_LABELS). Unlike activity(), `started`
    rows are counted (the try may already have arrived) and no provider is joined
    (a deleted provider's rows keep the locality recorded when they were
    written). Unexpected groups come first, then the expected ones in
    LEDGER_LABELS order."""
    order = {key: i for i, key in enumerate(LEDGER_LABELS)}
    out: dict[str, list[dict]] = {}
    for name, (low, high) in _windows(_utc(now)).items():
        rows = db._conn().execute(
            "SELECT privacy, locality, status <> 'refused' AS attempted, "
            "COUNT(*) AS n FROM ai_calls "
            "WHERE substr(ts, 1, 19) >= ? AND ts < ? "
            "GROUP BY privacy, locality, attempted",
            (low, high),
        ).fetchall()
        groups = []
        for r in rows:
            attempted = bool(r["attempted"])
            label, expected = ledger_label(r["privacy"], r["locality"], attempted)
            groups.append({"privacy": r["privacy"], "locality": r["locality"],
                           "attempted": attempted, "label": label,
                           "expected": expected, "n": r["n"]})
        groups.sort(key=lambda g: (
            g["expected"],
            order.get((g["privacy"], g["locality"], g["attempted"]), -1),
            str(g["privacy"]), str(g["locality"]), g["attempted"]))
        out[name] = groups
    return out
