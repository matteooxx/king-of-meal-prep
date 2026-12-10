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
    in_transaction() -> bool     the calling thread is inside a db transaction
    close_stale(now=None) -> int  open rows older than STALE_AFTER_S -> error
    prune(now=None) -> int        rows older than RETENTION_DAYS deleted
    housekeeping(now=None)        close_stale, then prune (at start-up)
    update_provider(id, changes, now=None) -> Provider | None
                                 the Release 1 Settings edit (enabled,
                                 priority, models, caps); bumps updated_at
    activity(now=None) -> dict   AI activity: today / week / month groups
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

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Mapping, Sequence

import db  # §3.3 import fence: only ai/personal.py and ai/store.py import db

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
    "provider_attempts_today",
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
_PROVIDER_COLUMNS = (
    "id, kind, label, base_url, address_class, "
    "model_fast, model_quality, model_vision, enabled, priority, "
    "local_confirmed_at, local_confirmed_url, boundary_violation_at, "
    "daily_cap_fast, daily_cap_quality, daily_cap_vision, updated_at"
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
    )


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

# Release 1 Settings (R1.8): what PATCH /api/ai/providers/<id> may change.
EDITABLE = ("enabled", "priority", "models", "daily_caps")
MAX_PRIORITY = 1000
MAX_DAILY_CAP = 1_000_000
# A model id as stored for any kind: visible ASCII without spaces, quotes,
# '#', '$', '?', '&' or a backslash; '/' and ':' allowed (an
# OpenAI-compatible server's "org/model:tag"). Each adapter may be stricter
# (Gemini: _gemini.valid_model), checked here at save time.
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}\Z")


class InvalidChange(ValueError):
    """update_provider refused a change: `field` names it and `message` is
    a fixed sentence (the submitted value is never echoed)."""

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


def update_provider(provider_id: int, changes: Mapping[str, object], *,
                    now: datetime | None = None) -> Provider | None:
    """Apply the Release 1 Settings edit to provider `provider_id` and
    return it, or None when there is no such provider. `changes` may hold
    only EDITABLE keys: `enabled` (a bool), `priority` (an int
    1..MAX_PRIORITY), `models` and `daily_caps` (role -> value, see
    _role_map; roles not given keep their value). Every accepted change
    sets `updated_at`, which is part of the router breaker's fingerprint:
    a saved change clears `misconfigured` (§3.2). Raises InvalidChange
    (nothing written) for anything else; the key is not here (app.env)."""
    if type(provider_id) is not int:
        raise ValueError("provider_id must be an int")
    if not isinstance(changes, Mapping) or not changes:
        raise InvalidChange("", "Nothing to change.")
    for name in changes:
        if name not in EDITABLE:
            raise InvalidChange(
                "", "Only enabled, priority, models and daily_caps can be changed here.")
    at = _utc(now)
    _require_no_tx()
    with db.tx() as c:
        row = c.execute("SELECT kind FROM ai_providers WHERE id = ?",
                        (provider_id,)).fetchone()
        if row is None:
            return None
        kind = row["kind"]
        columns: dict[str, object] = {}
        if "enabled" in changes:
            if type(changes["enabled"]) is not bool:
                raise InvalidChange("enabled", "Must be true or false.")
            columns["enabled"] = 1 if changes["enabled"] else 0
        if "priority" in changes:
            value = changes["priority"]
            if type(value) is not int or not 1 <= value <= MAX_PRIORITY:
                raise InvalidChange(
                    "priority", f"Must be a whole number from 1 to {MAX_PRIORITY}.")
            columns["priority"] = value
        if "models" in changes:
            for role, value in _role_map(kind, "models", changes["models"]).items():
                columns[_MODEL_COLUMNS[role]] = value
        if "daily_caps" in changes:
            for role, value in _role_map(kind, "daily_caps",
                                         changes["daily_caps"]).items():
                columns[_CAP_COLUMNS[role]] = value
        columns["updated_at"] = _stamp(_after(
            at, c.execute("SELECT updated_at FROM ai_providers WHERE id = ?",
                          (provider_id,)).fetchone()["updated_at"]))
        assignments = ", ".join(f"{name} = ?" for name in columns)
        c.execute(f"UPDATE ai_providers SET {assignments} WHERE id = ?",
                  (*columns.values(), provider_id))
        updated = _stored_provider(c, provider_id)
    log.info("ai provider %s settings changed (%s)", provider_id,
             ", ".join(sorted(changes)))
    return updated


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
    {task, provider, provider_kind, locality, privacy, status, reason, n,
    in_t, out_t}. `provider` is the provider's label (None when no provider
    was reached, e.g. a refusal, or the provider was deleted); `reason` is
    the refusal code (busy, cap_reached, local_ai_required) of a `refused`
    row, else None. `privacy` and `locality` are kept so the Release 3
    ledger can group by them. Rows `started` (in flight) are left out."""
    at = _utc(now)
    start, end = _day_bounds(at)
    windows = {
        "today": (start, end),
        "week": (_second(at - timedelta(days=7)), end),
        "month": (_second(at - timedelta(days=30)), end),
    }
    out: dict[str, list[dict]] = {}
    for name, (low, high) in windows.items():
        rows = db._conn().execute(
            "SELECT a.task AS task, p.label AS provider, "
            "a.provider_kind AS provider_kind, a.locality AS locality, "
            "a.privacy AS privacy, a.status AS status, "
            "CASE WHEN a.status = 'refused' THEN a.error_code END AS reason, "
            "COUNT(*) AS n, COALESCE(SUM(a.input_tokens), 0) AS in_t, "
            "COALESCE(SUM(a.output_tokens), 0) AS out_t "
            "FROM ai_calls a LEFT JOIN ai_providers p ON p.id = a.provider_id "
            "WHERE a.status <> 'started' AND substr(a.ts, 1, 19) >= ? "
            "AND a.ts < ? "
            "GROUP BY a.task, p.label, a.provider_kind, a.locality, a.privacy, "
            "a.status, reason "
            "ORDER BY a.task, p.label, a.status, reason",
            (low, high),
        ).fetchall()
        out[name] = [dict(r) for r in rows]
    return out
