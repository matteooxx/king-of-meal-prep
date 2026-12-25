# King of Meal Prep Handbook

This is the source-of-truth handbook for developing, operating, backing up,
upgrading, and recovering King of Meal Prep.

## 1. Product Boundary

King of Meal Prep is a single-household application with no sign-in: the
network it listens on is its access boundary (section 6). It combines:

- profile-based calorie and macro targets;
- weekly meal planning and training-day adjustments;
- recipe import, editing, translation, and generation;
- pantry quantities with normalized units;
- explicit prepared-portion inventory;
- cooking, undo, and meal history;
- future shopping demand;
- barcode and receipt capture;
- durable recognition review and purchase-price history;
- nutrition provenance and confidence;
- portable exports and encrypted full backups.

It is intentionally not multi-user, social, public-facing, or a medical
nutrition system.

## 2. Architecture

```text
Browser / installed PWA
        |
        | HTTPS through a private reverse proxy
        v
Gunicorn (one process, eight gthread threads)
        |
        +-- Flask routes and validation
        +-- domain services and planners
        +-- SQLite application database (read/write)
        +-- SQLite nutrition index (read-only)
        +-- AI layer (ai/), optional AI providers (Gemini, OpenAI-compatible servers)
        +-- AI nutrition worker (one background thread, nutrition/ai_worker.py)
```

The reference container runs as UID/GID `1000:1000`, drops all capabilities,
uses `no-new-privileges`, and has a read-only root filesystem. Only the runtime
directory and temporary filesystem are writable.

### Source Layout

| Path | Responsibility |
| --- | --- |
| `app.py` | Flask pages, API routes, request validation, headers, health |
| `db.py` | schema, migrations, settings, connection and transaction layer |
| `meal_service.py` | guarded cook/undo and meal-slot transitions |
| `prepared.py` | prepared batches and reversible movement ledger |
| `planner/solver.py` | proposal generation, scoring, optimistic commit |
| `pantry/dao.py` | pantry stock and reversible consumption |
| `pantry/units.py` | canonical identity and unit conversion |
| `recipes/` | recipe persistence, scrape, safe fetch, AI page import, text import |
| `ai/` | AI layer: registry, schema check, call log and caps, router, address boundary, transport, Gemini and OpenAI-compatible adapters, tasks |
| `barcodes/` | GTIN validation, Open Food Facts parsing, lookup and cache |
| `recognition.py` | durable unknown-barcode, product-photo, and OCR review |
| `receipts.py` | receipt parsing, reconciliation, pantry commit, price history |
| `image_processing.py` | bounded image decoding and metadata-free JPEG storage |
| `data_portability.py` | portable exports and encrypted backup validation |
| `nutrition/` | nutrition resolution, dataset bootstrap, the AI nutrition fill pass (`ai_fill.py`) and its background worker (`ai_worker.py`) |
| `gunicorn.conf.py` | Gunicorn hooks: start and stop the AI nutrition worker in the serving process |
| `i18n/` | English-to-Italian static dictionary and optional AI translation |
| `settings.py` | secret environment persistence and runtime settings |
| `static/`, `templates/` | browser UI and PWA assets |
| `scripts/` | setup, health, nutrition refresh, TrueNAS integration |
| `tests/` | isolated correctness and security regression tests |
| `.github/workflows/ci.yml` | GitHub tests, audit, JavaScript checks, image build |

## 3. Persistent Data

Source and state have different lifecycles and must remain separate.

```text
runtime/
  app.env             secrets and process configuration, mode 0600
  app.env.lock        settings write lock
  .env-changed        settings synchronization marker
  data.db             application data, mode 0600
  data.db-wal
  data.db-shm
  backups/            pre-migration backups and short-lived download staging

datasets/
  nutrition.db        replaceable read-only nutrition index
```

Never copy `runtime/` or `datasets/` into a source archive, image layer, Git
commit, CI artifact, issue, or screenshot.

### Application Schema

The SQLite schema version is `10`. Version `10` (4.2.0) adds the nutrition
provenance of the AI nutrition pass (see Nutrition Provenance and AI).
`recipe_ingredients` gains `nutrition_key` (the dataset entry the numbers
came from, or NULL; `ingredient_key` stays the pantry and shopping
identity), `nutrition_grams` (the grams the numbers were scaled by),
`grams_estimated` (`0` or `1`: those grams were estimated, for nutrition
only) and `nutrition_picked` (`0` or `1`: the owner picked the dataset
entry), and its `nutrition_source` check accepts `ai`. `recipes` gains
`nutrition_ai_pending_at` (the recipe waits for a pass),
`nutrition_ai_done_at`, `nutrition_ai_attempted_at`, `nutrition_ai_attempts`
(consecutive passes that failed: the AI or the nutrition index could not be
used, or the pass raised an error; never below `0`) and `nutrition_ai_error`
(`unavailable` or `invalid_answer`, NULL after a pass that writes). The
migration from `9` runs on the first start, after the usual
`data.db.pre-v9-to-v10.<timestamp>` backup: it rebuilds `recipe_ingredients`
with every row, id and value unchanged (the new columns take their defaults)
and marks every recipe that is not archived as pending, which is the one-off
backfill. 4.1.x did not record picks: a dataset entry picked before 4.2.0 is
stored with basis `user_selected`, as every matched line saved from the
review was, so the migration leaves `nutrition_picked = 0` and the AI pass
may replace that entry; picking it again protects it. Owner-typed values are
not affected. Rollback: 4.1.x refuses a version `10` database ("database
schema v10 is newer than application v9"), so going back to it needs the
stopped backup taken before the deploy (Safe Sequence, step 2); anything
written after the deploy is lost with it.

Version `9` adds `ai_providers` and
`ai_calls`, replaces `llm_calls` (its rows become `ai_calls` rows, status
unchanged), moves a hand-set `gemini_daily_caps` setting onto the Gemini
provider row and renames the translation source `gemini` to `ai`. Version `8` removes what only the former
sign-in used: the `reset_tokens` table and the `auth_epoch` and
`public_base_url` settings. Version `7` added durable per-100 g
nutrition columns (`ean`, `kcal_100g`, `protein_100g`, `carbs_100g`,
`fat_100g`, `fiber_100g`, `nutrition_source`, `nutrition_confidence`,
`nutrition_basis`) to `pantry_items`, and traceable pantry-food logging
columns (`pantry_item_id`, `food_quantity`, `food_unit`, and the same
nutrition provenance trio) to `ad_hoc_meals`. The migration backfills pantry
nutrition from cached barcode profiles and clears unreproducible recipe-level
macro subtotals so incomplete nutrition reads as missing rather than zero.

Profile and configuration:

- `user_profile`
- `preferences`
- `settings_kv`

Recipes and nutrition:

- `recipes`
- `recipe_ingredients`
- `recipe_feedback`
- `translations`
- `user_barcodes`
- `barcode_cache`
- `recognition_inbox`
- `receipt_imports`
- `receipt_items`
- `price_history`
- `ai_providers`
- `ai_calls`

Planning and history:

- `meal_plan`
- `plan_weeks`
- `plan_proposals`
- `ad_hoc_meals`
- `cook_events`

Inventory and compensation:

- `pantry_items`
- `pantry_movements`
- `prepared_batches`
- `prepared_movements`
- `shopping_checks`

Maintenance:

- `migration_history`

SQLite uses WAL mode, foreign keys, a five-second busy timeout, and one
connection per Gunicorn thread. Multi-step state changes use `BEGIN IMMEDIATE`.
Nested transactions are rejected.

## 4. Domain Invariants

These rules are compatibility contracts. Changes require tests and migration
notes.

### Recipe Yield

`recipes.servings` is the yield of one full ingredient list. A recipe yielding
four portions consumes its ingredient list once when four portions are
prepared. Preparing two portions consumes half of that list.

`meal_plan.servings` is the number of portions eaten for that slot. Recipe
macros are per portion and are multiplied by this number in plan/log views.

### Cooking

A cook transition requires an idempotency key. Repeating the same key returns
the existing event without deducting inventory twice.

Fresh mode:

1. Determine portions prepared.
2. Scale raw ingredient use by recipe yield.
3. Consume pantry stock and record movements.
4. Count portions eaten now.
5. Create a prepared batch for the surplus.

Prepared mode:

1. Verify enough unexpired, undiscarded portions exist.
2. Consume oldest-expiring batches first.
3. Record prepared movements.
4. Do not consume raw pantry ingredients.

Undo is compensating, not destructive. It reverses recorded movements while
preserving unrelated later edits. An originating fresh cook cannot be undone
after its stored portions were consumed or manually changed until dependent
uses are undone.

Fresh meals can enter `/recipes/<id>/cook`, which scales ingredient quantities
to the selected batch, presents one step at a time, detects durations for local
timers, and requests the browser Screen Wake Lock when available. Step,
ingredient, timer, and batch state remain browser-local and are cleared after a
successful cook. The final action still uses the same idempotent
`meal_service.patch_slot` transition; guided mode is not a second cook path.

Recipe feedback is one current household opinion per recipe:

- `rating` is nullable or an integer from 1 through 5;
- `preference` is `neutral`, `make_again`, or `avoid`;
- completion prompts are optional and recipe detail remains editable.

Feedback is adherence-neutral: skipping the prompt has no penalty. An explicit
`avoid` is a planner exclusion. Ratings and `make_again` only adjust ranking
among otherwise eligible recipes and never bypass allergies, equipment, time,
rotation, or meal-slot constraints.

### Pantry

Identity is an exact canonical key, never a substring match. Arithmetic uses:

- grams for mass;
- millilitres for volume;
- pieces for count.

The original display unit remains available for the UI. Unknown names receive
a stable name-derived key, so unrelated ingredients never collapse into one
stock item.

Raw pantry items may also have an optional fixed canonical portion size. When
the user splits `400 g` into two portions, the row retains `400 g` as its
authoritative stock and stores a `200 g` planned portion size. Remaining
portions are derived as current stock divided by that size:

- consuming one planned portion subtracts `200 g`;
- a recipe consuming `100 g` leaves `300 g`, displayed as `1.5` portions;
- undoing that recipe restores the quantity and therefore the portion count;
- editing the split recalculates the portion size from the current quantity;
- clearing the split returns the row to quantity-only tracking.

The final consume action uses the smaller of one planned portion and the actual
remainder. Portion metadata does not create duplicate pantry rows or alter
expiry, shopping, or canonical-unit calculations.

### Barcode Lookup

Barcode input accepts 6-32 digits with optional spaces or hyphens. Standard
GTIN-8, UPC-A/GTIN-12, EAN-13, and GTIN-14 values must pass their check digit.
Equivalent zero-padded GTIN forms share one canonical 14-digit identity.

Lookup order is:

1. a user-reviewed `user_barcodes` override;
2. the bundled read-only nutrition index;
3. a fresh local `barcode_cache` entry;
4. Open Food Facts when `barcode_online_lookup` is enabled.

Successful online results are cached for 90 days. Not-found results are cached
for 24 hours to avoid repeated provider calls. An expired positive result may
be used during an Open Food Facts outage, but a definitive provider miss
replaces it. Saving a scanned item records its reviewed name, package quantity,
and unit locally; that override wins on later scans and across equivalent GTIN
representations.

The route is limited to 30 requests per minute. Online responses have a
six-second network timeout and a 512 KiB decoded-body limit; redirects and
environment proxies are disabled.

### Recognition Inbox

`recognition_inbox` is the durable review queue for:

- valid barcodes that miss locally and, when enabled, on Open Food Facts;
- barcode lookups that cannot reach Open Food Facts;
- product photos captured without a barcode;
- uncertain receipt lines.

One open row exists per canonical barcode. Repeated misses update that row and
increment `attempt_count`; they do not create an unbounded duplicate queue.
Resolving a barcode stores the reviewed package name, quantity, and unit in
`user_barcodes`. Resolving a receipt line updates that line before receipt
commit. Dismiss and resolve are terminal states retained for auditability.

Uploaded JPEG, PNG, and WebP files are limited to 8 MiB and 20 million pixels.
They are decoded, orientation-normalized, converted to RGB, resized to at most
1200 pixels on the longest side, re-encoded as a JPEG of at most 1 MiB, and
stored without source metadata. Photos remain private application data. The
Open Food Facts link opens a product page; the app does not upload the photo or
household data.

### Receipt Reconciliation

A receipt upload creates a persistent `receipt_imports` review session and
`receipt_items` candidates. Tesseract runs for at most 30 seconds with English
and Italian language data. Common total, payment, tax, discount, loyalty,
header, and footer lines are removed before candidate creation.

Every candidate must be reviewed as one of:

- `add`: create a new pantry item;
- `merge`: add a compatible amount to the matched active pantry item;
- `skip`: retain the line without changing pantry inventory.

Likely duplicate lines default to `skip`. Commit verifies that the complete,
unchanged set of line IDs was submitted and applies every pantry update and
price record in one `BEGIN IMMEDIATE` transaction. Any conflict rolls back the
whole receipt. Repeating a successful commit is idempotent.

`price_history` stores the reviewed line total and unit price. A receipt detail
shows the most recent earlier price for the same canonical ingredient and only
computes a delta when the units match. The current receipt is excluded from its
own "previous price" comparison.

### Nutrition Provenance

Recipe ingredients, receipt lines, and recognition items store:

- `nutrition_source`: `usda`, `off`, `user`, `manual`, or `unknown`, and for
  recipe ingredients also `ai` (an AI estimate);
- `nutrition_confidence`: `high`, `medium`, `low`, or `unknown`;
- `nutrition_basis`: the exact, prefix, all-words, substring, barcode,
  user-selection, manual-entry, migration, or no-match reason, and for a
  recipe line filled by the AI pass `ai_mapped_exact_name`,
  `ai_mapped_by_name` or `ai_estimate` (4.2.0 also had
  `ai_mapped_checked`; 4.3.0 no longer writes it).

Exact USDA matches with convertible amounts are normally high confidence.
Fuzzy USDA and complete Open Food Facts matches are medium; broader,
incomplete, or manually overridden estimates are low. An unconvertible amount
or missing dataset match is unknown. Recipe detail uses the lowest ingredient
confidence as its aggregate and reports how many ingredients are sourced.
Confidence describes traceability and match quality, not medical accuracy.

Recipe ingredients also carry the 4.2.0 provenance columns (Application
Schema). The recipe page shows one badge per line: "USDA", "Open Food
Facts", "AI estimate" (source `ai`), or "Manual" for owner-typed values
(`user`, or `manual` with at least one value). A `manual` line with no
values is what a save stores for an ingredient it could not match; it gets
no "Manual" badge and the AI pass may fill it. A line whose numbers come
from a dataset entry matched by the AI pass shows that entry's name next
to the badge, so a wrong match can be seen and corrected with the picker.
When `grams_estimated` is set the page adds "≈ N g (estimate)": the AI
estimated the amount for nutrition only, and `quantity` and `unit` stay as
the owner wrote them, so pantry deduction and the shopping list never use
it. A dataset entry the owner picks in the ingredient review is sent as
`nutrition_picked: true` and stored as `nutrition_picked = 1`; the AI pass
never fills a picked line or an owner-typed one.

A recipe save keeps what the owner did not change
(`nutrition.ai_fill.keep_provenance`, run before the save's nutrition
summary, and by the ingredient preview when it is given a `recipe_id`). A
saved line is a stored line when that stored line, not yet matched, has the
same display name, amount, unit and ingredient key (each stored line matches
one saved line, in position order). It says nothing new when its values,
source and basis are what the resolver gives now (what the edit form sends:
it resolves its rows again through the preview), or when its values and
source are the stored ones (as a GET returned them). Such a line keeps the
stored values and every provenance column when the stored line was filled by
the AI pass, is picked, or holds owner-typed values. So an unchanged re-send
keeps owner-typed values, AI-filled lines and picks; explicit different
values replace them, and any other line is resolved as before and loses the
AI columns and the pick (changing a picked line's name, amount or unit is
the usual way a pick is dropped), so the next pass treats it as new. A pick also
survives the edit form's raw-text view: a line that sends no ingredient key
and matched no stored line by its full identity is matched to a picked
stored line with the same name, amount and unit, and keeps the pick and its
key when it says nothing new. A line picked anew in the same save is stored
as the new pick.

A request cannot store its own values under an AI label. A payload
`nutrition_basis` that starts with `ai_` is replaced (`imported_profile`
for a line sent with values and source `usda` or `off`), and a line sent
with values and any source other than `usda` or `off`, `ai` included, is
stored as `user` / `user_entered`. Only the carry-over above keeps an `ai`
source or an `ai_*` basis, and a new recipe never has one before its first
AI pass.

### Planner

Planning is a two-step optimistic workflow:

1. `proposal` computes without changing the saved plan.
2. `commit` succeeds only if the week version still matches.

Manual, cooked, and locked slots are preserved when configured. Scoring
considers macro fit at the selected serving count, pantry overlap, rotation,
time/equipment constraints, favorites, training targets, prepared portions,
and recipe feedback. Each generated proposal item includes concise reasons
(at most four) such as prepared availability, pantry fit, target fit, rating,
preference, speed, or rotation. The rules below hold for every proposal and
for Swap, which shares the same candidate ranking (`rank_slot`).

**Household clock.** `clock.py` answers "what day is it" everywhere (planner,
shopping window, pantry expiry buckets, prepared batches, default dates) as
the date in the `timezone` setting, falling back to `Europe/Dublin` when the
setting is missing or invalid. Timestamps stay UTC. A proposal records the
household date it was made on (`planned_on`); the planner never plans a day
before today, and `commit` refuses a proposal made on another household date
(`422`, "proposal expired; generate a new one"), because the past days and
the prepared portions lent to later picks depended on that date. Commit never
writes or clears a past day, whatever the payload says. Tests move the clock
by patching `clock._utcnow`.

**Allergies and dislikes.** Each ingredient line is matched through three
strings: `ingredient_key`, `display_name`, and `display_name_it`, so an
`off:`-keyed line is caught by its name. Text is folded first (case, accents,
invisible characters, and punctuation removed; a key's namespace prefix such
as `off:` or `name:` is not matched). Allergy terms match as substrings
(`egg` matches `eggs` and also `eggplant`: over-blocking is accepted). Dislike
terms match whole words with simple plurals (`pea` matches `peas`, not
`pear`; `tomato` matches `tomatoes`, `berry` matches `berries`). Irregular
plurals, synonyms, and other languages are not matched. The matcher is one
function (`term_hits`) used by planning and by
`GET /api/preferences/term-matches`, which Settings shows under the two
lists, so the view and the planner cannot disagree. **This is a planning
filter, not a medical safeguard.** The sentence is shown in Settings next to
the allergy list.

**Allergy exceptions.** The `allergy_exceptions` setting is
`{"<recipe_id>": ["<allergy term>", ...]}`. An exception lifts that term for
that saved recipe only; other terms still block it, and dislikes are never
lifted. The recipe must exist when the exception is written (archived recipes
keep theirs) and each term must be a current allergy term; terms are stored
in lowercase; limits are 50 recipes and 20 terms per recipe. Removing an
allergy term through `PATCH /api/settings/preferences` drops its exceptions
in the same transaction, and a stale entry that is still found lifts nothing.
A pick through an exception carries the reason `allowed by exception: <term>`.
Exceptions never apply to recipes that are not saved.

**Unknown nutrition.** `recipes.kcal` and `protein_g` stay `NULL` when
unknown and are never read as 0. Each macro is scored on its own: an unknown
macro has the relative error 1, a known one is scored as usual. A proposed
item carries `kcal`/`protein_g` as `null` plus a `nutrition_note`
(`nutrition unknown`, or `nutrition incomplete (n of m ingredients)`), and the
UI prints "—".

**Slots to plan.** `planner_slots` maps each weekday (`mon`..`sun`) to the
slots the planner fills (default: all four every day; all seven weekdays must
be given, an empty list plans nothing that day). A slot that is not planned,
or a past day, is never emitted as `None`: an existing row is emitted
`preserved` with the reason `past` or `not planned`, and an empty one is left
out. A planned slot with nothing eligible is an explicit item with
`empty: true`, the count of candidates per exclusion kind (`excluded`), and a
one-line `hint` for the largest kind. When nothing is eligible only because
of rotation, the best such recipe is picked and flagged `repeat` (reason
"repeat — nothing else fits this slot"); a favourite under
`max_once_per_week` that is already planned is never a repeat (the weekly
limit wins). Each slot has a base target; a switched-off slot's share is
spread over the day's planned slots in proportion to their shares.

**Running daily balance.** Every kept row of the day with known nutrition
counts (any slot, any position), and each fresh pick's error against its
slot's target is spread over the day's later unfilled slots, so the targets
the open slots are scored against sum to the day's total minus what is
already kept or picked. An unknown macro moves nothing; a skipped row counts
as 0. A target shown or scored never goes below 0.

**Rotation.** Measured from the planned day, not from today: a recipe is
recent on day *d* when it was last cooked after *d* minus
`rotation_window_days` (the boundary day itself is not recent). Recipes
already planned in the same run are excluded the same way; a favourite may
bypass this according to `favorites_bypass_mode`, and a recipe is offered
once per day.

**Prepared portions.** Portions are dated lots, never one undated total. A
real batch is usable from today until its `expires_on` (none: never
expires). A fresh pick of a recipe that makes more than the servings eaten
adds a virtual lot usable from the next day, expiring after
`prepared_shelf_life_days`. Draws take chilled before frozen, then earliest
expiry, then oldest, and are all or nothing: a meal eats prepared portions
or is cooked fresh. Kept future rows (preserved, manual, locked, not yet
cooked) and Swap's other rows draw real portions before any pick is ranked.
The shopping list allocates the same lots by date; there, a fresh cook's
surplus is usable from the same day, so a later meal that day is served
from it.

**Pantry use.** Overlap is the share of a recipe's non-optional lines whose
batch quantity (servings divided by yield, in canonical units) is covered by
pantry stock not claimed earlier. The planner works on a virtual pantry,
depleted first by the kept future rows and then by each fresh pick. A line
with no stock in its unit dimension falls back to "the key is in stock", and
claims nothing. A recipe that would use stock expiring within the planned
week gets a bonus scaled by the share of that stock row it would use
(reason `uses <name> before <weekday>`), and none from rows that expired
before the day or that earlier picks already claimed.

**Totals.** Proposal review and Week show kcal and protein per day and per
week against targets (`totals` in `GET /api/plan/week`, in the proposal, and
in the commit response). Only known values are summed; unknowns are counted
as "n of m known" and never added as 0.

**Swap.** `GET /api/plan/<date>/<slot>/alternatives` lists up to five
alternatives for one slot of the saved week through `rank_slot`, with the same
allergy, exception, dislike, equipment, time, rotation, and favourite rules,
prepared portions, and pantry. It never lists the slot's own recipe. It
answers `422` for a past day, a cooked row (undo it first), or a switched-off
slot with no row. Choosing one is the existing `PATCH /api/plan/<date>/<slot>`
(origin `manual`), which answers `409` if the slot changed since it was
listed; the Week page then reloads.

**Stale plans.** Generating a proposal (`POST /api/plan/week/proposal`)
answers `409` if the week changed while it was generated. `commit` answers
`409` when the week's version changed since the proposal or a non-replaceable
row appeared, and `422` when the proposal is unknown, older than 15 minutes, made
on another household date, or carries a version that does not match.

Settings the planner reads: `planner_slots`, `allergy_exceptions`,
`rotation_window_days`, `cook_time_budget_min`, `slot_kcal_split`,
`favorites_bypass_mode`, `default_servings`, `leftover_behavior`,
`weekday_set`, `prepared_shelf_life_days`, `timezone`, and the allergies,
dislikes, favourites, and equipment in preferences. All are edited through
`PATCH /api/settings/kv/<key>` (validation failures answer `422`).

A committed fixture week (`tests/test_z_planner_fixture_week.py`) holds the
exact picks for a small invented household as a table, so a change to the
planner that moves picks shows up as a diff in review. Its docstring says how
to update it on purpose.

### Shopping

Shopping includes only future planned/substituted meals. It:

1. sums planned portions per recipe;
2. subtracts usable prepared portions;
3. rounds remaining raw demand up to whole recipe batches;
4. converts ingredients to canonical units;
5. subtracts pantry stock;
6. groups the missing amount by aisle.

Optional ingredients are excluded unless the setting enables them. Checked
state is stored by week and canonical item key. The browser queues check
changes while offline and synchronizes them when connectivity returns.

## 5. HTTP Surface

Pages:

- `/today`, `/week`, `/log`
- `/recipes`, `/recipes/<id>`, `/recipes/<id>/cook`
- `/pantry`, `/shopping`, `/scan`
- `/settings`, `/setup`

API groups:

- `/api/csrf-token`
- `/api/settings/*`
- `/api/recipes/*`
- `/api/pantry/*`, `/api/pantry/<id>/consume-portion`,
  `/api/pantry/from-barcode`, `/api/prepared/*`
- `/api/plan/*`, `/api/log/*`
- `GET /api/preferences/term-matches`: per allergy and dislike term, the
  recipes it excludes, the exceptions in force, and the planning-filter notice
- `GET /api/plan/<date>/<slot>/alternatives`: Swap alternatives for one slot
- `GET /api/plan/week` and `POST /api/plan/week/commit` also return `totals`;
  proposals carry `totals`, `planned_on`, `empty` items with `excluded` and
  `hint`, and `null` nutrition when unknown
- `/api/shopping/*`
- `/api/scan/receipt`, `/api/receipts/*`
- `/api/recognition-inbox/*`
- `/api/data/export.json`, `/api/data/export.csv.zip`
- `/api/data/backup`, `/api/data/backup/validate`
- `GET /api/ai/status`: per task, `ready`, `offline` or `off` with a fixed
  reason sentence and the provider it would use first, plus `generate_task`
  (the task "Generate with AI" would run now); no network access
- `GET /api/ai/usage`: AI activity for today, 7 days and 30 days (UTC days),
  grouped by task, provider, locality, privacy and status; `ledger`, the same
  windows grouped by privacy, locality and whether anything was sent, each
  group with a fixed label; plus each task's daily cap and each provider's
  cap and use per model role
- `GET /api/ai/providers` (the providers with `rung`, `context_tokens`,
  `context_tokens_set`, `context_tokens_default`, the kinds that can be added,
  `suggested_daily_cap` and `context_tokens_min`); `POST /api/ai/providers`
  (add, 30 an hour); `PATCH /api/ai/providers/<id>` (label, base URL, enabled,
  priority, models, daily caps, context figure and `key`: a string sets it,
  `null` removes it; 60 an hour); `DELETE /api/ai/providers/<id>` (30 an
  hour); `POST /api/ai/providers/order` (`{"ids": [...]}`, 60 an hour);
  `POST /api/ai/providers/<id>/test` (saved provider and saved key only, 10 an
  hour). A refused change answers `400` with `{error, field}`. Keys are never
  returned: only `{set, length}`. While setup is unfinished only `GET` and
  `POST /api/ai/providers`, `PATCH /api/ai/providers/<id>` and the Test are
  allowed
- `POST /api/ai/providers/<id>/confirm-local` and `DELETE` on the same route
  (30 an hour each): confirm a private provider as local, or revoke it.
  Refused for Gemini, for a provider with a `boundary_violation_at` mark and
  for any class but private. The provider view carries `local_confirmed` and
  `local_confirmed_at`. Neither is allowed while setup is unfinished
- `GET /api/ai/context-preview` (60 an hour): the household blocks a
  personal task would send; `days` (recent meals, default 7) and
  `week_start` (week plan, default this week) are optional, a receipt only
  with `receipt_id`. It reads the database only and sends nothing
- `POST /api/ai/providers/<id>/self-test` (10 an hour, 20 a day): "Test with
  household data", for a provider confirmed as local only (`409` otherwise)
- `/api/recipes/generate` (10 an hour), `/api/recipes/from-url` (30 an hour)
- `GET /api/recipes/<id>` also returns, per ingredient, the 4.2.0 provenance
  columns and `nutrition_match_name` (the nutrition index name of the
  line's `nutrition_key`, `null` when there is none or the index cannot be
  read), the recipe's `nutrition_ai_*` columns, and `nutrition_ai`:
  `pending` (the recipe waits for an AI pass), `retrying` (pending after 3
  or more failed passes), `completes_in_background` (the pass can run now
  on a private provider) and `can_recalculate` (it can run now on any
  provider). Both readiness flags come from configuration only, without
  network access, and are `false` when availability cannot be determined
- `POST /api/recipes/<id>/nutrition/recalculate` (10 an hour): marks the
  recipe pending with a forced pass (every line the AI may fill, owner-typed
  and picked lines excepted) and wakes the worker with it first; that pass
  may use a hosted provider. It never waits for the AI: `202`
  `{"pending": true, "ai_ready": <bool>}`, where `ai_ready` says whether
  any provider could run the pass now (`false` with no AI; the recipe then
  stays pending). `404` for a missing or archived recipe; `503` with
  "Nutrition cannot be recalculated right now. Try again in a moment." when
  the pending mark cannot be written, and nothing is woken
- `POST /api/nutrition/ingredients/preview` takes an optional `recipe_id`
  (a positive integer, `422` otherwise; `404` for a missing or archived
  recipe): the lines the owner did not change come back as that recipe
  stores them, as its next `PATCH` will keep them (Nutrition Provenance)
- Removed in 4.0.0: `GET /api/llm/budget` (use `/api/ai/usage`),
  `POST /api/settings/test/gemini` (use `/api/ai/providers/<id>/test`),
  `PATCH /api/settings/secrets` (use `PATCH /api/ai/providers/<id>`) and the
  `env` field of `GET /api/settings`

`GET /health` returns readiness for both SQLite
databases plus the schema version. It returns `503` when either database is not
readable.

Every state-changing API request requires:

```text
X-Requested-With: XMLHttpRequest
X-CSRF-Token: <token returned by /api/csrf-token>
```

together with the session cookie that `/api/csrf-token` set. A write without
them answers `403`.

Unknown fields are rejected. Validation failures use HTTP `422`; stale or
invalid state transitions use `409`.

## 6. Access Boundary and Secrets

The app has no sign-in, no account, and no password. Every page and every API
route answers whoever can reach the port. Access is decided entirely outside
the app: a loopback bind, a private network of trusted devices, or a reverse
proxy that authenticates each request. Sign-in was removed in schema `8`
because the reference deployment is reachable only over a personal tailnet,
where it added moving parts without adding a boundary.

Two request checks remain, and they are what keeps a web page open in the
owner's browser from acting on the app:

- writes need `X-Requested-With` plus the per-session CSRF token. The token
  lives in a Flask session cookie that is HttpOnly and SameSite=Strict (and
  Secure with HSTS under HTTPS), signed with `SECRET_KEY`. The cookie
  identifies a browser session, not a person. No CORS header is sent, so
  another origin can neither read the token nor send the custom headers;
- requests for a host name outside `TRUSTED_HOSTS` are refused with `400`,
  which also stops DNS rebinding. Keep that list exact.

Secrets live in `runtime/app.env`. No route returns a secret value; AI provider
keys are reported only as whether one is set and its length. Updates are locked
and written atomically: a temporary file is filled, set to mode `0600`, then
renamed. The temporary file is created with the process umask, so the image runs
with `umask 077`; start the app with `umask 077` outside the container too.

## 7. External Data

### Nutrition Index

`nutrition.bootstrap` builds a separate SQLite index atomically. USDA provides
generic foods. Open Food Facts provides branded products and barcodes. The
Open Food Facts loader keeps named European products even when nutrition is
incomplete and indexes equivalent GTIN representations.

USDA-only setup:

```bash
KING_DATASETS=./datasets NUTRITION_DB=./datasets/nutrition.db \
  python -m nutrition.bootstrap --phase usda
```

Full setup:

```bash
KING_DATASETS=./datasets NUTRITION_DB=./datasets/nutrition.db \
  python -m nutrition.bootstrap
```

The full Open Food Facts export is very large. Run refreshes detached,
throttled, and with sufficient free disk. The builder writes
`nutrition.db.build`, validates integrity and minimum row counts, then replaces
the live index atomically.

An index built before 4.1.1 lacks the `(source, name)` index the lookups use.
The app still works without it, only slower. Add it without a rebuild, after
deploying 4.1.1:

```bash
NUTRITION_DB=./datasets/nutrition.db TMPDIR=/path/with/room \
  python -m nutrition.bootstrap --add-indexes
```

- Run it as the user that owns `nutrition.db` (the app's user). Another user
  is refused and nothing changes. Root is allowed: the new file is given
  back to the original owner and group, and it keeps its mode.
- It is idempotent: when every index exists it changes nothing.
- It never writes the live file, which the app reads as immutable. It copies
  the file to `nutrition.db.indexing`, builds the indexes there, checks
  integrity and row counts, then swaps the copy in atomically. The app
  reopens the new file on its next lookup.
- It needs free space next to the file for the copy: about the file's size
  plus a margin for the new index (tens of MB for about 800,000 rows).
- `TMPDIR` needs room for the index sort (a few tens of MB at that size).
- Do not run it during a refresh, which replaces the same file. Hold the
  refresh's lock while it runs, for example
  `flock -n /run/lock/<refresh-lock> python -m nutrition.bootstrap --add-indexes`.

### Online Barcode Lookup

When `barcode_online_lookup` is enabled and local lookup misses, the normalized
barcode is sent in an HTTPS request to `world.openfoodfacts.org`. For standard
GTINs, equivalent zero-padded representations may be tried in successive
requests. Open Food Facts can observe those values, request times, and the
deployment's public egress IP. No profile, pantry, recipe, meal-history,
credential, or account data is included. The setting is enabled by default and
can be disabled under Settings > Scanning.

An open unknown GTIN also receives a link to its Open Food Facts product page.
Following the link is a browser action and discloses the normal browser request
metadata to Open Food Facts. The app does not automatically submit the stored
photo, reviewed name, pantry state, or receipt.

### Recipe URLs

User-supplied URLs pass through `recipes.safe_fetch`. It permits HTTP/HTTPS
only, rejects URL credentials and non-global addresses, pins the validated IP,
revalidates every redirect, ignores proxy environment variables, limits body
size, and enforces per-hop and total timeouts.

### AI

AI is optional. Every call goes through the `ai/` package; only `ai/store.py`
and `ai/personal.py` import `db` (only `ai/router.py` imports `ai.personal`),
task builders import only the standard library and
`ai.registry`, and nothing outside `ai/` imports `ai.transport` or
`ai.adapters` (`tests/test_z_ai_boundary.py` enforces this and runs a canary
that household data never reaches a hosted request). A provider is Gemini or an
OpenAI-compatible server (for example Ollama), added, ordered and deleted in
Settings; keys live in `app.env` as `GEMINI_API_KEY` and
`AI_PROVIDER_<n>_API_KEY`, bound to the provider id. Six general tasks exist: `recipe_generate`
(5 runs a day), `recipe_import_page` (100 pages a day sent to AI import,
a valid "not a recipe" answer included; pages recipe-scrapers parses never
count), `translate_terms`, `ingredient_normalize` (a recipe's servings and
ingredient lines to English base foods and grams), `nutrition_pick` (English
base-food names and their numbered USDA entries to one entry number per food)
and `nutrition_estimate` (English base-food names to values per 100 g); the
last four have no task cap. Each attempt is logged in
`ai_calls` before the request is sent. A task cap counts runs with an attempt
started or succeeded; the provider's cap for a model role counts attempts
started or succeeded, and a failed attempt stops counting once closed
(Gemini starts at 1200 a day for the fast model and 40 for the quality
model). Each provider has an address class (private or hosted), decided from
its base URL when saved and again before every attempt; requests are pinned to
the addresses that attempt resolved, and a changed class marks the provider
and sends nothing (SECURITY.md, "AI Provider Privacy"). Providers are tried in
their set order and a failure falls back to the next enabled one. A provider
with a context figure (4096 for a private one unless set) is sent a request
only if the prompt and a useful answer fit; otherwise it is skipped, and when
that is the only obstacle the task answers `too_long`.

*Household data.* The six tasks above are general: they send no profile
measurements, pantry inventory, meal history or credentials. A personal task
is the only way household data leaves the database, and only to a provider
confirmed as local. The owner confirms a private provider in Settings
(`POST /api/ai/providers/<id>/confirm-local`); the confirmation is stored
with the base URL and holds only while the URL is unchanged. Drift ends it:
a class change, a refused address or a redirect clears the confirmation with
the mark, and a passing Test brings the provider back as private and
unconfirmed. `ai/personal.py` builds the blocks (pantry list, items expiring
soon, targets with weight, preferences with favourite recipes by name, recent
meals, the week plan, one receipt, none if it was discarded, with numbers
of 8 digits or more replaced by `[number]`). Only `ai/router.py` imports it,
and an attempt reads them only after `boundary.verify_local` passed for it
(the preview and the household test's empty-pantry check read them without
sending anything);
the transport sends a personal prompt only to the endpoint that returns. In
this release two personal tasks exist: `household_self_test` and
`recipe_generate_local`.

*Preview and test.* Settings > AI providers has "Preview household context"
(`GET /api/ai/context-preview`, last 7 days and this week by default, byte
for byte what a request carries, nothing sent) and, for a confirmed
provider, "Test with household data" (`POST /api/ai/providers/<id>/self-test`:
the pantry list and a question about its size, a fixed sentence back; an
empty pantry sends nothing and answers "Not tested").

*Typed recipe requests.* The switch `ai_generate_local_only` (off by default,
in the portable exports) makes `/api/recipes/generate` run
`recipe_generate_local`: the same prompt, schema and limits, as a personal
task, so the typed text goes only to a confirmed local provider or nowhere
(`local_ai_required`). The 5 a day cap is shared with `recipe_generate`. The
switch is read for every request; if it cannot be read the route answers
`503` and sends nothing. `generate_task` in `/api/ai/status` says which task
runs.

*Ledger.* `ledger` in `/api/ai/usage`, shown as "Where your data went" at the
top of AI activity, counts tries (one `ai_calls` row each) by privacy,
locality and whether anything was handed to a provider. A try that started or
failed counts as sent; a try stopped by the connection checks is labelled as
such, and a pair the code cannot write is shown first as unexpected.

*Nutrition matching (4.2.0, changed in 4.3.0).* The AI nutrition pass
(`nutrition/ai_fill.py`) fills the nutrition of recipe ingredient lines
through three general tasks, all of the fast role, with no task cap (bounded
by the provider's fast cap), a 60-second attempt and a 90-second total
deadline:

- `ingredient_normalize` receives the recipe's servings and its lines, each
  rebuilt as "quantity unit name" from the stored values, at most 6 lines
  a call, and returns per line an English base-food name (`food_en`), the
  line's grams for the whole recipe (above 0, at most 20000) and
  `grams_estimated`;
- `nutrition_pick` ("Food table matching" in Settings) receives, for the
  foods that have no exact USDA entry (step 1 below) and for which the app
  found entries, the English names and, for each, a numbered list of at most
  15 USDA entry names (each cut to 80 characters), at most 5 foods a call.
  It returns per food an entry number: 0 means none of them;
- `nutrition_estimate` receives the English names left after the pick, at
  most 6 a call, and returns per 100 g kcal (0 to 910), protein,
  carbohydrate, fat and fiber (0 to 100 each), with consistency checks
  between them.

A reply of the wrong length, out of order or out of range fails the whole
call. A pick reply is read by the food number it names, not by position; a
food it does not name clearly (not named, named twice with different
entries, or an entry outside its list) counts as unanswered. A reply that
answers fewer than half of its foods, or that does not answer the only food
of a call, is invalid (`check_too_few_answers` in AI activity). Any failed
call fails the pass: nothing is written and the recipe stays pending.

The pass sends only the lines it may fill: not picked, not owner-typed,
and, unless it is forced by Recalculate, not already filled by an earlier
pass. A recipe with no such line has its pending mark cleared without an
AI call. Grams are the owner's amount when it converts without a guess (a
mass, a volume whose food has a known density, a count with a typical piece
weight), else the household rule, otherwise the AI's. The household rule
applies when the unit (or, with no unit, the first word of the name) is a
spoon, glass or cup (cucchiaio, cucchiai, cucchiaino, cucchiaini, bicchiere,
bicchieri, tazza, tazze, glass, glasses, tsp, teaspoon, tbsp, tablespoon,
cup and plurals: 5, 15, 200 or 240 ml) and the AI's English name has a known
density: the grams are quantity x millilitres x density, not rounded, and
count as known (`grams_estimated` 0). A spoon of a food without a density
keeps the AI's grams. A line whose stored quantity is empty always has
`grams_estimated = 1`. The AI's English names are compared without case, and
each distinct food is looked up once per pass:

1. a USDA entry with exactly that name (case and spacing ignored) and kcal,
   protein, carbohydrate and fat values is taken as it is (basis
   `ai_mapped_exact_name`);
2. every other food gets a list of up to 15 USDA entries found by its
   words, with usable numbers (`nutrition.resolve.food_en_options`: entries
   named after the food first; processed entries left out when the name
   says no processing word and others remain; entries with a diet or
   special word the name lacks last) and goes to `nutrition_pick`. The entry picked is taken: basis `ai_mapped_by_name`,
   confidence `medium`, `low` when the grams are estimated. Nothing checks
   a pick against an estimate;
3. the foods left (entry 0, unanswered, or no entries found) get an AI
   estimate per 100 g. An Open Food Facts entry with exactly that name is
   taken if it passes the closeness test: kcal within
   min(max(30, 25% of the estimate), max(10, the estimate)), and protein,
   carbohydrate and fat each within max(6 g, 35% of the estimate) (basis
   `ai_mapped_exact_name`);
4. else the estimate itself: source `ai`, basis `ai_estimate`, confidence
   `low`, no `nutrition_key`.

Dataset numbers are scaled by the grams and keep the dataset's source; a
dataset match scaled by estimated grams has confidence `low`. The pass
writes only the five values and the provenance columns, never `quantity`,
`unit`, `ingredient_key` or the name, then recomputes the recipe totals. It
reads the recipe before the AI calls and writes only if the lines and the
servings are still the same; if the owner saved meanwhile it writes
nothing and the recipe stays pending.

*Nutrition model (4.3.0).* A provider at a private address can have an
optional nutrition model, set on its card in Settings > AI providers (field
"nutrition model (optional)", `nutrition_model` in the provider API; stored
in `settings_kv` as `ai_provider_<id>_nutrition_model`, so it is in a full
backup and not in the portable export). The three nutrition tasks use it
instead of that provider's fast model; empty means the fast model. A
hosted provider cannot have one (the save is refused, and so is moving a
provider that has one to a hosted address), and a task has no fallback from
the nutrition model to the fast model. The provider Test probes it with the
other models; the name is not checked on save, so press Test after changing
it: a name the server does not have makes the first nutrition call fail as
a misconfigured provider and stops that provider's AI features until the
name is corrected or a Test passes. The nutrition model shares the
gateway's request slot with every other feature, so while a pass runs other
AI features on that gateway may answer "busy".

*When it runs.* Every recipe save that writes ingredient lines (a new
recipe, or an edit that sends its ingredient list) and every Recalculate
marks the recipe pending and wakes the worker with it first. That one pass
may use any provider, hosted ones included, as a general task does. The
schema 10 migration marked every recipe that was not archived as pending:
that backfill, and every retry, uses private providers only
(`ai.run(..., allow_hosted=False)`), and with no private provider ready
no recipe is touched and no attempt is counted. If no provider at all is
ready when the worker takes a kicked recipe, the hosted permission is
dropped and the recipe waits, pending, for the private-only loop or the
next save.

The worker (`nutrition/ai_worker.py`) is one daemon thread, started by
`gunicorn.conf.py` in the Gunicorn worker process only (the image runs one
worker process); importing `app.py`, the tests and `scripts/smoke-api.py`
start none, so without Gunicorn recipes stay pending. Each start logs "ai
nutrition: worker started" once; a successful pass logs nothing, and a
failed AI call logs "ai fill: <task> ended <reason>". The backlog is the
number of recipes that are not archived with `nutrition_ai_pending_at` set.
It processes one recipe at a time: kicked recipes first, in order, then the
pending recipes that are not archived and whose back-off has passed, fewest
failed attempts first, then oldest mark. A pass that ends without writing
because the AI or the nutrition index could not be used counts a failed
attempt (`nutrition_ai_attempts`, and `nutrition_ai_error` `unavailable`, or
`invalid_answer` when a reply failed validation), and the recipe waits 60 s
× 2^(attempts − 1), at most 6 hours, before the next one. There is no limit
on the number of attempts; a save that marks the recipe pending again, or
Recalculate, resets the count. After a pass that ends pending, or stale
because the recipe changed, the thread waits 60 seconds, and 300 seconds
with nothing to do, unless a save wakes it.

While a recipe is pending and a private provider is ready, the recipe page
shows "Nutrition is being completed by AI.", or after 3 failed passes
"Nutrition could not be completed by AI yet; it will be tried again." With
only a hosted provider ready it shows "Not filled yet. Recalculate to
complete it with AI.", since only a save or Recalculate can fill it then.
"Recalculate nutrition with AI" is offered whenever any provider is ready.
With no AI set up the page shows no AI note and offers no button, Save is
unchanged, and recipes stay pending without an error.

Page text is fenced as untrusted, and
the reply must match the task's schema. The Test of a Gemini key uses a free
`countTokens` request; an OpenAI-compatible server gets `GET {base}/models`. Log lines that carry an AI key or key header are
redacted.

## 8. Development and Tests

Install:

```bash
python3.15 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

`make check` also needs GNU `make` and Node.js 22 on the host; CI pins that
Node version. The JavaScript gate is `node --check`, so a host without `node`
can no longer be mistaken for a passing tree: `make js-check` exits `127`
instead of silently reporting success.

Run all local checks:

```bash
make check
```

`make test` and `make smoke` need Python 3.15 or newer and stop with a message
otherwise; when `python3` is older, run `make check PYTHON=python3.15`.
`make test` runs the suite against a temporary directory for the database,
backups, `app.env`, and nutrition index, and removes it afterwards.
Every test module also fences its own database (`tests/_db_guard.py`).
Neither the guard nor the Makefile clears `GEMINI_API_KEY`: a test run with it exported
could reach Google through background translations, so unset it first.

Expected tail: `Ran 1723 tests`, `OK`, `API smoke test passed`, exit `0`.
`AI-HANDBOOK.md` records the two disposable container paths that validate a
published snapshot.

The check target includes:

- Python unit and migration tests;
- recipe text parser tests;
- SSRF/DNS pinning tests;
- unit and unknown-nutrition tests;
- GTIN normalization, lookup-cache, Open Food Facts parsing, and migration
  tests;
- recognition deduplication, photo metadata removal, receipt rollback and
  idempotence, price history, and nutrition provenance tests;
- portable-export privacy, CSV formula protection, encrypted-backup
  round-trip, wrong-passphrase, tamper, cleanup, and staged-restore tests;
- first-party JavaScript syntax checks;
- an isolated CSRF, trusted-host, health, page, settings, capture, export, encrypted
  backup, validation, and prepared API smoke test.

Browser release verification should cover desktop and phone viewports for
Today, Week, Pantry, Recipes, recipe details, Shopping, Log, receipt review,
the recognition inbox, Data & Backup settings, guided cooking, feedback, and
both inventory cooking modes. Check timers, progress resume, Wake Lock
fallback, console errors, horizontal overflow, focus behavior,
fixed-navigation clearance, modal framing, and offline shopping state.

### Front End

The version lives in two places, `templates/_version.html` and line 1 of
`static/sw.js`; a test keeps them equal and a release edits both. Templates
ask for every `/static/` file through the `asset()` macro, so each URL
carries `?v=<version>`; the font is the exception, because a changed font
ships under a new file name.

`static/css/app.css` is one file in four cascade layers, ordered by its
`@layer` statement: the design values (custom properties:
colours written once with `light-dark()`, the type scale as size,
line-height and weight triplets, spacing, radii, motion and the safe-area
values), `base` (the few element rules), `components` (shared classes such
as `.btn`, `.modal`, `.field`, `.chip`) and `pages` (the rules of each
page). The layout breakpoints are 760, 1024 and 1200 px, with the phone
queries written at 759.98 px and 379.98 px. The theme follows the
device; `data-theme` is set on `<html>` only when Light or Dark is chosen
(stored under `king-theme-choice`). Icons come from a subset of Lucide
rebuilt by `scripts/build-icon-subset.sh` from the names in
`static/js/vendor/lucide-icons.txt`; the navigation icons are inline SVG
symbols in `templates/_shell.html`.

The browser checks used for release are not part of this repository and are
not required to contribute; `make check` is the gate.

## 9. Docker Operation

Initialize:

```bash
mkdir -p runtime datasets
install -m 600 app.env.example runtime/app.env
docker compose build app
docker compose run --rm --no-deps app \
  python scripts/init-local-env.py --output /data/runtime/app.env --force
docker compose run --rm nutrition
```

Start and inspect:

```bash
docker compose up -d app
docker compose ps
curl -fsS http://127.0.0.1:5002/health
docker compose logs --tail=200 app
```

Stop:

```bash
docker compose down
```

Check the configured AI providers against the golden samples (manual only,
never in CI):

```bash
docker exec -it <king container> python scripts/check-ai-provider.py
```

It sends invented sample texts to the configured providers (hosted ones
included), prints PASS, FAIL or TOO_LONG per sample, uses the daily caps (2 of
the 5 recipe generations) and writes `ai_calls` rows. Run it only with
`docker exec` in the running container, never with `docker run` of a new image
on the production volume. To test one provider, put it first or disable the
others.
It always tests the generic routing, even with "Typed recipe requests stay on
your local AI" on, and it never sends household data.

To confirm a provider as local, first check what it forwards to. A gateway
passes requests on to other servers, and King checks addresses, not what a
server does with a request. Confirm it in Settings only if it forwards
requests only to machines you run (read its configuration, not just its
address), then run "Test with household data". If where it forwards requests
changes, revoke the confirmation. Moving the provider to another address
ends it by itself.

To reach an AI server on another Docker network by name, copy
`compose.ai-network.example.yaml` outside the repository, replace
`<ai-network>` and pass the copy after `compose.yaml` in every compose command
(or set `COMPOSE_FILE`): a command without it recreates the app without that
network.
Every container on that network reaches the app's HTTP port with owner rights.

Do not bind the reference Compose port to a public interface without a
separate hardened HTTPS/authentication boundary: the app has none of its own.

## 10. Production Deployment

Production deployment is intentionally not automated by `make deploy`. The
operator must know the platform's snapshot and rollback mechanisms.

### Preflight

1. Confirm a clean source revision and passing `make check`.
2. Confirm free disk for source, image layers, database backup, and snapshot.
3. Record current image/revision, app health, schema version, and database
   integrity.
4. Notify active users of the maintenance window.

### Safe Sequence

1. Stop the application cleanly.
2. Create a stopped SQLite backup in `runtime/backups/`.
3. Run `PRAGMA quick_check` and `PRAGMA foreign_key_check` against the backup.
4. Create a filesystem/ZFS snapshot of source and runtime.
5. Update the intended public Git worktree or synchronize only tracked source.
   Never replace its `.git/` directory from a repository containing private
   history, and never overwrite `runtime/`, `datasets/`, caches, or local
   environment files.
6. Build the image as a detached, resource-limited background job.
7. Update the app definition without changing runtime/dataset mounts.
8. Start the app and wait for healthy state.
9. Verify `/health`, schema version, a page load, plan read, pantry read, and one
   non-destructive settings read.
10. Review logs for migration, permission, proxy, or database errors.

Schema migration happens on first startup and creates an additional mode-0600
SQLite backup automatically. The platform snapshot is still required because
it protects source, image configuration, and surrounding state.

### TrueNAS Helper

`scripts/create_app.py` can create or update a hardened Custom App from the
TrueNAS host. Supply site-specific values at execution time:

```bash
KING_ROOT=/mnt/pool/apps/king-of-meal-prep \
KING_PUBLIC_HOST=mealprep.example.com \
  sudo -E python3 scripts/create_app.py
```

Do not commit those values. Site-specific access, pool, reverse-proxy,
snapshot, alerting, and maintenance commands belong in a private device
runbook.

### Post-Deployment Record

Record:

- UTC timestamp and deployed commit/tag;
- backup and snapshot identifiers;
- previous/new schema versions;
- image digest;
- health and smoke results;
- operator and rollback deadline.

## 11. Data Export, Backup, and Restore

### Portable Exports

Settings > Data & Backup provides:

- a structured JSON export;
- a ZIP containing one CSV per portable table and a JSON manifest.

These exports omit `app.env`, barcode-provider cache, AI provider
settings, AI activity, temporary planner proposals, and stored image bodies. A row records only
whether an image exists. CSV cells beginning with spreadsheet formula
characters are prefixed defensively.

Portable exports still contain private profile, pantry, recipe, planning,
shopping, capture, and meal-history data. They are intended for inspection and
future interoperability; this release does not provide an automatic portable
import.

### Encrypted Full Backups

The full-backup endpoint takes a passphrase of 12-256 characters and creates a
consistent SQLite snapshot. Stored review and receipt photos are inside the
database and therefore included. `app.env` is not included: its manifest says
`contains_app_env: false`. Backups made by earlier releases may contain
`app.env`; they keep the same format version, validate, and stage it as before.

The `.kingbackup` format uses:

- AES-256-GCM for encryption and authentication;
- scrypt (`N=32768`, `r=8`, `p=1`) with a random 16-byte salt;
- a random 12-byte nonce;
- authenticated format, creation-time, and schema metadata;
- a deterministic uncompressed tar payload containing `manifest.json` and
  `database.sqlite` (plus `app.env` in backups made by earlier releases).

Temporary plaintext and partial encrypted files are mode `0600` and removed on
success or failure. The downloaded backup is not retained by the application
after the response closes. The passphrase is neither stored nor recoverable.
Keep it separately from the backup.

Backup validation accepts at most 512 MiB through the web API. It authenticates
and decrypts the archive, rejects unknown/duplicate/non-file/oversized entries,
checks manifest/header consistency, opens SQLite read-only, and requires clean
`quick_check` and `foreign_key_check` results. Validation never changes live
data.

### CLI Validation and Staging

Run from the matching source checkout or container:

```bash
python scripts/restore-backup.py /path/to/backup.kingbackup

mkdir -m 700 /path/to/empty-restore-staging
python scripts/restore-backup.py /path/to/backup.kingbackup \
  --stage-output /path/to/empty-restore-staging
```

The CLI prompts without echo. `KING_BACKUP_PASSPHRASE` is supported for a
controlled automation environment, but must never be written to a repository,
service definition, shell history, or log.

Staging requires an empty directory and writes only:

```text
data.db.restored
app.env.restored     # only when the backup contains app.env (earlier releases)
```

Files are installed atomically within the staging directory with mode `0600`.
The command deliberately never replaces live files or starts/stops the app.

### Final Restore Procedure

1. Stop the application.
2. Create a stopped copy and filesystem snapshot of the current failed runtime.
3. Validate the selected `.kingbackup`.
4. Stage it into a new empty mode-`0700` directory.
5. Confirm the reported schema and creation time match the intended source
   revision.
6. Replace `runtime/data.db` and, when intended, `runtime/app.env` from the
   staged files using an atomic, mode-preserving host operation. A backup
   without `app.env` stages none: keep the current `runtime/app.env`, or, when
   none survives, create one with `python scripts/init-local-env.py`, set
   `FORCE_HTTPS` and `TRUSTED_HOSTS`, and enter the AI provider keys again in
   Settings after the start.
7. Remove stale `data.db-wal` and `data.db-shm` only while the app is stopped
   and only after the original runtime was preserved.
   Warning: `AI_PROVIDER_<n>_API_KEY` lines are bound to the provider id,
   not to its URL. Restoring a database from another install, or one where a
   provider's base URL differed, while keeping the current `app.env` can send
   a kept key to a different endpoint. Check each provider's base URL in
   Settings, or empty the line, before the first request. Changing a base URL
   does not clear its key.
8. Start the matching application revision and verify `/health`, a page load,
   database `quick_check`, foreign keys, pantry, recipes, and one
   non-destructive settings read.

Never start an older application against a newer schema unless that release
explicitly supports it. Restore the matching pre-migration database instead.

Platform recovery should also retain:

- stopped SQLite backups and filesystem snapshots;
- a secret-capable copy of `runtime/app.env`;
- the current source revision, image digest, and app definition.

The nutrition database is reproducible and may be rebuilt, though one recent
copy reduces recovery time.

## 12. Troubleshooting

### Health is degraded

- `database=false`: verify runtime mount, UID/GID, mode, free disk, and SQLite
  integrity.
- `nutrition=false`: verify `datasets/nutrition.db`, read-only mount, schema,
  and completed bootstrap.

### Every save answers 403 after deployment

Writes need the CSRF cookie and token. Verify `SECRET_KEY` is set and stable
across restarts, the browser reaches the app under a host name in
`TRUSTED_HOSTS` (a wrong one answers `400`), proxy headers, and that
`FORCE_HTTPS` matches the scheme the browser really uses: a Secure cookie is
never sent over plain HTTP. Do not print secret values.

### Settings save but disappear after restart

Verify `APP_ENV_PATH`, writable runtime mount, environment marker, mode `0600`,
and any host-side settings synchronization job.

### Cook returns conflict

Reload the slot first. Expected conflicts include stale slot version, reused
idempotency key with different content, insufficient prepared portions, and an
attempt to undo a source batch after its stored portions changed.

### Planner commit returns conflict

The week changed after proposal generation. Generate a new proposal and review
it; do not force the stale payload. A proposal that answers `422` "proposal
expired" is older than 15 minutes or was made on another household date;
generate a new one.

### Shopping checks are pending

The browser retains a local queue while offline. Restore connectivity, reload
Shopping, and confirm queued requests receive successful responses.

### Barcode is not recognized

Confirm the digits and check digit, then inspect the result source shown on the
Scan page. Check Settings > Scanning if online lookup is expected. A local miss
is retained in Review, where it can receive a photo, nutrition match, reviewed
name, or dismissal. Later scans use the reviewed override. Rebuild the
nutrition index after importer changes if broader offline coverage is needed.

### Receipt OCR is poor or empty

Retake the image flat, evenly lit, upright, and close enough for text to fill
the frame. Confirm the container includes `tesseract-ocr-eng` and
`tesseract-ocr-ita`. OCR output is only a proposal: correct names, quantities,
units, prices, and add/merge/skip actions before commit. A receipt with no
detected item lines remains available for inspection or discard.

### Backup creation or validation fails

- Confirm the passphrase is 12-256 characters and entered identically.
- Confirm free space in `DB_BACKUP_DIR` for a plaintext SQLite snapshot and
  encrypted output during creation.
- An incorrect passphrase and a modified/truncated archive intentionally return
  the same authentication failure.
- Validation does not repair a backup. Retain the failed file for diagnosis and
  create a fresh backup from a healthy runtime.

### Recipe nutrition stays pending

- No AI set up: expected. Nothing fails, the recipe page shows no AI note,
  and `POST /api/recipes/<id>/nutrition/recalculate` answers
  `"ai_ready": false`. Once a private provider is ready the worker fills
  them; with only a hosted one, see the next point.
- Only a hosted provider: the backfill of existing recipes and the retries
  never use one, so existing recipes stay pending until they are saved with
  their ingredients or recalculated. Use Recalculate, or add a private
  provider.
- `"retrying": true` in `GET /api/recipes/<id>`: 3 or more passes failed.
  `nutrition_ai_error` says `unavailable` (no provider could take or
  answer the call: off, busy, over a cap, too long, failed; or the nutrition
  index could not be read) or `invalid_answer`
  (a reply failed validation); the worker retries with a growing pause, at
  most 6 hours. AI activity in Settings lists the calls of the three
  nutrition tasks. `check_too_few_answers` on a `nutrition_pick` call means
  the model answered fewer than half of its foods: the pass is retried.
- Every call of the three nutrition tasks fails at once on a provider with a
  nutrition model: the name is probably one the server does not have. Press
  Test on that provider's card, correct the name or empty the field.
- Not running under Gunicorn: the worker thread starts only from
  `gunicorn.conf.py`. The container log must show "ai nutrition: worker
  started" once after each start; with no such line the hooks did not run.

### The recipe page looks like the previous release after an update

Every `/static/` URL a page asks for ends in `?v=<version>`, and Flask serves
the static files with `Cache-Control: no-cache` and an ETag, so a browser
checks them again on each load. Open the page source and read the stylesheet
URL. If it carries an older version, the HTML itself came from a cache (the
browser's or a proxy's): reload the page and make sure the proxy does not
cache pages. If it carries the current version and the page still looks old,
a proxy in front of the app is serving `/static/` files without regard to
the query string; fix that proxy.

The service worker does not serve the pages' files: it is registered as
`/static/sw.js` with no wider scope, so it controls no page (see Known
Limits). The 4.1.1 edit form is harmless against a 4.2.0 server: its
review may list AI-filled lines as not counted and ask for "Save with
gaps", but the save is accepted and keeps those lines' AI values
(Nutrition Provenance).

### Restore staging refuses the destination

The destination must be empty by design. Choose a new mode-`0700` directory;
do not point the tool at `runtime/` and do not delete live files to satisfy the
check.

## 13. Release and Publication

Use semantic versions and update `CHANGELOG.md` for user-visible behavior,
schema changes, security fixes, and rollback constraints.

Before any public push, follow [`PUBLIC-GIT.md`](PUBLIC-GIT.md). The checklist
includes publication from a deployment NAS to GitHub. A release is not
publishable if runtime data, private infrastructure details, secrets, or
unsafe Git history remain.

## 14. Known Limits

- One administrator account and one household profile
- No concurrent multi-household isolation
- Nutrition accuracy depends on source data and recipe quantity quality
- Unknown household measures cannot be converted reliably
- Full Open Food Facts refresh is disk and bandwidth intensive
- Online barcode recognition depends on Open Food Facts coverage and
  availability; local reviewed overrides remain authoritative
- Receipt OCR is best-effort and requires human review; it does not infer
  reliable weights, package sizes, taxes, discounts, or merchant-specific
  receipt semantics
- Price comparisons require the same reviewed ingredient identity and unit
- Portable exports have no automatic import path in this release
- Encrypted full backups require a separately retained passphrase and a manual,
  stopped final-restore step
- Offline support is intentionally limited. The shopping list page is not
  available offline: the service worker is registered with the `/static/`
  scope and controls no page, so opening `/shopping` without a connection
  fails. A page that stays open keeps working: checks made on the shopping
  list while offline are queued in the browser and sync when the connection
  returns
- The interface needs a browser with the CSS `light-dark()` function: iOS and
  iPadOS Safari 17.5 and later, and current Chrome, Edge and Firefox. Older
  devices get the light theme only
- The `/favicon.svg` route still answers the previous mark (a yellow K on a
  black square). No page links to it: pages use `/static/icons/favicon.svg`
- Allergy and dislike matching is text-based (see Planner): it does not
  understand synonyms, other languages, or hidden ingredients, and allergy
  substring matching can over-block. It is a planning filter, not a medical
  safeguard
- Nutrition shown for a plan is only as complete as the recipe's ingredient
  data; unknown values are shown as unknown, never as 0
- Planner speed on a development Mac (`plan_week`, one week): median about
  32 ms with 300 recipes and about 63 ms with 600, against a goal of 500 ms.
  Measure with `python tests/fixtures/synthetic_planner.py --recipes 300
  --runs 5` (invented data, temporary database, prints timings, not run by the
  test suite)
- AI features need a configured provider (Gemini, or an OpenAI-compatible
  server); with none, they are off and the rest of the app works. AI
  nutrition then leaves recipes pending and nothing fails
- AI nutrition matching follows the AI's estimate. Among dataset entries
  with numbers close to it, the one chosen can be a related product with
  similar numbers (a canned fruit mix for a fruit), and a wrong estimate
  can pick a related entry or end as the labelled AI estimate. The page
  shows the matched entry's name so it can be corrected with the picker
- Only regular English plurals are folded when matching names ("s", "es",
  "y"/"ies"); irregular ones such as leaf/leaves or half/halves, and
  fry/fries or dry/dries, do not match, so a dataset entry written in the
  other form is not a candidate and such a food can end as the labelled AI
  estimate
- Picks made before 4.2.0 are not protected from the AI pass (Application
  Schema): the stored data cannot tell them from automatic matches. The
  values before the upgrade are in the `data.db.pre-v9-to-v10.<timestamp>`
  backup
- A pick belongs to its line as written: changing a picked line's name,
  amount or unit stores it as a new line without the pick, and the next AI
  pass may choose another entry. Pick the entry again after such a change
- A picked line with no amount has no grams and no values: the AI pass
  never touches a picked line, so it never estimates that amount. Give the
  line an amount
- With only a hosted provider, existing recipes stay pending until a save
  with their ingredients or a Recalculate
- An AI estimate and an AI-estimated amount are labelled but not verified;
  correct them by typing values or picking an entry
