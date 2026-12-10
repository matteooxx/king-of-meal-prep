"""The router: eligibility, order, breaker, deadlines, concurrency (final
plan §3.1, §3.2, §3.4, §3.7; Release 1 step 6).

    Router(...).run(task, inputs) -> AIResult       blocking, deadline-bound
    Router(...).available(task) -> Availability     no network I/O
    Router(...).reset_breaker(provider_id)          a manual Test passed
    Router(...).test_provider(provider_id, key=None) the manual Test (§3.2)
    Router(...).provider_state(provider)            breaker view for Settings
    default_router()                                what `ai.run` uses

A run, in order:
1. Refuse (RuntimeError, before anything else) inside a db transaction
   (§3.4): a model call must never hold cook or undo.
2. Look up the task and check the inputs (InputError: a caller bug).
3. Personal task: refused as `local_ai_required` with a `refused` row and
   no provider consulted. Until Release 3 adds `boundary.verify_local()`
   no endpoint can be verified local for an attempt (§3.3, point 2), so no
   personal prompt is ever built or sent.
4. Candidates, in the owner's priority order (§3.2): enabled, an adapter
   for the kind (Release 1: `gemini` only), a key when the kind needs one,
   a model for the task's role, no boundary violation. None: the run ends
   `not_configured` without a row (AI is off; nothing to show).
5. Take one of MAX_IN_FLIGHT process-wide slots (Decision 12). An
   interactive task waits at most BUSY_WAIT_S in all for slots and then
   ends `busy` (a `refused` row); a background task waits within its total
   budget. The total budget (task.total_timeout_s, at most 90 s) runs from
   the start of the run, so every wait counts inside it.
6. For each candidate: the breaker must admit it; take the provider's slot
   (1 for a private provider, 2 for a hosted one); then reserve the
   attempt's write-ahead row (store.reserve, after the slots, so a row is
   never `started` while its run waits in a queue); then send with the
   attempt budget min(task.attempt_timeout_s, what is left of the total)
   and the provider's connect timeout (2 s private, 5 s hosted); parse
   with the adapter; validate, project and check with the task.
7. A reply that is invalid output (schema, check, or the adapter's
   max_tokens / empty_reply / unexpected_finish) gets one retry on the
   same provider (Decision 16), then the next provider. Any other failure
   (`blocked` included) moves to the next provider at once.
8. The first valid reply is returned as AIResult; its `data` is what the
   task's `accept` returned (validated, projected onto the declared keys,
   checked), never the raw reply.

Rows (§3.6, §3.7). A failed attempt's row stays `started` (still counting)
until the next attempt's reservation settles it in the same transaction
(store.reserve(settle=...)), or until the run ends: a run admitted under a
task's `daily_cap` keeps its counting row while it falls back, so a new run
can never take its slot in between. Every reserved row is finished on every
path (try/finally), an unexpected exception included (`error`,
`internal_error`). Reservation errors: CapReached(task_cap) ends the run as
`cap_reached`; CapReached(provider_cap) moves to the next provider;
ProviderMismatch, a vanished provider (store.ProviderGone) or the privacy
CHECK skip that provider and nothing is sent; a locked database ends the
run (`busy` if nothing was sent yet, else `all_failed`); any other
database error is a bug (all_failed, below).

Budget (§3.4, Decision 11). The total runs from the start of the run and
covers the slot waits, each reservation and each send. A reservation can
wait up to RESERVE_WAIT_S for SQLite's write lock (the busy timeout of
db.py), so one starts only with at least RESERVE_WAIT_S + MIN_ATTEMPT_S
left; what is left is computed again after it, and with less than
MIN_ATTEMPT_S the reserved row is finished as `timeout` / `no_budget` and
nothing is sent. A send is bounded by what is left (the transport's
watchdog; a slow name lookup is the transport's documented exception).
So every reservation and send ends by the deadline, and the worst case of
a run is the deadline plus ONE row write, which waits at most
RESERVE_WAIT_S (5 s) and only while another writer holds the lock. The
writes that can follow the deadline, of which a run makes exactly one:
- the `ok` finish of a reply that arrived (synchronous, before the result
  is returned; if it fails the answer stands and the row closes as stale);
- otherwise the finish of the last failed row (store.finish_outcome);
- or, for a run ending `busy` / `cap_reached`, the refusal row, which
  settles the last failed row in the same transaction
  (store.record_refusal(settle=...)); if that write fails, the failed row
  is left to stale closing rather than written a second time.
Refusals decided before the first attempt are likewise the run's one
write: `local_ai_required` at once; a busy global slot when the wait for
it ends (an interactive run's within BUSY_WAIT_S, a background run's by the
deadline at the latest). `not_configured` writes nothing.

Breaker (§3.2, C6 / Decision 6), lazy and in memory, per provider, one per
process (each Gunicorn worker keeps its own): the classes of
`ai.adapters.CODES`. `connect`: open CONNECT_OPEN_S. `failure`: open
FAILURE_OPEN_S after FAILURE_THRESHOLD in a row. When the open time is over
the next call is the single probe (half-open); its success closes the
breaker, its failure opens it again. `misconfigured`: open until the
provider's settings change or a manual Test passes (reset_breaker).
"Settings change" is a change of the provider's fingerprint: kind, base
URL, address class, models, the row's `updated_at`, and a digest of its key
(kept in memory only). An answer that is unusable but proper (invalid
output, `blocked`) proves the provider alive: it closes the breaker and
resets the count, like a success.

Errors (§3.4, Decision 14): only AIUnavailable with a fixed reason and one
fixed sentence written here (after the caller-bug checks of steps 1-2, an
unexpected exception is logged by class name and becomes `all_failed`,
raised after the except block so it carries no __context__ or __cause__);
provider codes are logged and stored, never returned; no provider or
exception text is ever logged, stored or raised.

Keys (owner decision on R1.6: injection). A Router takes `keys`, a
callable Provider -> key or None. The default router asks the source set
by `configure(key_source=...)`, which app.py calls at start-up with its
settings reader (so `ai/` never imports `settings`); until then the source
returns None and `ai.run` answers `not_configured`. The key is stripped; a
key that is blank once stripped is no key. A source that raises is treated
as "no key" for that provider (so `not_configured` if no other provider
qualifies); only the provider id is logged, never the exception or its
text.

Import fence (§3.3): this module imports no household module (`db`, `app`,
`settings`, ...); the db is reached only through `ai.store`.

Manual Test (§3.2, R1.8). `test_provider(id, key=None)` sends the
adapter's probe (Gemini: countTokens for each distinct model the provider
has, a fixed text) through the same transport rules (`trust_env=False`, no
redirects, bounded body, timeouts; TEST_TOTAL_S for the whole Test). It is
not a task run: no `ai_calls` row, no slot, no cap, and the breaker is
bypassed (the Test is how the owner checks a provider the breaker holds
open). `key` None tests the saved key; a key typed in the wizard can be
given instead (Release 1 keeps `/api/settings/test/gemini`, §3.8). A pass
with the saved key resets the provider's breaker (clears `misconfigured`).
The outcome is a TestOutcome with a fixed code (an `ai.adapters.CODES` key
or one of TEST_CODES) and the HTTP status number; nothing from the reply
or an exception is kept. A failing key source is logged at most once per
provider per KEY_WARNING_INTERVAL_S, and again at once after it recovered
(a polled status route must not flood the log). The one
import from outside `ai/` is `errors.UserMessage`, the base §3.1 names for
AIUnavailable (a leaf module with no imports and no data).
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping

from errors import UserMessage

from ai import registry as _registry
from ai import store
from ai import transport as _transport
from ai.adapters import HTTPRequest, ProviderError, Reply
from ai.adapters import gemini as _gemini
from ai.registry import PERSONAL, InvalidOutput, Task
from ai.transport import Timeouts

__all__ = [
    "AIResult",
    "AIUnavailable",
    "Adapter",
    "Availability",
    "BUSY_WAIT_S",
    "Breaker",
    "CONNECT_OPEN_S",
    "CONNECT_TIMEOUT_S",
    "DEFAULT_ADAPTERS",
    "FAILURE_OPEN_S",
    "FAILURE_THRESHOLD",
    "MAX_IN_FLIGHT",
    "MIN_ATTEMPT_S",
    "PER_PROVIDER_IN_FLIGHT",
    "REASONS",
    "RESERVE_WAIT_S",
    "KEY_WARNING_INTERVAL_S",
    "RETRIES_ON_INVALID_OUTPUT",
    "Router",
    "TEST_CODES",
    "TEST_TOTAL_S",
    "TestOutcome",
    "available",
    "configure",
    "default_router",
    "run",
]

log = logging.getLogger("king-of-meal-prep.ai.router")

# Decision 12: calls in flight in the process; per provider by class.
MAX_IN_FLIGHT = 3
PER_PROVIDER_IN_FLIGHT = MappingProxyType({"private": 1, "hosted": 2})
# Decision 12: an interactive task gives up as `busy` after this long.
BUSY_WAIT_S = 2.0
# §3.2: connect timeout by address class.
CONNECT_TIMEOUT_S = MappingProxyType({"private": 2.0, "hosted": 5.0})
# §3.2, Decision 6: the breaker.
CONNECT_OPEN_S = 60.0
FAILURE_OPEN_S = 300.0
FAILURE_THRESHOLD = 3
# A failing key source is logged once per provider per this interval.
KEY_WARNING_INTERVAL_S = 300.0
# The manual Test: the whole Test (every probe) within this many seconds.
TEST_TOTAL_S = 15.0
# test_provider outcomes besides "ok" and the ai.adapters.CODES keys.
TEST_CODES = frozenset({"not_found", "unsupported", "no_key", "no_model",
                        "internal_error"})
# Decision 16: one retry on the same provider after invalid output.
RETRIES_ON_INVALID_OUTPUT = 1
# An attempt needs at least MIN_ATTEMPT_S of the total budget to start.
# RESERVE_WAIT_S: the longest a reservation (or any single row write) can
# wait for SQLite's write lock: the connection's busy timeout (PRAGMA
# busy_timeout = 5000 in db.py). A reservation starts only with
# RESERVE_WAIT_S + MIN_ATTEMPT_S left. Both live in ai.registry, which
# refuses a task whose total is below their sum.
MIN_ATTEMPT_S = _registry.MIN_ATTEMPT_S
RESERVE_WAIT_S = _registry.RESERVE_WAIT_S

# §3.1: each reason with one fixed sentence written in this codebase.
REASONS: Mapping[str, str] = MappingProxyType({
    "not_configured": "AI is not set up. Set it up in Settings → AI providers.",
    "local_ai_required": "This needs a local AI server confirmed in Settings, "
                         "and none is available.",
    "local_ai_offline": "The local AI server cannot be reached right now. "
                        "Try again later.",
    "all_failed": "The AI provider could not answer right now. Try again later.",
    "invalid_output": "The AI reply could not be used. Try again.",
    "cap_reached": "Today's AI limit for this feature has been reached. "
                   "Try again tomorrow.",
    "busy": "AI is busy with other requests. Try again in a moment.",
})

_INTERNAL_ERROR = "internal_error"
_NO_BUDGET = "no_budget"
_INVALID_OUTPUT = "invalid_output"


# ------------------------------------------------------------ public types


class AIUnavailable(UserMessage, RuntimeError):
    """The task could not be answered. `reason` is a key of REASONS and
    `message` its fixed sentence; neither carries provider text."""

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:  # programming error
            raise ValueError(f"unknown AIUnavailable reason {reason!r}")
        self.reason = reason
        super().__init__(REASONS[reason])


@dataclass(frozen=True)
class AIResult:
    """A valid answer (§3.1, §3.4). `data` conforms to the task's schema
    and holds only its declared keys; the rest is provenance."""

    data: Any = field(repr=False)
    task: str
    privacy: str
    provider_label: str
    provider_kind: str
    locality: str
    model: str
    run_id: str
    duration_ms: int


@dataclass(frozen=True)
class Availability:
    """`ai.available(task)` (§3.4): `state` is 'ready', 'offline' or 'off';
    `reason` a key of REASONS when not ready; `provider_label` the first
    provider that would be tried when ready (the "Sent to:" line)."""

    state: str
    reason: str | None = None
    provider_label: str | None = None


@dataclass(frozen=True)
class TestOutcome:
    """The manual Test's result: `code` is "ok", an ai.adapters.CODES key
    or one of TEST_CODES; `http_status` the HTTP status number when a reply
    had one. Fixed values only: never provider or exception text."""

    code: str
    http_status: int | None = None

    @property
    def ok(self) -> bool:
        return self.code == "ok"


@dataclass(frozen=True)
class Adapter:
    """How the router drives one provider kind: the adapter's pure request
    builder and reply parser (ai/adapters), its error refiner for the
    transport, and its manual-Test probe (builder and parser)."""

    kind: str
    needs_key: bool
    # (task, checked inputs, model, key, base_url) -> HTTPRequest
    build: Callable[[Task, Mapping[str, Any], str, str | None, str | None], HTTPRequest]
    parse: Callable[[Any], Reply]
    refine: Callable[[int, Any], str | None] | None = None
    # (model, key, base_url) -> HTTPRequest; None: the kind has no Test
    probe: Callable[[str, str | None, str | None], HTTPRequest] | None = None
    parse_probe: Callable[[Any], None] | None = None


def _gemini_build(task: Task, inputs: Mapping[str, Any], model: str,
                  key: str | None, base_url: str | None) -> HTTPRequest:
    # Gemini has a fixed API base; its row has no base URL (schema 9).
    return _gemini.build_task_request(task, inputs, model=model, key=key)


def _gemini_probe(model: str, key: str | None, base_url: str | None) -> HTTPRequest:
    return _gemini.build_probe_request(model=model, key=key)


GEMINI = Adapter(kind="gemini", needs_key=True, build=_gemini_build,
                 parse=_gemini.parse_response, refine=_gemini.error_code,
                 probe=_gemini_probe, parse_probe=_gemini.parse_probe)
# Release 1: Gemini only; openai_compat arrives in Release 2 (step 2).
DEFAULT_ADAPTERS: Mapping[str, Adapter] = MappingProxyType({"gemini": GEMINI})


KeySource = Callable[[store.Provider], "str | None"]


def _no_key_source(provider: store.Provider) -> None:
    """The key source until `configure()` is called: no key, so every
    provider that needs one is not eligible and runs end `not_configured`."""
    return None


# The default router's key source, set by configure() (owner decision on
# R1.6: injection; app.py calls it at start-up).
_key_source: KeySource = _no_key_source


def _configured_key(provider: store.Provider) -> str | None:
    """What the default router calls: the source configure() last set, so a
    reconfiguration applies to a router that already exists."""
    return _key_source(provider)


# ----------------------------------------------------------------- breaker


@dataclass
class _BreakerState:
    fingerprint: bytes
    failures: int = 0              # consecutive `failure`-class outcomes
    open_until: float | None = None
    misconfigured: bool = False
    probing: bool = False


class Breaker:
    """Per-provider circuit breaker (rules in the module docstring). Lazy:
    the state is computed from the clock when asked; nothing polls."""

    CLOSED = "closed"
    PROBE = "probe"

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[int, _BreakerState] = {}

    def _state(self, provider_id: int, fingerprint: bytes) -> _BreakerState:
        s = self._states.get(provider_id)
        if s is None or s.fingerprint != fingerprint:  # settings changed
            s = _BreakerState(fingerprint)
            self._states[provider_id] = s
        return s

    def admit(self, provider_id: int, fingerprint: bytes) -> str | None:
        """CLOSED: go ahead. PROBE: go ahead as the single half-open probe
        (report with record() or give it back with release()). None: the
        breaker is open (or misconfigured, or another call is probing)."""
        with self._lock:
            s = self._state(provider_id, fingerprint)
            if s.misconfigured:
                return None
            if s.open_until is None:
                return self.CLOSED
            if self._clock() < s.open_until or s.probing:
                return None
            s.probing = True
            return self.PROBE

    def release(self, provider_id: int, fingerprint: bytes) -> None:
        """The probe admitted was not sent: the next call probes."""
        with self._lock:
            self._state(provider_id, fingerprint).probing = False

    def record(self, provider_id: int, fingerprint: bytes,
               breaker_class: str | None) -> None:
        """An attempt's outcome: None (success, or a proper but unusable
        answer) or a breaker class of ai.adapters.CODES."""
        with self._lock:
            s = self._state(provider_id, fingerprint)
            s.probing = False
            if breaker_class is None:
                s.failures = 0
                s.open_until = None
                s.misconfigured = False
            elif breaker_class == "connect":
                s.open_until = self._clock() + CONNECT_OPEN_S
            elif breaker_class == "failure":
                s.failures += 1
                if s.failures >= FAILURE_THRESHOLD:
                    s.open_until = self._clock() + FAILURE_OPEN_S
            elif breaker_class == "misconfigured":
                s.misconfigured = True
            else:  # programming error
                raise ValueError(f"unknown breaker class {breaker_class!r}")

    def peek(self, provider_id: int, fingerprint: bytes) -> str:
        """'closed', 'half_open', 'open' or 'misconfigured'; changes
        nothing but a stale fingerprint."""
        with self._lock:
            s = self._state(provider_id, fingerprint)
            if s.misconfigured:
                return "misconfigured"
            if s.open_until is None:
                return "closed"
            if self._clock() < s.open_until or s.probing:
                return "open"
            return "half_open"

    def reset(self, provider_id: int) -> None:
        """A manual Test passed (§3.2): forget the provider's state."""
        with self._lock:
            self._states.pop(provider_id, None)


# ------------------------------------------------------------------ router


@dataclass(frozen=True)
class _Candidate:
    provider: store.Provider
    adapter: Adapter
    model: str
    key: str | None = field(repr=False)
    fingerprint: bytes = field(repr=False)

    @property
    def id(self) -> int:
        return self.provider.id

    @property
    def private(self) -> bool:
        return self.provider.address_class == "private"


def _fingerprint(p: store.Provider, key: str | None) -> bytes:
    """What "settings changed" means to the breaker. The key enters only
    as part of a digest kept in memory."""
    material = json.dumps(
        [p.kind, p.base_url, p.address_class, dict(p.models), p.updated_at,
         key or ""],
        sort_keys=True, ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(material).digest()


class _Stop(Exception):
    """Ends a run early with an AIUnavailable reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class _Run:
    """The bookkeeping of one run."""

    def __init__(self, task: Task, inputs: dict[str, Any], started: float,
                 busy_wait_s: float) -> None:
        self.task = task
        self.inputs = inputs
        self.run_id = uuid.uuid4().hex
        self.started = started
        # §3.4: the total budget runs from here, so every wait counts in it.
        self.deadline = started + float(task.total_timeout_s)
        # Decision 12: interactive tasks wait BUSY_WAIT_S in all for slots;
        # background tasks wait within their total budget.
        self.busy_until = (started + busy_wait_s) if task.interactive else self.deadline
        self.attempts = 0                       # rows reserved
        self.sent: list[str] = []               # ai_calls status of each sent attempt
        self.pending: store.Outcome | None = None  # failed row not yet finished
        self.skipped_busy = False
        self.skipped_cap = False
        self.skipped_other = False
        self.out_of_budget = False


class Router:
    """See the module docstring. Every collaborator can be replaced for
    tests: `clock` (monotonic seconds), `send` (ai.transport.send's
    signature), `http_transport` (passed to send), `adapters` (kind ->
    Adapter), `keys` (Provider -> key), `registry` (task lookup)."""

    def __init__(
        self,
        *,
        keys: KeySource = _no_key_source,
        clock: Callable[[], float] = time.monotonic,
        send: Callable[..., Any] = _transport.send,
        http_transport: Any = None,
        adapters: Mapping[str, Adapter] = DEFAULT_ADAPTERS,
        registry: _registry.Registry | None = None,
        max_in_flight: int = MAX_IN_FLIGHT,
        per_provider: Mapping[str, int] = PER_PROVIDER_IN_FLIGHT,
        busy_wait_s: float = BUSY_WAIT_S,
    ) -> None:
        self._keys = keys
        self._clock = clock
        self._send = send
        self._http_transport = http_transport
        self._adapters = MappingProxyType(dict(adapters))
        self._get_task = _registry.get if registry is None else registry.get
        self._global = threading.BoundedSemaphore(max_in_flight)
        self._per_provider = MappingProxyType(dict(per_provider))
        self._provider_slots: dict[tuple[int, str], threading.BoundedSemaphore] = {}
        self._slots_lock = threading.Lock()
        self._busy_wait_s = float(busy_wait_s)
        self.breaker = Breaker(clock)
        # provider id -> clock of the last "key source failed" warning
        self._key_warned: dict[int, float] = {}
        self._key_warned_lock = threading.Lock()

    # -- public

    def run(self, task_name: str, inputs: Mapping[str, Any]) -> AIResult:
        if store.in_transaction():
            raise RuntimeError("ai.run must not be called inside a db transaction")
        task = self._get_task(task_name)
        checked = task.check_inputs(inputs)
        run = _Run(task, checked, self._clock(), self._busy_wait_s)
        # From here, caller bugs are behind us: an unexpected exception
        # (a bug in a task check, an adapter, the store) ends the run as
        # all_failed (§3.4: only AIUnavailable). Its row, if any, is
        # finished as error/internal_error; only its class name is logged.
        # KeyboardInterrupt and SystemExit still propagate.
        # The AIUnavailable is raised after the except block, never inside
        # it: no __context__ (nor __cause__) ties it to the exception, whose
        # text may come from the model and whose frames hold the key.
        try:
            return self._run(run)
        except AIUnavailable:
            raise
        except Exception as exc:
            failed = type(exc).__name__
        log.error("ai run %s task %s: internal error (%s)",
                  run.run_id, task.name, failed)
        raise AIUnavailable("all_failed")

    def _run(self, run: _Run) -> AIResult:
        task = run.task
        if task.privacy == PERSONAL:
            # Release 3 adds verify_local(); until then nothing is local.
            self._refuse(run, "local_ai_required")
        candidates = self._candidates(task)
        if not candidates:
            raise AIUnavailable("not_configured")

        if not self._acquire(self._global, run):
            self._refuse(run, "busy")
        if run.deadline - self._clock() < RESERVE_WAIT_S + MIN_ATTEMPT_S:
            # A background task that waited for its slot until too little
            # budget was left for an attempt: it was kept waiting, so `busy`.
            self._global.release()
            self._refuse(run, "busy")
        reason = None
        try:
            return self._try_candidates(run, candidates)
        except _Stop as stop:
            reason = stop.reason
        finally:
            if reason not in store.REFUSAL_CODES:
                self._settle(run)  # a refusal row settles it in its own write
            self._global.release()
        if reason in store.REFUSAL_CODES:
            self._record_refusal(run, reason)
        log.info("ai run %s task %s ended %s", run.run_id, task.name, reason)
        raise AIUnavailable(reason)

    def available(self, task_name: str) -> Availability:
        """From configuration, stored class and breaker only (§3.4)."""
        task = self._get_task(task_name)
        if task.privacy == PERSONAL:
            return Availability("off", "local_ai_required")
        candidates = self._candidates(task)
        if not candidates:
            return Availability("off", "not_configured")
        for c in candidates:
            if self.breaker.peek(c.id, c.fingerprint) in ("closed", "half_open"):
                return Availability("ready", None, c.provider.label)
        return Availability("offline", self._offline_reason(candidates))

    def reset_breaker(self, provider_id: int) -> None:
        self.breaker.reset(provider_id)

    def provider_state(self, p: store.Provider) -> str:
        """What Settings shows for provider `p` in this worker, without
        network I/O: 'disabled', 'unsupported' (no adapter for its kind in
        this release), 'boundary_violation', 'no_key', or the breaker's
        'closed' / 'half_open' / 'open' / 'misconfigured'."""
        if not p.enabled:
            return "disabled"
        adapter = self._adapters.get(p.kind)
        if adapter is None:
            return "unsupported"
        if p.boundary_violation_at is not None:
            return "boundary_violation"
        key = self._key_for(p) if adapter.needs_key else None
        if adapter.needs_key and not key:
            return "no_key"
        return self.breaker.peek(p.id, _fingerprint(p, key))

    def test_provider(self, provider_id: int, *, key: str | None = None) -> TestOutcome:
        """The manual Test of provider `provider_id` (module docstring).
        `key` None: the saved key. Never raises for a provider failure; a
        store error (sqlite3.Error) propagates to the caller."""
        p = store.provider(provider_id)
        if p is None:
            return TestOutcome("not_found")
        adapter = self._adapters.get(p.kind)
        if adapter is None or adapter.probe is None:
            return TestOutcome("unsupported")
        saved = self._key_for(p) if adapter.needs_key else None
        typed = key.strip() if isinstance(key, str) else None
        use = typed or saved
        if adapter.needs_key and not use:
            return TestOutcome("no_key")
        models = []
        for role in ("fast", "quality", "vision"):
            m = p.model(role)
            if m and m not in models:
                models.append(m)
        if not models:
            return TestOutcome("no_model")
        outcome = self._probe(p, adapter, models, use)
        if outcome.ok and (not adapter.needs_key or use == saved):
            # Only a pass of what the router will use clears the breaker.
            self.reset_breaker(p.id)
        log.info("ai provider test %s: %s", p.id, outcome.code)
        return outcome

    def _probe(self, p: store.Provider, adapter: Adapter, models: list[str],
               key: str | None) -> TestOutcome:
        deadline = self._clock() + TEST_TOTAL_S
        connect = CONNECT_TIMEOUT_S[p.address_class]
        try:
            for model in models:
                left = deadline - self._clock()
                if left < MIN_ATTEMPT_S:
                    return TestOutcome("timeout")
                request = adapter.probe(model, key, p.base_url)
                body = self._send(request, privacy=_registry.GENERIC,
                                  timeouts=Timeouts(connect=min(connect, left),
                                                    read=left, total=left),
                                  refine=adapter.refine,
                                  transport=self._http_transport)
                adapter.parse_probe(body)
        except ProviderError as e:
            return TestOutcome(e.code, e.http_status)
        except Exception as exc:  # a bug, or a key the client cannot send
            failed = type(exc).__name__
        else:
            return TestOutcome("ok")
        # Outside the except block: no exception text, no frames with the key.
        log.warning("ai provider test %s: internal error (%s)", p.id, failed)
        return TestOutcome("internal_error")

    # -- candidates and slots

    def _candidates(self, task: Task) -> list[_Candidate]:
        out = []
        for p in store.providers(enabled_only=True):
            adapter = self._adapters.get(p.kind)
            if adapter is None or p.boundary_violation_at is not None:
                continue
            model = p.model(task.role)
            if not model:
                continue
            key = None
            if adapter.needs_key:
                key = self._key_for(p)
                if not key:
                    continue
            out.append(_Candidate(p, adapter, model, key, _fingerprint(p, key)))
        return out

    def _key_for(self, p: store.Provider) -> str | None:
        """The provider's key from the source, stripped; None when there is
        none. app.env values can carry stray spaces or a line end; a key
        that is blank once stripped is no key (not_configured), never a
        request that fails as misconfigured. A source that raises is "no
        key"; it is logged (provider id only, no text) at most once per
        KEY_WARNING_INTERVAL_S per provider, and at once again after the
        source has answered in between."""
        try:
            key = self._keys(p)
        except Exception:  # a broken source is "no key"; no text logged
            self._warn_key_source(p.id)
            return None
        with self._key_warned_lock:
            self._key_warned.pop(p.id, None)  # recovered: a new failure logs
        key = key.strip() if isinstance(key, str) else None
        return key or None

    def _warn_key_source(self, provider_id: int) -> None:
        now = self._clock()
        with self._key_warned_lock:
            last = self._key_warned.get(provider_id)
            if last is not None and now - last < KEY_WARNING_INTERVAL_S:
                return
            self._key_warned[provider_id] = now
        log.warning("ai key source failed for provider %s", provider_id)

    @staticmethod
    def _offline_reason(candidates: list[_Candidate]) -> str:
        return "local_ai_offline" if all(c.private for c in candidates) else "all_failed"

    def _provider_slot(self, c: _Candidate) -> threading.BoundedSemaphore:
        cls = c.provider.address_class
        with self._slots_lock:
            slot = self._provider_slots.get((c.id, cls))
            if slot is None:
                slot = threading.BoundedSemaphore(self._per_provider[cls])
                self._provider_slots[(c.id, cls)] = slot
            return slot

    def _acquire(self, slot: threading.BoundedSemaphore, run: _Run) -> bool:
        """Take `slot`, waiting no longer than the run may (interactive:
        what is left of BUSY_WAIT_S; background: of the total budget)."""
        if slot.acquire(blocking=False):
            return True
        wait = min(run.busy_until, run.deadline) - self._clock()
        if wait <= 0:
            return False
        return slot.acquire(timeout=wait)

    # -- attempts

    def _try_candidates(self, run: _Run, candidates: list[_Candidate]) -> AIResult:
        for c in candidates:
            for _ in range(1 + RETRIES_ON_INVALID_OUTPUT):
                result, status = self._attempt(run, c)
                if result is not None:
                    return result
                if status != _INVALID_OUTPUT:
                    break  # anything but invalid output: next provider
            if run.out_of_budget:
                break
        raise _Stop(self._final_reason(run, candidates))

    def _final_reason(self, run: _Run, candidates: list[_Candidate]) -> str:
        if not run.sent:
            if run.skipped_busy:
                return "busy"
            if run.skipped_cap and not run.skipped_other and not run.out_of_budget:
                return "cap_reached"
            return self._offline_reason(candidates)
        if all(s == _INVALID_OUTPUT for s in run.sent):
            return "invalid_output"
        return self._offline_reason(candidates)

    def _attempt(self, run: _Run, c: _Candidate) -> tuple[AIResult | None, str | None]:
        """One attempt at `c`. Returns (result, None) on success, (None,
        status) after a sent attempt failed, (None, None) when nothing was
        sent. Raises _Stop to end the run."""
        if run.deadline - self._clock() < RESERVE_WAIT_S + MIN_ATTEMPT_S:
            run.out_of_budget = True
            return None, None
        gate = self.breaker.admit(c.id, c.fingerprint)
        if gate is None:
            run.skipped_other = True
            return None, None
        recorded = False
        try:
            slot = self._provider_slot(c)
            if not self._acquire(slot, run):
                run.skipped_busy = True
                return None, None
            try:
                remaining = run.deadline - self._clock()
                if remaining < RESERVE_WAIT_S + MIN_ATTEMPT_S:
                    # Not enough for the reservation's worst wait plus an
                    # attempt: reserve nothing.
                    run.out_of_budget = True
                    return None, None
                try:
                    request = c.adapter.build(run.task, run.inputs, c.model, c.key,
                                              c.provider.base_url)
                except ProviderError as e:  # a key or model id that cannot be valid
                    self.breaker.record(c.id, c.fingerprint, e.breaker)
                    recorded = True
                    run.skipped_other = True
                    log.warning("ai run %s: provider %s not usable (%s)",
                                run.run_id, c.id, e.code)
                    return None, None
                reserving = self._clock()
                call_id = self._reserve(run, c)
                if call_id is None:
                    return None, None
                # The reservation may have waited for SQLite's write lock (up
                # to its busy timeout): the attempt gets only what is left.
                remaining = run.deadline - self._clock()
                if remaining < MIN_ATTEMPT_S:
                    run.pending = store.Outcome(
                        call_id, "timeout", error_code=_NO_BUDGET,
                        duration_ms=_ms(self._clock() - reserving))
                    run.out_of_budget = True
                    log.warning("ai run %s: no budget left after reserving at "
                                "provider %s; nothing sent", run.run_id, c.id)
                    return None, None
                status, recorded_now, result = self._exchange(run, c, call_id, request,
                                                              remaining)
                recorded = recorded_now
                return result, status
            finally:
                slot.release()
        finally:
            if gate == Breaker.PROBE and not recorded:
                self.breaker.release(c.id, c.fingerprint)

    def _reserve(self, run: _Run, c: _Candidate) -> int | None:
        """The attempt's write-ahead row, settling the run's previous failed
        attempt in the same transaction. None: skip this provider."""
        p = c.provider
        try:
            call_id = store.reserve(
                run_id=run.run_id,
                attempt=run.attempts + 1,
                task=run.task.name,
                role=run.task.role,
                privacy=run.task.privacy,
                provider_id=p.id,
                provider_kind=p.kind,
                base_url=p.base_url,
                locality=p.locality,
                model=c.model,
                task_cap=run.task.daily_cap,
                settle=run.pending,
            )
        except store.CapReached as e:
            if e.reason == store.CapReached.TASK:
                raise _Stop("cap_reached") from None
            run.skipped_cap = True
            return None
        except store.ProviderMismatch as e:
            log.warning("ai run %s: provider %s skipped (%s changed)",
                        run.run_id, p.id, e.field)
            run.skipped_other = True
            return None
        except store.ProviderGone:
            log.warning("ai run %s: provider %s no longer exists", run.run_id, p.id)
            run.skipped_other = True
            return None
        except sqlite3.IntegrityError:
            log.error("ai run %s: provider %s refused by the privacy CHECK",
                      run.run_id, p.id)
            run.skipped_other = True
            return None
        except sqlite3.OperationalError as e:
            if not _is_lock_error(e):
                raise  # anything else is a bug: Router.run's wrap (all_failed)
            log.warning("ai run %s: database locked; run ended", run.run_id)
            raise _Stop("all_failed" if run.sent else "busy") from None
        run.attempts += 1
        run.pending = None  # settled in that transaction
        return call_id

    def _exchange(self, run: _Run, c: _Candidate, call_id: int,
                  request: HTTPRequest, remaining: float
                  ) -> tuple[str | None, bool, AIResult | None]:
        """Send, parse, accept. Returns (status, breaker recorded, result).
        The row `call_id` is finished here when ok, else left to the run
        as `pending` (finished by the next reservation or the run's end)."""
        task = run.task
        began = self._clock()
        attempt_s = min(float(task.attempt_timeout_s), remaining)
        timeouts = Timeouts.for_attempt(
            attempt_s, connect_s=CONNECT_TIMEOUT_S[c.provider.address_class])
        reply: Reply | None = None
        try:
            body = self._send(request, privacy=task.privacy, timeouts=timeouts,
                              refine=c.adapter.refine,
                              transport=self._http_transport)
            reply = c.adapter.parse(body)
            data = task.parse(reply.text, run.inputs)
        except ProviderError as e:
            if reply is None:  # the adapter refused a reply that arrived
                in_t, out_t = e.input_tokens, e.output_tokens
            else:
                in_t, out_t = reply.input_tokens, reply.output_tokens
            self._failed(run, c, call_id, began, e.status, e.code, in_t, out_t)
            self.breaker.record(c.id, c.fingerprint, e.breaker)
            return e.status, True, None
        except InvalidOutput as e:
            code = ("check_" if isinstance(e, _registry.CheckFailed) else "schema_") + e.reason
            # An adapter's parse may raise it too (no Reply yet: no tokens).
            self._failed(run, c, call_id, began, _INVALID_OUTPUT, code,
                         None if reply is None else reply.input_tokens,
                         None if reply is None else reply.output_tokens)
            self.breaker.record(c.id, c.fingerprint, None)  # it answered
            return _INVALID_OUTPUT, True, None
        except BaseException:
            # A bug or an interrupt: the row is still finished (by _settle).
            self._failed(run, c, call_id, began, "error", _INTERNAL_ERROR,
                         None if reply is None else reply.input_tokens,
                         None if reply is None else reply.output_tokens)
            log.error("ai run %s: attempt at provider %s raised", run.run_id, c.id)
            raise
        now = self._clock()
        self.breaker.record(c.id, c.fingerprint, None)
        try:
            store.finish(call_id, "ok", input_tokens=reply.input_tokens,
                         output_tokens=reply.output_tokens,
                         duration_ms=_ms(now - began))
        except Exception:  # the answer stands; the row closes as stale
            log.warning("ai run %s: row %s could not be finished", run.run_id, call_id)
        return "ok", True, AIResult(
            data=data,
            task=task.name,
            privacy=task.privacy,
            provider_label=c.provider.label,
            provider_kind=c.provider.kind,
            locality=c.provider.locality,
            model=c.model,
            run_id=run.run_id,
            duration_ms=_ms(now - run.started),
        )

    def _failed(self, run: _Run, c: _Candidate, call_id: int, began: float,
                status: str, code: str, input_tokens: int | None,
                output_tokens: int | None) -> None:
        run.sent.append(status)
        run.pending = store.Outcome(
            call_id, status, error_code=code,
            input_tokens=input_tokens, output_tokens=output_tokens,
            duration_ms=_ms(self._clock() - began),
        )
        log.warning("ai run %s: attempt %d at provider %s ended %s (%s)",
                    run.run_id, run.attempts, c.id, status, code)

    # -- end of run

    def _settle(self, run: _Run) -> None:
        """Finish the run's last failed row, whatever happened."""
        pending, run.pending = run.pending, None
        if pending is None:
            return
        try:
            store.finish_outcome(pending)
        except Exception:  # closed as stale later; never mask the run's outcome
            log.warning("ai run %s: row %s could not be finished",
                        run.run_id, pending.call_id)

    def _record_refusal(self, run: _Run, reason: str) -> None:
        """The refusal row, settling the run's last failed row in the same
        write (one wait for SQLite's lock at most)."""
        pending, run.pending = run.pending, None
        try:
            store.record_refusal(run_id=run.run_id, attempt=run.attempts + 1,
                                 task=run.task.name, role=run.task.role,
                                 privacy=run.task.privacy, error_code=reason,
                                 settle=pending)
        except Exception:
            # No second write after the deadline (module docstring, Budget):
            # the failed row, if any, is closed as stale by a later
            # reservation or at start-up.
            log.warning("ai run %s: refusal row not written", run.run_id)

    def _refuse(self, run: _Run, reason: str) -> None:
        self._record_refusal(run, reason)
        log.info("ai run %s task %s refused: %s", run.run_id, run.task.name, reason)
        raise AIUnavailable(reason)


def _is_lock_error(e: sqlite3.OperationalError) -> bool:
    """SQLite's "database is locked" / "database table is locked" /
    SQLITE_BUSY, after its busy timeout: the database is busy, not broken.
    (Only SQLite's own fixed message is read, never logged.)"""
    text = str(e).lower()
    return "locked" in text or "busy" in text


def _ms(seconds: float) -> int:
    return max(0, int(round(seconds * 1000)))


# ------------------------------------------------------------ module level

_default: Router | None = None
_default_lock = threading.Lock()


def default_router() -> Router:
    """The process's router (one breaker and one set of slots per process,
    §3.2: each Gunicorn worker keeps its own). Its keys come from the
    source configure() last set."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Router(keys=_configured_key)
        return _default


def configure(*, key_source: KeySource) -> None:
    """Set where the default router gets provider keys: a callable
    Provider -> key or None (owner decision on R1.6: injection; app.py
    passes its settings reader at start-up, so `ai/` never imports
    `settings`). Takes effect on the next run, also for a default router
    that already exists. The key is used for the request and, as a digest
    in memory, for the breaker's "settings changed"; it is never logged,
    stored or returned."""
    if not callable(key_source):
        raise TypeError("key_source must be callable")
    global _key_source
    with _default_lock:
        _key_source = key_source


def run(task: str, /, **inputs: Any) -> AIResult:
    """Run registered task `task` with its declared inputs (§3.1)."""
    return default_router().run(task, inputs)


def available(task: str) -> Availability:
    """Whether `task` can be tried now, without network I/O (§3.4)."""
    return default_router().available(task)
