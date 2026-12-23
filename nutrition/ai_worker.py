"""The AI nutrition worker (4.2.0, Task 4): when the fill pass runs.

    mark_pending(rid, *, force=False)   a save asks for a pass
    kick(rid=None)                      wake the worker; with a rid, that
                                        recipe first, hosted allowed once
    run_once() -> str | None            one recipe, synchronously
    start() / stop()                    the daemon thread (gunicorn.conf.py)
    is_due(attempts, attempted_at, now), backoff_seconds(attempts)
    attempts_of(value) -> int           a stored attempt count as the worker
                                        reads it (the recipe page, Task 5)
    reset()                             drop the in-memory requests (tests)

A recipe waits for a pass while recipes.nutrition_ai_pending_at is set
(every save sets it; the schema 10 migration set it on every recipe not
archived: the one-off backfill). run_once() processes at most one recipe:

1. a kicked recipe (first in, first out): the pass after a save. It may
   use a hosted provider, a permission held in memory and consumed by
   that one pass. It runs only when ai.available("ingredient_normalize")
   is ready; otherwise it is dropped from the front (it stays pending in
   the database for step 2) and nothing is counted. If ai.available
   raises, the recipe goes back to the front and the exception reaches
   the loop (which waits RETRY_WAIT_S). A kicked recipe with no pending
   marker (the save's mark_pending failed) is marked before its pass;
2. else, only when the task is ready on a private provider
   (ai.available(..., allow_hosted=False)): the first DUE recipe that is
   pending and not archived, in the order (nutrition_ai_attempts,
   nutrition_ai_pending_at, id), with allow_hosted=False. Backfill and
   retries never use a hosted provider, and with no private provider no
   recipe is touched and no attempt is counted.

DUE: no attempt yet (attempts 0, or attempted_at missing, not a time, or
ahead of the clock), or at least backoff_seconds(attempts) since the last
one: 60 s x 2^(attempts-1), at most 6 h. The exponent is capped before any
arithmetic: attempts and the timestamps are database values and may hold
anything (the boundary canary seeds a huge number and text).

A force (mark_pending(rid, force=True), Recalculate in Task 5) is also
held in memory and consumed by the recipe's next pass. A pass that raises
is caught: its exception type is logged (never its text: it may hold
recipe content), a failed attempt is recorded ('unavailable', through
ai_fill.record_failed_attempt) so the back-off applies, and run_once
returns "pending".

The thread (start()) loops on run_once(): after "done" or "nothing_to_do"
it goes on at once; after "pending" or "stale" it waits RETRY_WAIT_S, and
with nothing to do IDLE_WAIT_S, or less when kick() wakes it. It is
started only by the gunicorn worker hook (gunicorn.conf.py), never on
import: the unit tests and scripts/smoke-api.py drive run_once() and leave
no thread behind.
"""
from __future__ import annotations

import logging
import math
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

import ai
import db
from nutrition import ai_fill
from nutrition import resolve

log = logging.getLogger("king-of-meal-prep.nutrition.ai_worker")

THREAD_NAME = "kmp-ai-nutrition"
IDLE_WAIT_S = 300          # nothing to do now
RETRY_WAIT_S = 60          # after a pass that ended "pending" or "stale"
BACKOFF_BASE_S = 60        # the first retry after a failed attempt
BACKOFF_CAP_S = 6 * 3600   # the longest wait between attempts
# 2^9 x 60 s is past the cap: no larger exponent is ever computed.
_MAX_EXPONENT = math.ceil(math.log2(BACKOFF_CAP_S / BACKOFF_BASE_S))
TASK = "ingredient_normalize"  # both nutrition tasks have the same role

_lock = threading.Lock()
# Kicked recipes, first in first out. Being here is the permission to use
# a hosted provider: popping a recipe consumes it.
_front: deque[int] = deque()
_force: set[int] = set()       # recipes whose next pass sends every line
_wake = threading.Event()
_stop = threading.Event()
_thread: threading.Thread | None = None


def _clock() -> datetime:
    """Now, aware, in UTC (tests replace it)."""
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- back-off


def _attempts(value: Any) -> int:
    """The stored attempt count as an int; anything else counts as 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number):
        return _MAX_EXPONENT + 1 if number > 0 else 0
    return int(min(number, _MAX_EXPONENT + 1))


def attempts_of(value: Any) -> int:
    """The stored nutrition_ai_attempts as the worker reads it: an int as
    it is; a bool, a value that is not a number, NaN or -inf as 0; another
    number cut to an int, +inf or a huge float as one past the last
    back-off step. Never raises."""
    return _attempts(value)


def backoff_seconds(attempts: Any) -> int:
    """60 s x 2^(attempts-1), at most 6 h; 0 when there was no attempt."""
    n = _attempts(attempts)
    if n <= 0:
        return 0
    exponent = min(n - 1, _MAX_EXPONENT)
    return min(BACKOFF_BASE_S * 2 ** exponent, BACKOFF_CAP_S)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def is_due(attempts: Any, attempted_at: Any, now: datetime) -> bool:
    """Whether a pending recipe may be tried at `now` (module docstring)."""
    wait = backoff_seconds(attempts)
    if wait == 0:
        return True
    last = _parse_time(attempted_at)
    if last is None:
        return True
    try:
        elapsed = (now - last).total_seconds()
    except OverflowError:
        return True
    return elapsed < 0 or elapsed >= wait


# ---------------------------------------------------------------- requests


def mark_pending(rid: int, *, force: bool = False) -> None:
    """Recipe `rid` waits for a pass: a new pending marker, attempts 0, no
    last attempt, no error (one short transaction). `force`: its next
    pass sends every eligible line (remembered in memory, consumed by that
    pass). A missing recipe: nothing happens, nothing is remembered."""
    with db.tx() as c:
        changed = c.execute(
            "UPDATE recipes SET nutrition_ai_pending_at = ?, "
            "nutrition_ai_attempts = 0, nutrition_ai_attempted_at = NULL, "
            "nutrition_ai_error = NULL WHERE id = ?",
            (_clock().isoformat(), rid),
        ).rowcount
    if changed and force:
        with _lock:
            _force.add(rid)


def kick(rid: int | None = None) -> None:
    """Never blocks, never raises. With `rid`: that recipe goes to the
    front and its next pass may use a hosted provider. Wakes the thread
    when it runs; otherwise the request is only recorded."""
    try:
        if rid is not None:
            with _lock:
                if rid not in _front:
                    _front.append(rid)
        _wake.set()
    except Exception as exc:  # a save must never fail here
        log.error("ai nutrition: kick failed (%s)", type(exc).__name__)


def reset() -> None:
    """Forget every kick, hosted permission and force held in memory (the
    database keeps what is pending). For tests; the app never needs it."""
    with _lock:
        _front.clear()
        _force.clear()
    _wake.clear()
    _stop.clear()


# ---------------------------------------------------------------- one pass


def _ready(*, allow_hosted: bool) -> bool:
    return ai.available(TASK, allow_hosted=allow_hosted).state == "ready"


def _put_back(rid: int) -> None:
    """A kicked recipe taken from the front whose pass did not start goes
    back where it was, with its permission."""
    with _lock:
        if rid not in _front:
            _front.appendleft(rid)


def _next_kicked() -> int | None:
    """The first kicked recipe whose pass can run, its permission taken;
    kicked recipes that cannot run now are dropped from the front."""
    while True:
        with _lock:
            if not _front:
                return None
            rid = _front.popleft()
        try:
            ready = _ready(allow_hosted=True)
        except Exception:
            # ai.available failed: the kick (its hosted permission) is not
            # lost; it goes back to the front and the loop waits.
            _put_back(rid)
            raise
        if ready:
            return rid


def _next_due() -> int | None:
    """The first due recipe of the normal loop (module docstring, step 2)."""
    if not _ready(allow_hosted=False):
        return None
    now = _clock()
    rows = db._conn().execute(
        "SELECT id, nutrition_ai_attempts, nutrition_ai_attempted_at FROM recipes "
        "WHERE nutrition_ai_pending_at IS NOT NULL AND archived_at IS NULL "
        "ORDER BY nutrition_ai_attempts, nutrition_ai_pending_at, id"
    ).fetchall()
    for row in rows:
        if is_due(row["nutrition_ai_attempts"], row["nutrition_ai_attempted_at"], now):
            return int(row["id"])
    return None


def run_once() -> str | None:
    """Process at most one recipe and return fill_recipe's result, or None
    when there is nothing to do now (module docstring)."""
    allow_hosted = True
    rid = _next_kicked()
    if rid is None:
        allow_hosted = False
        rid = _next_due()
        if rid is None:
            return None
    else:
        try:
            unmarked = db._conn().execute(
                "SELECT 1 FROM recipes WHERE id = ? AND nutrition_ai_pending_at IS NULL",
                (rid,),
            ).fetchone()
            if unmarked:
                # The save's mark_pending failed (app._nutrition_ai_after_save):
                # mark it now, so a pass that ends "pending" is counted on a
                # pending recipe and retried by the normal loop.
                mark_pending(rid)
        except Exception:
            # Still not marked: the kick is not lost (as in _next_kicked).
            _put_back(rid)
            raise
    with _lock:
        force = rid in _force
        _force.discard(rid)
    row = db._conn().execute(
        "SELECT nutrition_ai_pending_at FROM recipes WHERE id = ?", (rid,)
    ).fetchone()
    marker = row["nutrition_ai_pending_at"] if row else None
    try:
        return ai_fill.fill_recipe(rid, allow_hosted=allow_hosted, force=force)
    except Exception as exc:
        log.error("ai nutrition: a pass failed (%s)", type(exc).__name__)
    try:
        ai_fill.record_failed_attempt(rid, ai_fill.ERROR_UNAVAILABLE, marker,
                                      now=_clock().isoformat())
    except Exception as exc:
        log.error("ai nutrition: the failed pass was not recorded (%s)",
                  type(exc).__name__)
    return ai_fill.PENDING


# ---------------------------------------------------------------- the thread


def _loop() -> None:
    try:
        while not _stop.is_set():
            _wake.clear()
            try:
                result = run_once()
            except Exception as exc:  # run_once catches its passes; be safe
                log.error("ai nutrition: the worker loop failed (%s)",
                          type(exc).__name__)
                result = ai_fill.PENDING
            if result in (ai_fill.DONE, ai_fill.NOTHING_TO_DO):
                continue
            _wake.wait(IDLE_WAIT_S if result is None else RETRY_WAIT_S)
    finally:
        db.close_thread_conn()
        resolve.close_thread_conn()


def start() -> None:
    """Start the daemon thread once (idempotent)."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, name=THREAD_NAME, daemon=True)
        _thread.start()
    log.info("ai nutrition: worker started")


def stop(timeout: float = 5.0) -> None:
    """Ask the thread to end and wait up to `timeout` s for it (a pass in
    flight finishes first: the thread is a daemon either way)."""
    global _thread
    with _lock:
        thread = _thread
    _stop.set()
    _wake.set()
    if thread is not None:
        thread.join(timeout)
        if not thread.is_alive():
            with _lock:
                if _thread is thread:
                    _thread = None
