"""The router: eligibility, order, breaker, deadlines, concurrency, the
per-attempt address check, the structured-output ladder and the size check
before sending (final plan §3.1, §3.2, §3.3, §3.4, §3.7; Release 1 step 6,
Release 2 steps 3 and 5).

    Router(...).run(task, inputs, allow_hosted=True) -> AIResult  blocking,
                                                    deadline-bound
    Router(...).available(task, allow_hosted=True) -> Availability
                                                    no network I/O
    Router(...).reset_breaker(provider_id)          a manual Test passed
    Router(...).test_provider(provider_id, key=None) the manual Test (§3.2)
    Router(...).provider_state(provider)            breaker view for Settings
    Router(...).rung(provider)                      its structured-output rung
    Router(...).context_preview(needs, params)      the household blocks, unsent
    Router(...).self_test(provider_id)              "Test with household data"
    default_router()                                what `ai.run` uses
    estimate_tokens(prompt_bytes, max_output_tokens) the size check's estimate

A run, in order:
1. Refuse (RuntimeError, before anything else) inside a db transaction
   (§3.4): a model call must never hold cook or undo.
2. Look up the task and check the inputs (InputError: a caller bug).
   A task with `needs` also gets its block parameters checked
   (ai.personal.check_params, which reads nothing; InputError).
3. Candidates, in the owner's priority order (§3.2): enabled, an adapter
   for the kind (`gemini`, `openai_compat`), a key when the kind needs one
   (Gemini; an OpenAI-compatible server gets its key when one is set and
   none otherwise), a model for the task's role, no boundary violation;
   for a personal task only a provider confirmed as local for the URL it
   has (§3.3, point 1: no hosted or unconfirmed private provider is ever
   in its chain). A task with `model_setting` "nutrition" (4.3.0) is sent a
   private provider's nutrition model (store.Provider.nutrition_model) in
   place of its fast model when one is set, with no fallback to the fast
   model; a hosted provider is sent its fast model whatever is stored.
   None: the run ends `not_configured` without a row (AI is
   off; nothing to show), or for a personal task `local_ai_required` with
   a `refused` row. Every candidate is tried in turn (automatic
   fallback): a private server first and a hosted one second, or any
   other order. A run with `allow_hosted=False` (ai.run's option: the AI
   nutrition backfill and retries, which never use a hosted provider)
   drops every candidate whose stored class is not private before
   anything else, so a hosted provider is never sent to, reserved or
   looked up; with none left the run ends `not_configured` without a
   row, as when AI is off. (A private provider whose address drifts to a
   global one is skipped by the attempt's address check, below.)
4. Personal context (§3.3, Decision 3, pull-only): the household blocks
   a personal task declares in `needs` are built by ai.personal.build
   inside an attempt, only once THIS attempt's address check (below)
   kept the stored class, its locality is 'local' (the provider's
   confirmation holds for its URL) and boundary.verify_local() turned
   this attempt's verdict into a LocalEndpoint (§3.3, point 2), and only
   the declared needs. The builder gets them as `build(inputs, context)`
   (Task.with_context, a copy of the task for that attempt); one call,
   _blocks, builds them, here and for context_preview (below). With no
   confirmed local provider, or an attempt that fails its check or
   verify_local (boundary.NotLocal: the provider is skipped, nothing is
   reserved), nothing is read. Such a task's size check runs then, with
   the blocks. A personal attempt is sent to that LocalEndpoint, the only
   endpoint the transport sends a personal prompt to; a generic attempt
   to the plain Classification, as before.
5. Take one of MAX_IN_FLIGHT process-wide slots (Decision 12). An
   interactive task waits at most BUSY_WAIT_S in all for slots and then
   ends `busy` (a `refused` row); a background task waits within its total
   budget. The total budget (task.total_timeout_s, at most 90 s) runs from
   the start of the run, so every wait counts inside it.
6. For each candidate: the size check (below) must pass; the breaker must
   admit it; take the provider's slot, keyed by (provider, class)
   (1 for a private provider, 2 for a hosted one); classify the
   provider's endpoint for THIS attempt (below, "Address check"); then
   reserve the attempt's write-ahead row (store.reserve, after the slots,
   so a row is never `started` while its run waits in a queue), claiming
   the locality of this attempt's verdict; then send to the endpoint of
   this verdict (the transport pins the connection to its addresses) with
   the attempt budget min(task.attempt_timeout_s, what is left of the
   total) and the connect timeout of the class (2 s private, 5 s hosted);
   parse with the adapter; validate, project and check with the task.
7. A reply that is invalid output (schema, check, or the adapter's
   max_tokens / empty_reply / unexpected_finish) gets one retry on the
   same provider (Decision 16), then the next provider. Not
   `context_truncated` (the prompt did not fit: a retry would not fit
   either), nor `max_tokens` on a request whose output limit was reduced
   to fit the window (the same request would be cut again): those move on
   at once. `format_unsupported` (the server
   refused the structured-output rung) is retried on the same provider one
   rung lower (Structured-output ladder). Any other failure (`blocked`
   included) moves to the next provider at once.
8. The first valid reply is returned as AIResult; its `data` is what the
   task's `accept` returned (validated, projected onto the declared keys,
   checked), never the raw reply.

Rows (§3.6, §3.7). A failed attempt's row stays `started` (still counting)
until the next attempt's reservation settles it in the same transaction
(store.reserve(settle=...)), or until the run ends: a run admitted under a
task's `daily_cap` keeps its counting row while it falls back, so a new run
can never take its slot in between. The cap counts the runs of every task
in Task.cap_tasks (a shared total, §3.5), in available() as in the
reservation. Every reserved row is finished on every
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
watchdog; the transport resolves no name: the attempt's lookup came
before the reservation, bounded by ATTEMPT_LOOKUP_S, see Address check).
So every reservation and send ends by the deadline, and the worst case of
a run is the deadline plus ONE row write, which waits at most
RESERVE_WAIT_S (5 s) and only while another writer holds the lock; a run
that met drift can end up to ATTEMPT_LOOKUP_S - MIN_ATTEMPT_S (1 s) later
still (Address check: the drift mark). The writes that start after the
deadline, of which a run makes exactly one:
- the `ok` finish of a reply that arrived (synchronous, before the result
  is returned; if it fails the answer stands and the row closes as stale);
- otherwise the finish of the last failed row (store.finish_outcome);
- or, for a run ending `busy` / `cap_reached`, the refusal row, which
  settles the last failed row in the same transaction
  (store.record_refusal(settle=...)); if that write fails, the failed row
  is left to stale closing rather than written a second time.
A size-check skip row (store.record_skip) is a write too, but it starts
only with RESERVE_WAIT_S + MIN_ATTEMPT_S left (the attempt's first budget
check) and waits at most RESERVE_WAIT_S, so it ends before the deadline.
Refusals decided before the first attempt are likewise the run's one
write: `local_ai_required` at once; a busy global slot when the wait for
it ends (an interactive run's within BUSY_WAIT_S, a background run's by the
deadline at the latest). `not_configured` writes nothing.

Address check (§3.3, Release 2 step 3). Every attempt, Gemini's included,
classifies the provider's endpoint URL (the stored base URL; Gemini's
fixed API base) with ai.boundary.classify_url, after the provider slot and
before the reservation, with a name lookup of at most ATTEMPT_LOOKUP_S:
- a Classification of the stored class: the attempt goes on with it. Its
  class gives the reservation's locality claim (hosted, or private / local
  with the owner's confirmation bound to the URL) and the connect timeout,
  and the Classification itself is the endpoint the transport pins to
  (for a personal task, the LocalEndpoint boundary.verify_local() makes
  of it, step 4; never a value re-read from the row);
- a Classification of another class, or boundary.Refused: drift. The
  provider gets `boundary_violation_at` (store.mark_boundary_violation,
  persisted, so it survives a restart), nothing is reserved or sent, and
  the run moves on. A private provider is never re-classified as hosted:
  only a passing manual Test that computes the stored class again, or an
  edit of the URL (store.set_base_url), clears the mark. The mark ends a
  local confirmation in the same write (store.mark_boundary_violation,
  owner decision 2026-12-21) and clearing it does not restore it: the
  provider comes back private and unconfirmed. A Gemini host
  answered with a private address (a DNS blocker in IP mode) is drift too:
  the key and prompt never go to the blocker's address;
- a confirmed provider (locality 'local' for this attempt; in a Test,
  store.Provider.confirmed) that answers with a 3xx (the transport's
  `redirect`, never followed) is drift too (§3.3, R3.1): the attempt
  fails as any `redirect` does and the provider gets the same mark, after
  the answer, so the mark is a write made whatever the budget, like the
  one above, and ends the confirmation as above. An unconfirmed
  provider's 3xx stays a plain failure;
- boundary.Unresolvable (NXDOMAIN, SERVFAIL, lookup timeout, 0.0.0.0 / ::
  only or next to real addresses): a failed lookup, never drift. The
  breaker records a connect failure (open CONNECT_OPEN_S); nothing is
  reserved or sent. Except 'busy' (MAX_PENDING_LOOKUPS lookups already
  hang in this process): local contention, not the provider's fault, so
  the provider is skipped for this run (`busy`) and the breaker is left
  alone.
The lookup counts in the total budget: it starts only with RESERVE_WAIT_S
+ MIN_ATTEMPT_S left, ATTEMPT_LOOKUP_S is below that sum (so it always ends
before the deadline), and the reservation is decided on what is left
after it. The drift mark is one row write, made whatever the budget (the
mark must not be lost: without it a name that changes back would be used
again silently). It starts after the lookup, so with at least
RESERVE_WAIT_S + MIN_ATTEMPT_S - ATTEMPT_LOOKUP_S (4 s) left, and waits at
most RESERVE_WAIT_S for SQLite's lock: it can end at most ATTEMPT_LOOKUP_S
- MIN_ATTEMPT_S (1 s) past the deadline, and only under lock contention.
Only the run's last attempt can do so (every later attempt starts only
with RESERVE_WAIT_S + MIN_ATTEMPT_S left); the one write that may start
after the deadline (Budget) then follows it. So a run that met drift
ends by the deadline + (ATTEMPT_LOOKUP_S - MIN_ATTEMPT_S) + RESERVE_WAIT_S
at worst.

Structured-output ladder (§3.2; an adapter with `rungs`: openai_compat's
json_schema -> json_object -> prompt). An attempt uses the rung this
router remembers for the provider, the best one at first. A reply refused
as `format_unsupported` on a rung that has a lower one steps down: the
lower rung is remembered for the provider (and its fingerprint, so any
settings change starts again at the top) for the life of the process (a
run only ever goes down: it ends within the number of rungs whatever
another run writes into that memory), and the same provider is tried
again at once. The refusal is not a failure for the breaker: the server
answered, so, like any proper answer, it closes the breaker and resets the
consecutive-failure count. `format_unsupported` on the LAST rung
(the prompt rung sends no response_format, so a server naming it is
echoing the request) is recorded as `bad_request`: a `failure` for the
breaker, so a server that echoes every request still trips it. A rung
the server accepted is not re-checked; each step down is one attempt row.

Size check and output budget (owner decisions 2026-12-15, "Controllo
nell'app" and "Riduci la riserva"). A provider with a context figure
(store.Provider.context_tokens: the owner's, else 4096 for a private
provider; a hosted one has none and is not checked) gets a request only
when the prompt and a useful answer can fit it. Ollama behind an
OpenAI-compatible API cuts an over-long prompt silently and reports the
cut length, so the reply could not show it (ai/adapters/openai_compat.py,
"Context window"). The prompt is estimate_tokens(prompt_size, 0) of the
built request (the adapter's prompt_size, else the whole body); the room
is the figure minus that.
- An adapter that can set the request's output limit (`reduces_output`:
  openai_compat) is sent max_tokens = min(task.max_output_tokens, room),
  when the room is at least the task's output_floor(inputs) (its
  min_output_tokens: 768 for a page import, 1024 for generation, and for
  translation a figure that grows with the terms); with less room the
  provider is skipped. So an 8,000-character page fits a 4096 window with
  about 940 output tokens.
- Any other adapter (Gemini, which has no figure unless the owner sets
  one) always sends task.max_output_tokens, so it needs room for all of it.
The estimate counts about 35 % more prompt tokens than Step 0 measured, so
the room computed is smaller than the real one: a request never asks for
more than the window can take, at the price of a smaller budget than
needed. A reply cut at a REDUCED limit (finish "length" -> max_tokens) is
a length failure like context_truncated: no Decision-16 retry (the same
request would be cut again), next provider. The adapter's context rule
stays valid with a reduced limit: prompt + completion tokens above the
figure still means the window overflowed. Not yet verified (R2.7 golden
run): whether Ollama's /v1 keeps num_predict (max_tokens) inside num_ctx
when it cuts a prompt, i.e. whether a reduced max_tokens also lets more of
the prompt through. The check is pure computation, made before the
breaker, the slot and the address lookup: a provider that is too small is skipped
without a breaker count and without a lookup, and the skip is recorded as
a `refused` row of that provider with error_code `context_truncated` and
locality 'none' (never counted; AI activity shows the owner which
provider could not take the text, and why). The run goes on with the next
provider. When the length was the only obstacle (every provider too small,
answered `context_truncated`, or cut at a reduced limit; none held by its
breaker, busy, capped or out of budget), the run ends `too_long`, whose
sentence says the text is too long for the AI that is set up (no "Try
again.").

Breaker (§3.2, C6 / Decision 6), lazy and in memory, per provider, one per
process (each Gunicorn worker keeps its own): the classes of
`ai.adapters.CODES`. A failed lookup of a private-only run opens it like a
connect failure: the run ends `local_ai_offline` after one lookup, and
the next run inside the open time makes no lookup and no connect.
`connect`: open CONNECT_OPEN_S. `failure`: open FAILURE_OPEN_S after
FAILURE_THRESHOLD in a row. When the open time is over
the next call is the single probe (half-open); its success closes the
breaker, its failure opens it again. `misconfigured`: open until the
provider's settings change or a manual Test passes (reset_breaker).
"Settings change" is a change of the provider's fingerprint: kind, base
URL, address class, models, the context figure in force, the row's
`updated_at`, and a digest of its key (kept in memory only). An answer
that is unusable but proper (invalid output, `blocked`, a rung refused as
`format_unsupported`) proves the provider alive: it closes the breaker
and resets the count of consecutive failures, like a success. A size-check
skip sends nothing and is never recorded by the breaker.

Errors (§3.4, Decision 14): only AIUnavailable with a fixed reason and one
fixed sentence written here (after the caller-bug checks of steps 1-2, an
unexpected exception is logged by class name and becomes `all_failed`,
raised after the except block so it carries no __context__ or __cause__);
provider codes are logged and stored, never returned; no provider or
exception text is ever logged, stored or raised.

Keys (owner decision on R1.6: injection). A Router takes `keys`, a
callable Provider -> key or None, asked for every provider: a kind that
needs a key (Gemini) is not eligible without one; any other kind sends its
key when one is set (an OpenAI-compatible server: `Authorization: Bearer`)
and no key otherwise. The default router asks the source set
by `configure(key_source=...)`, which app.py calls at start-up with its
settings reader (so `ai/` never imports `settings`); until then the source
returns None and `ai.run` answers `not_configured`. The key is stripped; a
key that is blank once stripped is no key. A source that raises is treated
as "no key" for that provider (so `not_configured` if no other provider
qualifies); only the provider id is logged, never the exception or its
text.

Context preview (R3.4). `context_preview(needs, params)` returns the
household blocks `needs` (names of ai.registry.NEEDS, in the order given)
built with the block parameters `params` (the "text" inputs NEEDS names:
days, week_start, receipt_id) by _blocks, the call an attempt makes for a
task's context, so the preview is byte for byte what a task's builder
gets. It is for the owner's own browser (GET /api/ai/context-preview): it
reads the database and nothing else. No provider is needed or looked at,
no name is resolved, nothing is sent and no row is written. InputError
for an unknown, repeated or missing need ("needs") or a missing or
malformed parameter (ai.personal.check_params); RuntimeError inside a db
transaction.

Household self-test (R3.4, "Test with household data").
`self_test(provider_id)` runs the personal task SELF_TEST_TASK (needs
pantry_snapshot) as a normal run restricted to that one provider: the
candidate filter, the attempt's address check, verify_local, the
LocalEndpoint and the pinned transport, the write-ahead row (privacy
'personal', locality 'local'), caps and the breaker all apply. A provider
that is missing is `not_found`; one not confirmed as local for its URL, or
with a boundary violation, is `not_local` before anything is read,
reserved or sent. Then the pantry block is read once as the preview reads
it (_blocks: read only, nothing sent): with no row it is `empty_pantry`
(nothing to count: not a pass) and nothing is reserved or sent. Else the
run; the answer's count is compared with ai.personal.item_count of the
pantry block the successful attempt built (kept on the run, never
returned): `passed`, `wrong_count`, or `empty_pantry` again when the
pantry emptied in between.
A run that ends AIUnavailable maps to a fixed code (SELF_TEST_REASONS).
The outcome is a SelfTestOutcome: a fixed code only, never the model's
text or the count.

Import fence (§3.3): this module imports no household module (`db`, `app`,
`settings`, ...); the db is reached only through `ai.store`, and the
household blocks only through `ai.personal` (which no other module may
import).

Manual Test (§3.2, R1.8). `test_provider(id, key=None)` classifies the
endpoint as an attempt does (Address check; a lookup of at most
boundary.LOOKUP_TIMEOUT_S): Unresolvable -> `unresolvable`; drift ->
`boundary_violation` (persisted as for an attempt) and no probe. Then it
sends the adapter's probe (Gemini: countTokens for each distinct model the
provider has, a fixed text; openai_compat: one GET {base}/models that must
list every model the provider has; a private provider's nutrition model,
4.3.0, counts as one of them) to that endpoint through the same transport
rules (pinned, `trust_env=False`, no redirects, bounded body, timeouts;
TEST_TOTAL_S for the whole Test, the lookup included). A pass that
computed the stored class clears the provider's `boundary_violation_at`
(store.clear_boundary_violation, whatever key was tested: the mark is
about the address); a local confirmation the mark ended stays cleared. It is
not a task run: no `ai_calls` row, no slot, no cap, and the breaker is
bypassed (the Test is how the owner checks a provider the breaker holds
open). `key` None tests the saved key; another key can be given instead
(Release 1's `/api/settings/test/gemini` did, for a key typed in the
wizard; removed in 4.0.0, the routes test saved keys only). A pass with
the saved key resets the provider's breaker (clears `misconfigured`).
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
from typing import Any, Callable, Mapping, Sequence

from errors import UserMessage

from ai import boundary as _boundary
from ai import personal as _personal
from ai import registry as _registry
from ai import store
from ai import transport as _transport
from ai.adapters import HTTPRequest, ProviderError, Reply
from ai.adapters import gemini as _gemini
from ai.adapters import openai_compat as _openai_compat
from ai.registry import PERSONAL, InvalidOutput, Task
from ai.transport import Timeouts

__all__ = [
    "AIResult",
    "AIUnavailable",
    "ATTEMPT_LOOKUP_S",
    "Adapter",
    "AttemptSpec",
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
    "OPENAI_COMPAT",
    "PER_PROVIDER_IN_FLIGHT",
    "PROMPT_BYTES_PER_TOKEN",
    "PROMPT_OVERHEAD_TOKENS",
    "REASONS",
    "RESERVE_WAIT_S",
    "KEY_WARNING_INTERVAL_S",
    "RETRIES_ON_INVALID_OUTPUT",
    "Router",
    "SELF_TEST_CODES",
    "SELF_TEST_REASONS",
    "SELF_TEST_TASK",
    "SelfTestOutcome",
    "TEST_CODES",
    "TEST_TOTAL_S",
    "TestOutcome",
    "available",
    "configure",
    "default_router",
    "estimate_tokens",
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
                        "internal_error", "unresolvable", "boundary_violation",
                        # R2.5, a model-list probe (openai_compat): the list
                        # answered without one of the provider's models; or
                        # the server has no model list at the base URL (404)
                        "model_not_found", "bad_base_url"})
# Decision 16: one retry on the same provider after invalid output.
RETRIES_ON_INVALID_OUTPUT = 1
# §3.3, R2.3: the longest an attempt waits for its endpoint's name lookup
# (the save-time lookup waits boundary.LOOKUP_TIMEOUT_S). Below RESERVE_WAIT_S
# + MIN_ATTEMPT_S, the budget an attempt needs to start, so a lookup begun
# then still ends before the deadline (module docstring, Address check).
ATTEMPT_LOOKUP_S = 2.0
# An attempt needs at least MIN_ATTEMPT_S of the total budget to start.
# RESERVE_WAIT_S: the longest a reservation (or any single row write) can
# wait for SQLite's write lock: the connection's busy timeout (PRAGMA
# busy_timeout = 5000 in db.py). A reservation starts only with
# RESERVE_WAIT_S + MIN_ATTEMPT_S left. Both live in ai.registry, which
# refuses a task whose total is below their sum.
MIN_ATTEMPT_S = _registry.MIN_ATTEMPT_S
RESERVE_WAIT_S = _registry.RESERVE_WAIT_S
if not ATTEMPT_LOOKUP_S < RESERVE_WAIT_S + MIN_ATTEMPT_S:  # pragma: no cover
    raise ImportError("ATTEMPT_LOOKUP_S must stay below an attempt's starting budget")

# The size check before sending (module docstring; owner decision
# 2026-12-15). A prompt is estimated at one token per PROMPT_BYTES_PER_TOKEN
# bytes of its UTF-8 text, rounded up, plus PROMPT_OVERHEAD_TOKENS for the
# chat template (role markers, turn separators); the output limit then gets
# what is left of the window (module docstring, Size check). Evidence: Step 0 measured the page-import prompt
# (9,368 characters, almost all ASCII) at 2,316 tokens on the reference
# model's tokenizer, 4.04 characters per token; 3 bytes per token reads
# that prompt as 3,123 tokens, a 35 % margin for text that tokenizes worse
# (other languages, numbers, smaller vocabularies). Counting bytes instead
# of characters keeps a margin for non-Latin scripts too: a CJK character
# is 3 bytes, so 1 token, where a large-vocabulary tokenizer spends about
# one token per character. Never an under-count for ordinary text; it
# cannot be exact for every tokenizer.
PROMPT_BYTES_PER_TOKEN = 3
PROMPT_OVERHEAD_TOKENS = 32


def estimate_tokens(prompt_bytes: int, max_output_tokens: int) -> int:
    """The tokens a request needs in the provider's context window, by the
    size check's conservative estimate: ceil(prompt_bytes /
    PROMPT_BYTES_PER_TOKEN) + PROMPT_OVERHEAD_TOKENS + max_output_tokens."""
    if type(prompt_bytes) is not int or prompt_bytes < 0:
        raise ValueError("prompt_bytes must be an int >= 0")
    if type(max_output_tokens) is not int or max_output_tokens < 0:
        raise ValueError("max_output_tokens must be an int >= 0")
    return (-(-prompt_bytes // PROMPT_BYTES_PER_TOKEN) + PROMPT_OVERHEAD_TOKENS
            + max_output_tokens)

# Placeholders for Router.context_floor's requests, which are built and
# measured, never sent: a model id and key every adapter accepts, and a
# documentation address (RFC 5737). Neither counts in the prompt size.
_FLOOR_MODEL = "model"
_FLOOR_KEY = "key"
_FLOOR_BASE_URL = "http://192.0.2.1/v1"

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
    # The size check (or the provider) found the text too long for every
    # provider that could take the task: trying again would not help.
    "too_long": "This is too long for the AI that is set up. Use a shorter "
                "text, or a provider with a larger context in Settings → "
                "AI providers.",
})

# The household self-test (module docstring): its task, the block it
# counts, its outcome codes, and the code of each AIUnavailable reason.
SELF_TEST_TASK = "household_self_test"
_SELF_TEST_NEED = "pantry_snapshot"
SELF_TEST_REASONS: Mapping[str, str] = MappingProxyType({
    "not_configured": "unavailable",    # disabled, no fast model, ...
    "local_ai_required": "unavailable",
    "local_ai_offline": "no_answer",
    "all_failed": "no_answer",
    "invalid_output": "no_count",
    "cap_reached": "cap_reached",
    "busy": "busy",
    "too_long": "too_long",
})
SELF_TEST_CODES = frozenset({"passed", "wrong_count", "empty_pantry", "not_found",
                             "not_local", *SELF_TEST_REASONS.values()})
if set(SELF_TEST_REASONS) != set(REASONS):  # pragma: no cover
    raise ImportError("every AIUnavailable reason needs a self-test code")

_INTERNAL_ERROR = "internal_error"
_NO_BUDGET = "no_budget"
_INVALID_OUTPUT = "invalid_output"
_CONTEXT_TRUNCATED = "context_truncated"
_FORMAT_UNSUPPORTED = "format_unsupported"
_REDIRECT = "redirect"  # ai.adapters.CODES: any 3xx, never followed (§3.3)
# Not a stored code: how the run counts a reply cut (max_tokens) at an
# output limit the size check had reduced. A length failure, like
# context_truncated (the row keeps `max_tokens`).
_LENGTH_CUT = "max_tokens_reduced"
_LENGTH_CODES = frozenset({_CONTEXT_TRUNCATED, _LENGTH_CUT})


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
class SelfTestOutcome:
    """The household self-test's result: `code` is one of SELF_TEST_CODES.
    A fixed value only: never the model's text, nor the count."""

    code: str

    def __post_init__(self) -> None:
        if self.code not in SELF_TEST_CODES:  # programming error
            raise ValueError(f"unknown self-test code {self.code!r}")

    @property
    def ok(self) -> bool:
        return self.code == "passed"


@dataclass(frozen=True)
class AttemptSpec:
    """What an adapter's `prepare` gets for one attempt: the task and its
    checked inputs, the provider's model for the role, its key (None: no
    key), its stored base URL, the structured-output rung of this attempt
    (None for an adapter without a ladder) and the provider's context
    figure (None: no check), and the output limit of this attempt."""

    task: Task
    inputs: Mapping[str, Any] = field(repr=False)
    model: str
    key: str | None = field(repr=False)
    base_url: str | None
    rung: str | None = None
    context_limit: int | None = None
    # The output limit to send (None: the task's max_output_tokens); below
    # it only for an adapter that `reduces_output` (the output budget).
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class Adapter:
    """How the router drives one provider kind: the adapter's pure request
    builder and reply parser (ai/adapters), its error refiner for the
    transport, its manual-Test probe (builder and parser), and the fixed
    base URL of a kind whose row stores none (Gemini): the URL classified
    for each attempt instead of the row's base URL.

    A simple kind (Gemini) gives `build` and `parse`. A kind whose request
    and parser depend on the attempt (openai_compat: the ladder rung, the
    unwrapping of a wrapped root, the context figure) gives `prepare`
    instead: AttemptSpec -> (request, parse), and `rungs`, its
    structured-output ladder best first (module docstring). `probes`
    replaces the per-model `probe` / `parse_probe` with the whole Test at
    once: (models, key, base_url) -> [(request, parser)] (openai_compat:
    one GET /models checked against every model). `prompt_size` (request ->
    UTF-8 bytes of the prompt text) feeds the size check; without it the
    whole body is counted. `reduces_output`: `prepare` honours
    AttemptSpec.max_output_tokens, so the router may send a smaller output
    limit to fit a provider's window (module docstring, Size check)."""

    kind: str
    needs_key: bool
    # (task, checked inputs, model, key, base_url) -> HTTPRequest
    build: Callable[[Task, Mapping[str, Any], str, str | None, str | None],
                    HTTPRequest] | None = None
    parse: Callable[[Any], Reply] | None = None
    refine: Callable[[int, Any], str | None] | None = None
    # (model, key, base_url) -> HTTPRequest; None: the kind has no Test
    probe: Callable[[str, str | None, str | None], HTTPRequest] | None = None
    parse_probe: Callable[[Any], None] | None = None
    fixed_base_url: str | None = None
    rungs: tuple[str, ...] = ()
    prepare: Callable[[AttemptSpec], Any] | None = None
    probes: Callable[[Sequence[str], str | None, str | None], Any] | None = None
    prompt_size: Callable[[HTTPRequest], int] | None = None
    reduces_output: bool = False

    def __post_init__(self) -> None:
        if self.prepare is None and (self.build is None or self.parse is None):
            raise ValueError("an Adapter needs prepare, or build and parse")
        if not isinstance(self.rungs, tuple) or any(
                not isinstance(r, str) or not r for r in self.rungs):
            raise ValueError("rungs must be a tuple of rung names")
        if self.rungs and self.prepare is None:
            raise ValueError("an Adapter with rungs needs prepare")
        if self.reduces_output and self.prepare is None:
            raise ValueError("an Adapter that reduces its output needs prepare")

    def prepare_attempt(self, spec: AttemptSpec) -> tuple[HTTPRequest, Callable[[Any], Reply]]:
        """The request of one attempt and the parser of its reply."""
        if self.prepare is not None:
            return self.prepare(spec)
        return (self.build(spec.task, spec.inputs, spec.model, spec.key, spec.base_url),
                self.parse)

    def test_probes(self, models: Sequence[str], key: str | None,
                    base_url: str | None) -> list[tuple[HTTPRequest, Callable[[Any], None]]]:
        """The manual Test's requests and parsers, in order."""
        if self.probes is not None:
            return list(self.probes(tuple(models), key, base_url))
        return [(self.probe(m, key, base_url), self.parse_probe) for m in models]

    @property
    def testable(self) -> bool:
        return self.probes is not None or (
            self.probe is not None and self.parse_probe is not None)


def _gemini_build(task: Task, inputs: Mapping[str, Any], model: str,
                  key: str | None, base_url: str | None) -> HTTPRequest:
    # Gemini has a fixed API base; its row has no base URL (schema 9).
    return _gemini.build_task_request(task, inputs, model=model, key=key)


def _gemini_probe(model: str, key: str | None, base_url: str | None) -> HTTPRequest:
    return _gemini.build_probe_request(model=model, key=key)


GEMINI = Adapter(kind="gemini", needs_key=True, build=_gemini_build,
                 parse=_gemini.parse_response, refine=_gemini.error_code,
                 probe=_gemini_probe, parse_probe=_gemini.parse_probe,
                 fixed_base_url=_gemini.API_BASE)


def _compat_prepare(spec: AttemptSpec) -> tuple[HTTPRequest, Callable[[Any], Reply]]:
    """openai_compat for one attempt: the request on the attempt's rung,
    and a parser that unwraps what that rung wrapped and applies the
    provider's context figure (ai/adapters/openai_compat.py)."""
    request = _openai_compat.build_task_request(
        spec.task, spec.inputs, base_url=spec.base_url, model=spec.model,
        key=spec.key, rung=spec.rung, max_output_tokens=spec.max_output_tokens)
    unwrap = _openai_compat.wraps(spec.task.schema_for(spec.inputs), spec.rung)
    limit = spec.context_limit

    def parse(body: Any) -> Reply:
        return _openai_compat.parse_response(body, unwrap=unwrap, context_limit=limit)
    return request, parse


def _compat_probes(models: Sequence[str], key: str | None,
                   base_url: str | None) -> list[tuple[HTTPRequest, Callable[[Any], None]]]:
    """openai_compat's Test: ONE GET {base}/models (free: it generates
    nothing), whose list must name every model of the provider."""
    wanted = tuple(models)
    request = _openai_compat.build_probe_request(base_url=base_url, key=key)

    def parse(body: Any) -> None:
        _openai_compat.parse_probe(body, wanted)
    return [(request, parse)]


# Decision 17: no native Ollama adapter; a local server is reached through
# its OpenAI-compatible API. The key is optional (a local server has none).
OPENAI_COMPAT = Adapter(kind="openai_compat", needs_key=False,
                        refine=_openai_compat.error_code,
                        rungs=_openai_compat.RUNGS, prepare=_compat_prepare,
                        probes=_compat_probes,
                        prompt_size=_openai_compat.prompt_bytes,
                        reduces_output=True)
DEFAULT_ADAPTERS: Mapping[str, Adapter] = MappingProxyType({
    "gemini": GEMINI, "openai_compat": OPENAI_COMPAT})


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
         p.context_tokens, key or ""],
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
        self.attempts = 0                       # rows written for attempts
        self.sent: list[str] = []               # ai_calls status of each sent attempt
        self.codes: list[str] = []              # error_code of each sent failed attempt
        self.pending: store.Outcome | None = None  # failed row not yet finished
        self.skipped_busy = False
        self.skipped_cap = False
        self.skipped_other = False
        self.skipped_too_long = False           # the size check refused a provider
        self.out_of_budget = False
        # The household blocks the latest attempt built (a task with needs):
        # those of the successful attempt when the run answers. In memory
        # for the run only; self_test reads them (module docstring).
        self.context: Mapping[str, str] | None = None


class Router:
    """See the module docstring. Every collaborator can be replaced for
    tests: `clock` (monotonic seconds), `send` (ai.transport.send's
    signature), `http_transport` (passed to send), `adapters` (kind ->
    Adapter), `keys` (Provider -> key), `registry` (task lookup),
    `resolver` (getaddrinfo's signature, for boundary.classify_url; None:
    socket.getaddrinfo)."""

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
        resolver: Callable[..., Any] | None = None,
    ) -> None:
        self._keys = keys
        self._resolver = resolver
        self._clock = clock
        self._send = send
        self._http_transport = http_transport
        self._adapters = MappingProxyType(dict(adapters))
        self._get_task = _registry.get if registry is None else registry.get
        self._tasks = _registry.tasks if registry is None else registry.tasks
        self._global = threading.BoundedSemaphore(max_in_flight)
        self._per_provider = MappingProxyType(dict(per_provider))
        self._provider_slots: dict[tuple[int, str], threading.BoundedSemaphore] = {}
        self._slots_lock = threading.Lock()
        self._busy_wait_s = float(busy_wait_s)
        self.breaker = Breaker(clock)
        # The structured-output ladder: provider id -> (fingerprint, index
        # into its adapter's rungs) for the process lifetime (module
        # docstring); a different fingerprint starts at the top again.
        self._rungs: dict[int, tuple[bytes, int]] = {}
        self._rungs_lock = threading.Lock()
        # provider id -> clock of the last "key source failed" warning
        self._key_warned: dict[int, float] = {}
        self._key_warned_lock = threading.Lock()

    # -- public

    def run(self, task_name: str, inputs: Mapping[str, Any], *,
            allow_hosted: bool = True) -> AIResult:
        return self._run_task(task_name, inputs, allow_hosted=allow_hosted)[0]

    def _run_task(self, task_name: str, inputs: Mapping[str, Any], *,
                  only: int | None = None,
                  allow_hosted: bool = True) -> tuple[AIResult, _Run]:
        """run(), and the run's bookkeeping; `only`: the one provider id
        the run may try (self_test), None for every candidate;
        `allow_hosted` False: private providers only (module docstring,
        step 3)."""
        if store.in_transaction():
            raise RuntimeError("ai.run must not be called inside a db transaction")
        task = self._get_task(task_name)
        checked = task.check_inputs(inputs)
        if task.needs:
            _personal.check_params(task.needs, checked)  # reads nothing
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
            return self._run(run, only, allow_hosted=allow_hosted), run
        except AIUnavailable:
            raise
        except Exception as exc:
            failed = type(exc).__name__
        log.error("ai run %s task %s: internal error (%s)",
                  run.run_id, task.name, failed)
        raise AIUnavailable("all_failed")

    def _run(self, run: _Run, only: int | None = None, *,
             allow_hosted: bool = True) -> AIResult:
        task = run.task
        candidates = self._candidates(task)
        if only is not None:
            candidates = [c for c in candidates if c.id == only]
        if allow_hosted is not True:
            candidates = [c for c in candidates if c.private]
        if not candidates:
            if task.privacy == PERSONAL:
                self._refuse(run, "local_ai_required")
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

    def available(self, task_name: str, *, allow_hosted: bool = True) -> Availability:
        """From configuration, stored class, breaker and today's counts
        only: no network I/O (§3.4). `provider_label` (the "Sent to:"
        line, Decision 1) names the provider a run would really try first:
        the first candidate whose breaker admits a call and that is under
        its daily cap for the task's role. The task's own daily_cap reached
        is `offline` / `cap_reached`, as is every admitted candidate being
        over its cap; otherwise, with none to try, the run's offline
        reason. (A run's size check depends on its inputs and is not
        foreseen here.) `allow_hosted` not True: the candidates a run with
        that option would have (step 3: private providers only), so with
        none left the answer is the one for no candidate."""
        task = self._get_task(task_name)
        candidates = self._candidates(task)
        if allow_hosted is not True:
            candidates = [c for c in candidates if c.private]
        if not candidates:
            return Availability("off", "local_ai_required" if task.privacy == PERSONAL
                                else "not_configured")
        # The count of every task sharing the cap (Task.cap_tasks, §3.5).
        if (task.daily_cap is not _registry.UNLIMITED
                and store.task_runs_today(task.cap_tasks) >= task.daily_cap):
            return Availability("offline", "cap_reached")
        capped = held = False
        for c in candidates:
            if self.breaker.peek(c.id, c.fingerprint) not in ("closed", "half_open"):
                held = True
                continue
            cap = c.provider.daily_cap(task.role)
            if cap is not None and store.provider_attempts_today(c.id, task.role) >= cap:
                capped = True
                continue
            return Availability("ready", None, c.provider.label)
        if capped and not held:
            return Availability("offline", "cap_reached")
        return Availability("offline", self._offline_reason(candidates))

    def rung(self, p: store.Provider) -> str | None:
        """The structured-output rung the next attempt at provider `p`
        would use in this process (None: its kind has no ladder, or no
        adapter)."""
        adapter = self._adapters.get(p.kind)
        if adapter is None or not adapter.rungs:
            return None
        return self._rung(p.id, adapter, _fingerprint(p, self._key_for(p)))

    def context_floor(self, kind: str) -> int | None:
        """The smallest context figure (tokens) a provider of `kind` may be
        given (R2.6, review #37b): what the size check needs for the
        shortest request of every registered task, whatever its role (a
        model can be added for another role later) and on the rung that
        needs most: the fixed prompt for one-character inputs plus the
        least output the task may ask for (output_floor when the adapter
        reduces its output, else max_output_tokens). Below it, Settings
        would show a task `ready` with "Sent to:" a provider that no
        request could ever be sent to. Longer inputs may still not fit:
        that is `too_long`, decided per run. None: no adapter for `kind`.
        Pure: no I/O; nothing is sent."""
        adapter = self._adapters.get(kind)
        if adapter is None:
            return None
        need = 0
        for task in self._tasks():
            inputs = task.check_inputs({
                name: (["x"] if spec.type == "text_list" else "x")
                for name, spec in (task.inputs or {}).items()})
            if task.needs:  # the shortest blocks are empty
                task = task.with_context({n: "" for n in task.needs})
            floor = (task.output_floor(inputs) if adapter.reduces_output
                     else task.max_output_tokens)
            for rung in adapter.rungs or (None,):
                request, _ = adapter.prepare_attempt(AttemptSpec(
                    task=task, inputs=inputs, model=_FLOOR_MODEL, key=_FLOOR_KEY,
                    base_url=_FLOOR_BASE_URL, rung=rung))
                size = (adapter.prompt_size(request) if adapter.prompt_size is not None
                        else len(request.body))
                need = max(need, estimate_tokens(size, floor))
        return need

    def context_preview(self, needs: Sequence[str],
                        params: Mapping[str, Any]) -> dict[str, str]:
        """The household blocks `needs` with the parameters `params`, as an
        attempt builds them (module docstring, Context preview): need ->
        text, in the order given. Reads only; sends nothing."""
        if store.in_transaction():
            raise RuntimeError("the context preview must not run inside a db transaction")
        needs = tuple(needs)
        if (not needs or len(set(needs)) != len(needs)
                or any(not isinstance(n, str) or n not in _registry.NEEDS for n in needs)):
            raise _registry.InputError("needs", "invalid")
        return self._blocks(needs, params)

    @staticmethod
    def _blocks(needs: Sequence[str], inputs: Mapping[str, Any]) -> dict[str, str]:
        """The household blocks of `needs` (ai.personal.build): what an
        attempt gives a task as its context and what context_preview shows.
        One call for both, so the preview cannot differ from what is sent."""
        return _personal.build(needs, inputs)

    def self_test(self, provider_id: int) -> SelfTestOutcome:
        """The household self-test of provider `provider_id` (module
        docstring). A store error (sqlite3.Error) or a bug propagates; a
        provider failure is a fixed code."""
        p = store.provider(provider_id)
        if p is None:
            return SelfTestOutcome("not_found")
        if not p.confirmed or p.boundary_violation_at is not None:
            log.info("ai self-test %s: not confirmed as local; nothing sent", p.id)
            return SelfTestOutcome("not_local")
        pantry = self._blocks((_SELF_TEST_NEED,), {})[_SELF_TEST_NEED]
        if _personal.item_count(pantry) == 0:  # read only, as the preview
            log.info("ai self-test %s: empty_pantry; nothing sent", p.id)
            return SelfTestOutcome("empty_pantry")
        try:
            result, run = self._run_task(SELF_TEST_TASK, {}, only=p.id)
        except AIUnavailable as e:
            code = SELF_TEST_REASONS[e.reason]
        else:
            if (result.privacy != PERSONAL or result.locality != "local"
                    or run.context is None):  # never: a personal answer is local
                code = "not_local"
            else:
                expected = _personal.item_count(run.context[_SELF_TEST_NEED])
                count = result.data.get("count")
                code = ("empty_pantry" if expected == 0  # emptied since the check
                        else "passed" if count == expected else "wrong_count")
        log.info("ai self-test %s: %s", p.id, code)
        return SelfTestOutcome(code)

    def reset_breaker(self, provider_id: int) -> None:
        self.breaker.reset(provider_id)

    @property
    def resolver(self) -> Callable[..., Any] | None:
        """The name resolver this router classifies endpoints with (None:
        socket.getaddrinfo). The provider routes classify a saved base URL
        with the same one (store.create_provider / update_provider)."""
        return self._resolver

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
        key = self._key_for(p)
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
        if adapter is None or not adapter.testable:
            return TestOutcome("unsupported")
        saved = self._key_for(p)
        typed = key.strip() if isinstance(key, str) else None
        use = typed or saved
        if adapter.needs_key and not use:
            return TestOutcome("no_key")
        models = []
        for role in ("fast", "quality", "vision"):
            m = p.model(role)
            if m and m not in models:
                models.append(m)
        if (p.nutrition_model and p.nutrition_model not in models
                and p.address_class == "private"):
            # 4.3.0: the nutrition model is probed with the others; on a
            # non-private provider the router never uses it, so it is not
            # probed there.
            models.append(p.nutrition_model)
        if not models:
            return TestOutcome("no_model")
        deadline = self._clock() + TEST_TOTAL_S
        url = self._endpoint_url(p, adapter)
        try:
            endpoint = _boundary.classify_url(url, resolver=self._resolver)
        except _boundary.Unresolvable as e:
            log.info("ai provider test %s: address not resolved (%s)", p.id, e.code)
            return TestOutcome("unresolvable")
        except _boundary.Refused as e:
            self._mark_drift(p, f"refused {e.code}", None)
            return TestOutcome("boundary_violation")
        if endpoint.address_class != p.address_class:
            self._mark_drift(p, "class changed", None)
            return TestOutcome("boundary_violation")
        outcome = self._probe(p, adapter, models, use, endpoint, deadline)
        if outcome.code == _REDIRECT and p.confirmed:
            # §3.3: a confirmed provider answering 3xx is drift, in a Test too.
            self._mark_drift(p, "redirect from a confirmed provider", None)
        if outcome.ok:
            if p.boundary_violation_at is not None:
                # §3.3: a passing Test that computed the stored class again.
                if store.clear_boundary_violation(p.id, base_url=p.base_url,
                                                  address_class=endpoint.address_class):
                    log.warning("ai provider %s: boundary violation cleared by a "
                                "passing Test", p.id)
            if use == saved:
                # Only a pass of what the router will use clears the breaker.
                self.reset_breaker(p.id)
        log.info("ai provider test %s: %s", p.id, outcome.code)
        return outcome

    def _probe(self, p: store.Provider, adapter: Adapter, models: list[str],
               key: str | None, endpoint: _boundary.Classification,
               deadline: float) -> TestOutcome:
        connect = CONNECT_TIMEOUT_S[endpoint.address_class]
        try:
            for request, parse in adapter.test_probes(models, key, p.base_url):
                left = deadline - self._clock()
                if left < MIN_ATTEMPT_S:
                    return TestOutcome("timeout")
                try:
                    body = self._send(request, privacy=_registry.GENERIC,
                                      timeouts=Timeouts(connect=min(connect, left),
                                                        read=left, total=left),
                                      endpoint=endpoint,
                                      refine=adapter.refine,
                                      transport=self._http_transport)
                except ProviderError as e:
                    if (adapter.probes is not None and e.code == "misconfigured"
                            and e.http_status == 404):
                        # GET {base}/models not found: the base URL is not
                        # the API's (e.g. without its /v1).
                        return TestOutcome("bad_base_url", 404)
                    raise
                try:
                    parse(body)
                except ProviderError as e:
                    if e.code == "misconfigured":
                        # A reply that came (HTTP 200) without a model of
                        # the provider: the model list does not name it.
                        return TestOutcome("model_not_found", 200)
                    raise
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
            if task.privacy == PERSONAL and not p.confirmed:
                continue  # §3.3, point 1: confirmed local providers only
            model = p.model(task.role)
            if not model:
                continue
            # 4.3.0: a task with model_setting "nutrition" gets a private
            # provider's nutrition model in place of its fast model (a
            # provider without a fast model does not serve it, above). No
            # fallback to the fast model; a value on a hosted provider is
            # ignored (the store refuses it there).
            if (task.model_setting == "nutrition" and p.nutrition_model
                    and p.address_class == "private"):
                model = p.nutrition_model
            # Every kind gets its key when one is set; a kind that needs one
            # is not eligible without it.
            key = self._key_for(p)
            if adapter.needs_key and not key:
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

    @staticmethod
    def _endpoint_url(p: store.Provider, adapter: Adapter) -> str | None:
        """The URL classified for an attempt: the kind's fixed base (Gemini)
        or the row's base URL."""
        return adapter.fixed_base_url if adapter.fixed_base_url else p.base_url

    def _mark_drift(self, p: store.Provider, what: str, run: _Run | None) -> None:
        """Persist drift for provider `p` (module docstring, Address
        check). A failed write is logged (class name only); nothing is sent
        either way, and the next attempt classifies again."""
        where = f"ai run {run.run_id}: provider" if run is not None else "ai provider"
        log.warning("%s %s: boundary violation (%s); nothing sent", where, p.id, what)
        try:
            store.mark_boundary_violation(p.id, base_url=p.base_url,
                                          address_class=p.address_class)
        except Exception as exc:
            log.error("%s %s: boundary violation not recorded (%s)", where, p.id,
                      type(exc).__name__)

    def _verify(self, run: _Run, c: _Candidate
                ) -> tuple[_boundary.Classification | None, bool]:
        """This attempt's verdict on `c`'s endpoint (module docstring,
        Address check): (the Classification, False) to go on, or (None,
        whether the breaker was recorded) when nothing may be sent."""
        url = self._endpoint_url(c.provider, c.adapter)
        try:
            verdict = _boundary.classify_url(url, resolver=self._resolver,
                                             lookup_timeout=ATTEMPT_LOOKUP_S)
        except _boundary.Unresolvable as e:
            if e.code == "busy":
                run.skipped_busy = True
                log.warning("ai run %s: provider %s skipped, name lookups busy",
                            run.run_id, c.id)
                return None, False
            self.breaker.record(c.id, c.fingerprint, "connect")
            run.skipped_other = True
            log.warning("ai run %s: provider %s address not resolved (%s); "
                        "nothing sent", run.run_id, c.id, e.code)
            return None, True
        except _boundary.Refused as e:
            run.skipped_other = True
            self._mark_drift(c.provider, f"refused {e.code}", run)
            return None, False
        if verdict.address_class != c.provider.address_class:
            run.skipped_other = True
            self._mark_drift(c.provider, "class changed", run)
            return None, False
        return verdict, False

    def _verify_local(self, run: _Run, c: _Candidate,
                      verdict: _boundary.Classification
                      ) -> _boundary.LocalEndpoint | None:
        """This attempt's LocalEndpoint for a personal task (§3.3, point 2;
        module docstring, step 4), from the verdict _verify just made (no
        second lookup), or None when the provider is not local: skipped,
        nothing read, reserved or sent."""
        p = c.provider
        try:
            return _boundary.verify_local(
                verdict, base_url=p.base_url, address_class=p.address_class,
                local_confirmed_at=p.local_confirmed_at,
                local_confirmed_url=p.local_confirmed_url,
                boundary_violation_at=p.boundary_violation_at)
        except _boundary.NotLocal as e:
            run.skipped_other = True
            log.warning("ai run %s: provider %s not verified local (%s); nothing "
                        "read or sent", run.run_id, c.id, e.code)
            return None

    # -- the structured-output ladder and the size check

    def _rung(self, provider_id: int, adapter: Adapter, fingerprint: bytes) -> str | None:
        """The rung the next attempt at this provider uses: the one
        remembered for its fingerprint, else the best (module docstring)."""
        if not adapter.rungs:
            return None
        with self._rungs_lock:
            remembered = self._rungs.get(provider_id)
        index = remembered[1] if remembered and remembered[0] == fingerprint else 0
        return adapter.rungs[min(index, len(adapter.rungs) - 1)]

    @staticmethod
    def _has_lower_rung(adapter: Adapter, rung: str | None) -> bool:
        return rung is not None and rung in adapter.rungs \
            and adapter.rungs.index(rung) + 1 < len(adapter.rungs)

    def _step_down(self, run: _Run, c: _Candidate, rung: str) -> None:
        """`rung` was refused by `c`: remember the next one down for the
        process (never back up: a concurrent run may be further down)."""
        lower = c.adapter.rungs.index(rung) + 1
        with self._rungs_lock:
            remembered = self._rungs.get(c.id)
            current = remembered[1] if remembered and remembered[0] == c.fingerprint else 0
            self._rungs[c.id] = (c.fingerprint, max(current, lower))
        log.info("ai run %s: provider %s refused structured output %s; using %s",
                 run.run_id, c.id, rung, c.adapter.rungs[lower])

    def _spec(self, run: _Run, c: _Candidate, rung: str | None,
              max_output_tokens: int | None = None,
              task: Task | None = None) -> AttemptSpec:
        return AttemptSpec(task=run.task if task is None else task,
                           inputs=run.inputs, model=c.model,
                           key=c.key, base_url=c.provider.base_url, rung=rung,
                           context_limit=c.provider.context_tokens,
                           max_output_tokens=max_output_tokens)

    def _output_budget(self, run: _Run, c: _Candidate, rung: str | None,
                       task: Task | None = None) -> int | None:
        """The size check and output budget (module docstring): the output
        limit this attempt sends, or None when `c`'s context figure cannot
        hold the prompt and a useful answer (skip `c`). Pure: no I/O. A
        request the adapter cannot build is left to the attempt, which
        reports it in its place (after the breaker and the address).
        `task`: the attempt's copy with its context (a task with needs)."""
        task = run.task if task is None else task
        limit = c.provider.context_tokens
        if limit is None:
            return task.max_output_tokens
        try:
            request, _ = c.adapter.prepare_attempt(self._spec(run, c, rung, task=task))
        except ProviderError:
            return task.max_output_tokens
        size = (c.adapter.prompt_size(request) if c.adapter.prompt_size is not None
                else len(request.body))
        room = limit - estimate_tokens(size, 0)
        if c.adapter.reduces_output:
            floor = task.output_floor(run.inputs)
            if room >= floor:
                return min(task.max_output_tokens, room)
        else:
            floor = task.max_output_tokens
            if room >= floor:
                return floor
        log.warning("ai run %s: provider %s skipped: about %d tokens of prompt and "
                    "at least %d of answer, its context holds %d; nothing sent",
                    run.run_id, c.id, limit - room, floor, limit)
        return None

    def _too_long(self, run: _Run, c: _Candidate) -> tuple[None, None, str]:
        """The size check refused `c`: its skip row; next provider."""
        run.skipped_too_long = True
        self._record_skip(run, c, _CONTEXT_TRUNCATED)
        return None, None, _CONTEXT_TRUNCATED

    def _record_skip(self, run: _Run, c: _Candidate, code: str) -> None:
        """The row of a provider skipped before anything was sent (the size
        check): `refused`, locality 'none', never counted. It does not
        settle the run's pending failed row (that stays counting until the
        next reservation, §3.7). A failed write is logged, never fatal."""
        try:
            store.record_skip(run_id=run.run_id, attempt=run.attempts + 1,
                              task=run.task.name, role=run.task.role,
                              privacy=run.task.privacy, provider_id=c.id,
                              provider_kind=c.provider.kind, model=c.model,
                              error_code=code)
        except Exception as exc:
            log.warning("ai run %s: skip of provider %s not recorded (%s)",
                        run.run_id, c.id, type(exc).__name__)
            return
        run.attempts += 1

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
            retries = RETRIES_ON_INVALID_OUTPUT
            # The lowest rung this run may use at `c`: it only goes down, so
            # the ladder ends within len(rungs) steps whatever the shared
            # memory says (another run may have replaced it meanwhile, e.g.
            # with a newer fingerprint).
            floor = 0
            while True:
                rung = self._rung(c.id, c.adapter, c.fingerprint)
                if rung is not None and c.adapter.rungs.index(rung) < floor:
                    rung = c.adapter.rungs[floor]
                result, status, code = self._attempt(run, c, rung)
                if result is not None:
                    return result
                if code == _FORMAT_UNSUPPORTED and self._has_lower_rung(c.adapter, rung):
                    # The ladder (module docstring): the same provider, one
                    # rung lower; bounded by the number of rungs.
                    self._step_down(run, c, rung)
                    floor = c.adapter.rungs.index(rung) + 1
                    continue
                if status == _INVALID_OUTPUT and code not in _LENGTH_CODES and retries > 0:
                    retries -= 1  # Decision 16: once more on the same provider
                    continue
                break  # anything else: next provider
            if run.out_of_budget:
                break
        raise _Stop(self._final_reason(run, candidates))

    def _final_reason(self, run: _Run, candidates: list[_Candidate]) -> str:
        # `too_long` when the length was the only obstacle: every provider
        # was too small for the size check, answered context_truncated or
        # was cut at a reduced output limit
        # (a step down the ladder on the way does not count against it: that
        # provider answered, and its lower rung did not fit).
        too_long_only = (
            (run.skipped_too_long or any(c in _LENGTH_CODES for c in run.codes))
            and all(code in _LENGTH_CODES or code == _FORMAT_UNSUPPORTED
                    for code in run.codes)
            and not (run.skipped_busy or run.skipped_cap or run.skipped_other
                     or run.out_of_budget))
        if too_long_only:
            return "too_long"
        if not run.sent:
            if run.skipped_busy:
                return "busy"
            if run.skipped_cap and not run.skipped_other and not run.out_of_budget:
                return "cap_reached"
            return self._offline_reason(candidates)
        if all(s == _INVALID_OUTPUT for s in run.sent):
            return "invalid_output"
        return self._offline_reason(candidates)

    def _attempt(self, run: _Run, c: _Candidate, rung: str | None
                 ) -> tuple[AIResult | None, str | None, str | None]:
        """One attempt at `c` on structured-output `rung`. Returns (result,
        None, None) on success, (None, status, error_code) after a sent
        attempt failed or the size check refused `c` (status None), (None,
        None, None) when nothing was sent for another reason. Raises _Stop
        to end the run."""
        if run.deadline - self._clock() < RESERVE_WAIT_S + MIN_ATTEMPT_S:
            run.out_of_budget = True
            return None, None, None
        # A task with needs is measured once its blocks exist (below).
        early = not run.task.needs
        budget = self._output_budget(run, c, rung) if early else None
        if early and budget is None:
            # Before the breaker, the slot and the lookup: no count, no I/O
            # but the skip's row (which this budget check left room for).
            return self._too_long(run, c)
        gate = self.breaker.admit(c.id, c.fingerprint)
        if gate is None:
            run.skipped_other = True
            return None, None, None
        recorded = False
        try:
            slot = self._provider_slot(c)
            if not self._acquire(slot, run):
                run.skipped_busy = True
                return None, None, None
            try:
                remaining = run.deadline - self._clock()
                if remaining < RESERVE_WAIT_S + MIN_ATTEMPT_S:
                    # Not enough for the reservation's worst wait plus an
                    # attempt: reserve nothing.
                    run.out_of_budget = True
                    return None, None, None
                endpoint, recorded = self._verify(run, c)
                if endpoint is None:
                    return None, None, None
                if run.deadline - self._clock() < RESERVE_WAIT_S + MIN_ATTEMPT_S:
                    # The lookup took what the reservation needed.
                    run.out_of_budget = True
                    return None, None, None
                locality = _locality(endpoint, c.provider)
                task = run.task
                if task.privacy == PERSONAL:
                    if locality != "local":
                        # §3.3: never, as candidates are confirmed; if it
                        # were, nothing household is read and nothing is sent.
                        run.skipped_other = True
                        return None, None, None
                    endpoint = self._verify_local(run, c, endpoint)
                    if endpoint is None:
                        return None, None, None
                if not early:
                    # Pull-only context (module docstring, step 4): read
                    # now, after this attempt's check and verify_local,
                    # never before (needs imply PERSONAL: ai.registry).
                    run.context = self._blocks(task.needs, run.inputs)
                    task = task.with_context(run.context)
                    budget = self._output_budget(run, c, rung, task)
                    if budget is None:
                        return self._too_long(run, c)
                try:
                    request, parse = c.adapter.prepare_attempt(
                        self._spec(run, c, rung, budget, task))
                except ProviderError as e:  # a key or model id that cannot be valid
                    self.breaker.record(c.id, c.fingerprint, e.breaker)
                    recorded = True
                    run.skipped_other = True
                    log.warning("ai run %s: provider %s not usable (%s)",
                                run.run_id, c.id, e.code)
                    return None, None, None
                reserving = self._clock()
                call_id = self._reserve(run, c, locality)
                if call_id is None:
                    return None, None, None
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
                    return None, None, None
                status, code, recorded_now, result = self._exchange(
                    run, c, call_id, request, parse, rung, remaining, endpoint,
                    locality, reduced=budget < run.task.max_output_tokens)
                recorded = recorded_now
                return result, status, code
            finally:
                slot.release()
        finally:
            if gate == Breaker.PROBE and not recorded:
                self.breaker.release(c.id, c.fingerprint)

    def _reserve(self, run: _Run, c: _Candidate, locality: str) -> int | None:
        """The attempt's write-ahead row, settling the run's previous failed
        attempt in the same transaction. `locality` is this attempt's
        verdict (_locality), which store.reserve checks against the stored
        row. None: skip this provider."""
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
                locality=locality,
                model=c.model,
                task_cap=run.task.daily_cap,
                cap_tasks=run.task.cap_tasks,  # a shared count (§3.5)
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
                  request: HTTPRequest, parse: Callable[[Any], Reply],
                  rung: str | None, remaining: float,
                  endpoint: _boundary.Classification, locality: str,
                  reduced: bool = False
                  ) -> tuple[str | None, str | None, bool, AIResult | None]:
        """Send, parse, accept. Returns (status, error_code, breaker
        recorded, result); the error_code of a reply cut at a `reduced`
        output limit is _LENGTH_CUT (the row keeps `max_tokens`). The row
        `call_id` is finished here when ok, else left to the run as
        `pending` (finished by the next reservation or the run's end)."""
        task = run.task
        began = self._clock()
        attempt_s = min(float(task.attempt_timeout_s), remaining)
        timeouts = Timeouts.for_attempt(
            attempt_s, connect_s=CONNECT_TIMEOUT_S[endpoint.address_class])
        reply: Reply | None = None
        try:
            body = self._send(request, privacy=task.privacy, timeouts=timeouts,
                              endpoint=endpoint, refine=c.adapter.refine,
                              transport=self._http_transport)
            reply = parse(body)
            data = task.parse(reply.text, run.inputs)
        except ProviderError as e:
            if e.code == _FORMAT_UNSUPPORTED and not self._has_lower_rung(c.adapter, rung):
                # No rung below (the prompt rung names no response_format):
                # an echoing server, or a rejection the ladder cannot fix.
                # A plain bad request, counted by the breaker (module
                # docstring, Structured-output ladder).
                e = ProviderError("bad_request", http_status=e.http_status,
                                  input_tokens=e.input_tokens,
                                  output_tokens=e.output_tokens)
            if reply is None:  # the adapter refused a reply that arrived
                in_t, out_t = e.input_tokens, e.output_tokens
            else:
                in_t, out_t = reply.input_tokens, reply.output_tokens
            self._failed(run, c, call_id, began, e.status, e.code, in_t, out_t)
            self.breaker.record(c.id, c.fingerprint, e.breaker)
            if e.code == _REDIRECT and locality == "local":
                # §3.3: a confirmed provider answering 3xx is drift (module
                # docstring, Address check).
                self._mark_drift(c.provider, "redirect from a confirmed provider", run)
            code = e.code
            if code == "max_tokens" and reduced:
                code = run.codes[-1] = _LENGTH_CUT  # a length failure (docstring)
            return e.status, code, True, None
        except InvalidOutput as e:
            code = ("check_" if isinstance(e, _registry.CheckFailed) else "schema_") + e.reason
            # An adapter's parse may raise it too (no Reply yet: no tokens).
            self._failed(run, c, call_id, began, _INVALID_OUTPUT, code,
                         None if reply is None else reply.input_tokens,
                         None if reply is None else reply.output_tokens)
            self.breaker.record(c.id, c.fingerprint, None)  # it answered
            return _INVALID_OUTPUT, code, True, None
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
        return "ok", None, True, AIResult(
            data=data,
            task=task.name,
            privacy=task.privacy,
            provider_label=c.provider.label,
            provider_kind=c.provider.kind,
            locality=locality,
            model=c.model,
            run_id=run.run_id,
            duration_ms=_ms(now - run.started),
        )

    def _failed(self, run: _Run, c: _Candidate, call_id: int, began: float,
                status: str, code: str, input_tokens: int | None,
                output_tokens: int | None) -> None:
        run.sent.append(status)
        run.codes.append(code)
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


def _locality(endpoint: _boundary.Classification, p: store.Provider) -> str:
    """The `ai_calls.locality` of an attempt, from this attempt's verdict:
    'hosted', or for a private endpoint 'local' when the owner confirmed
    the provider for the URL it has (store.Provider.confirmed), else
    'private'. store.reserve compares it with the stored row."""
    if endpoint.address_class != _boundary.PRIVATE:
        return "hosted"
    return "local" if p.confirmed else "private"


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


def run(task: str, /, *, allow_hosted: bool = True, **inputs: Any) -> AIResult:
    """Run registered task `task` with its declared inputs (§3.1);
    `allow_hosted=False`: private providers only (module docstring, step 3)."""
    return default_router().run(task, inputs, allow_hosted=allow_hosted)


def available(task: str, *, allow_hosted: bool = True) -> Availability:
    """Whether `task` can be tried now, without network I/O (§3.4);
    `allow_hosted=False`: on a private provider (module docstring, step 3)."""
    return default_router().available(task, allow_hosted=allow_hosted)
