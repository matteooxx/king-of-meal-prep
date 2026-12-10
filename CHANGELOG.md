# Changelog

All notable changes are documented here. The project follows semantic
versioning from the first public release.

## Unreleased

## 3.2.0 - 2026-12-10

### Added

- **An AI layer.** All AI calls now go through one package, `ai/`, instead of
  the single-file Gemini client. It has three tasks, each with a fixed prompt,
  a checked reply shape and a daily cap: `recipe_generate` (at most 5
  generations a day), `recipe_import_page` (at most 100 pages a day sent to AI
  import, a valid "not a recipe" answer included; pages that recipe-scrapers
  parses never count) and `translate_terms` (no cap of its own). A task cap
  counts runs that have a call started or succeeded; failed runs do not
  count. Every call also counts against its provider's cap for the model
  role it uses, until a failed attempt is closed. Gemini is the only provider in
  this release; it starts with 1200 calls a day for the fast model and 40 for
  the quality model, and a daily cap you had set by hand in 3.1 moves onto it.
  Each task is ready, offline or off, and Settings says which and why.
- **An AI activity log written before each call.** Every attempt gets a row
  before the request is sent, so the daily caps hold even when several
  requests arrive at once, and a row left open by a call that never
  finished is closed as an error later. Rows older than 90 days are pruned at start-up.
  Rows from the old `llm_calls` log are migrated.
- **AI routes.** `GET /api/ai/status` (per task: ready, offline or off, with a
  fixed sentence and the provider it would use), `GET /api/ai/usage` (today,
  7 days, 30 days, grouped by task, provider and status, plus the caps),
  `GET /api/ai/providers`, `PATCH /api/ai/providers/<id>` (enabled, priority,
  models and daily caps) and `POST /api/ai/providers/<id>/test` (a saved
  provider only, never an address in the request). No route returns a key.
- **Settings: "AI providers" and "AI activity".** Edit the provider's models
  and daily caps, switch it on or off, test its key, and read what was called
  and what was refused.
- **"Sent to:"** under the recipe generation field names the provider that
  would receive the request.

### Changed

- **The key Test costs nothing.** It now asks Gemini to count the tokens of a
  fixed word (`ping`) for each configured model (a `countTokens` request, which
  generates nothing), sends the key only in a header, and answers with fixed
  sentences instead of text from Google.
- **Rate limits.** `POST /api/recipes/generate` is limited to 10 an hour (it
  had no limit before, only the 5-a-day cap) and `POST /api/recipes/from-url`
  to 30 an hour; the key Test routes allow 10 an hour. A limited request now
  gets a JSON `429` with the message "Too many requests. Try again in a
  while." instead of an HTML page.
- **Import and generation errors say why.** When the AI layer is busy,
  `/api/recipes/from-url` answers `503`; when the daily cap for imported pages
  is reached it answers `429`. The recipe generator answers `429` for its cap
  and `503` for everything else, with a fixed sentence. The `tried` list of a
  failed URL import now says `ai` instead of `gemini`.
- **URL import normalises the reply.** A page's recipe is cut down to what a
  recipe save accepts: over-long text is truncated, servings are limited to
  1-99, times are rounded and limited to 0-999 minutes, and long lists are
  shortened. Servings must now be a JSON whole number (`4.0` is accepted); a
  string such as `"4"` or `"4-6"`, or a fraction such as `2.5`, makes the reply
  invalid. Earlier versions read servings as a number (`"4"` gave 4, `2.5` gave
  2) and fell back to 1 only for text they could not read.
- **Translations are batched and checked.** Names are translated in chunks of
  100. An entry that is unusable (a line break, markup, a control character,
  blank, or over 200 characters) leaves only that term untranslated (3.1 kept
  the first line of a multi-line entry), and a term over 200 characters is
  not sent at all. A reply that cannot be read, or has the wrong number of
  entries, leaves its whole chunk untranslated after one retry (3.1 then fell
  back to one call per term). A null or non-text entry now does the same;
  3.1 left only that term untranslated. Any other reason the AI is unavailable (not configured, cap
  reached, busy, offline) stops the remaining chunks. Translations are stored
  with source `ai` (`gemini` before).
- **Untrusted-page fence.** When a page contains a run of three or more angle
  brackets, including look-alike characters and invisible characters between
  them, the run is cut to two so a page cannot imitate the end of the fenced
  area. A page without such a run is sent unchanged.
- **Settings sections.** "Secrets" and "LLM Budget" are replaced by "AI
  providers" (which now holds the Gemini key field with its Save and Test) and
  "AI activity".
- The setup wizard and Settings call the key Test through the AI layer.
  Recipe forms and the Today page no longer name Gemini.

### Deprecated

- `GET /api/llm/budget` still answers (Gemini rows of the new log, with the
  same keys). Use `GET /api/ai/usage`. It is removed in 4.0.0.
- `POST /api/settings/test/gemini` still answers (it tests the typed or saved
  Gemini key). Use `POST /api/ai/providers/<id>/test`. It is removed in 4.0.0.

### Removed

- `llm.py` and `recipes/llm.py`. Their work is done by `ai/` and
  `recipes/ai_import.py`.

### Fixed

- **A locked database no longer wedges a thread.** If `db.tx()` timed out
  waiting for the write lock, the thread stayed marked as inside a
  transaction and every later write on it failed. The mark is now set only
  after the transaction has begun, and an interrupt rolls the transaction
  back.

### Security

- **Log redaction covers AI keys.** A log message or traceback that holds an
  AI provider key setting, a key-bearing header (`x-goog-api-key`,
  `authorization`), a bare Google key value or a bearer token is replaced by
  `<redacted>`. No route returns a key, and provider text is never returned or
  logged.
- **The local/hosted boundary is tested.** `tests/test_z_ai_boundary.py` fails
  when code outside `ai/` reaches the transport or adapters, when a task
  builder imports anything but the standard library and the registry, when a
  provider address or key name appears outside the places listed for it, when
  the list of generic tasks changes, or when household data reaches a hosted
  request (a canary run).
- The portable export and the CSV export leave out AI provider settings and
  AI activity, as they did the old call log.

### Developer-facing

- `tests/_db_guard.py` keeps every test module on a temporary database.
- `make test` and `make smoke` need Python 3.15 or newer (run with
  `PYTHON=python3.15` when `python3` is older), and `make test` uses a
  temporary directory for the database, backups, `app.env` and the nutrition
  index.
- A packaging test checks that every first-party package the app imports is
  copied into the image, and `scripts/container-smoke.sh` boots the built
  image (CI runs it) and checks `/health`, the schema version and the log.
- The service worker cache moves to `king-static-v14`.
- The suite has 881 tests.

### Migration

- SQLite schema version `9`. It creates `ai_providers` and `ai_calls`,
  inserts the Gemini provider row (with a hand-set `gemini_daily_caps` value,
  if any, as its caps; the setting is then removed), turns every `llm_calls`
  row into an `ai_calls` row with its status unchanged (fast or quality role
  by model) and drops `llm_calls`, and rewrites translation sources `gemini`
  as `ai`. The usual `data.db.pre-v8-to-v9.<timestamp>` backup is written
  before it runs. Rebuild the image to pick up the release; an older
  application cannot read a version 9 database.

## 3.1.0 - 2026-12-09

### Added

- **Allergy and dislike matching by ingredient name.** Allergies and dislikes
  are now matched against each ingredient's key, name, and Italian name, so an
  allergen that appears only in the name of a scanned product is caught.
  Allergies match as text inside a word (`egg` also blocks `eggs`); dislikes
  match whole words with simple plurals (`pea` blocks `peas`, not `pear`).
  Settings lists, under each term, the recipes it excludes. This is a planning
  filter, not a medical safeguard.
- **Allergy exceptions.** "Allow this recipe" lifts one allergy term for one
  recipe, for example a recipe that only matches by accident. The recipe is
  planned with the reason "allowed by exception". Removing an allergy term
  removes its exceptions.
- **Choose the meals to plan.** Settings has a weekday-by-meal grid; meals you
  switch off are not planned, and their share of the day's calories and
  protein goes to the meals that are.
- **Why a meal is empty.** A meal with nothing to pick says why (for example
  "3 recipes blocked by an allergy") and what to change. When only the
  rotation rule stands in the way, the best recipe is planned again and marked
  as a repeat.
- **Day and week totals** of calories and protein against your targets in
  proposal review and on Week. Unknown values are counted as "n of m known",
  never as zero.
- **Swap.** A planned meal on Week, from today on and not yet cooked, offers
  up to five alternatives for that slot, chosen with the same rules as
  planning.
- `GET /api/preferences/term-matches` and
  `GET /api/plan/<date>/<slot>/alternatives`; `allergy_exceptions` and
  `planner_slots` settings; `totals` in the plan and commit responses.
- A committed example week (`tests/test_z_planner_fixture_week.py`) and a
  timing script (`tests/fixtures/synthetic_planner.py`). On a development Mac,
  planning a week takes about 32 ms with 300 recipes and 63 ms with 600.

### Changed

- **One household "today".** Today, the shopping window, pantry expiry
  groups, prepared-portion dates, and the planner all use the date in your
  `timezone` setting, so they no longer disagree for a few hours around
  midnight.
- **The planner no longer plans the past.** Days before today are left as
  they are, and a proposal made on one day cannot be saved on the next
  (generate a new one).
- **Unknown nutrition stays unknown.** A recipe with unknown calories or
  protein is no longer treated as 0 when ranked or shown; each value is
  scored on its own, and the proposal says "nutrition unknown" or "nutrition
  incomplete (n of m ingredients)".
- **Prepared portions are dated.** The planner and the shopping list use each
  batch's own dates: chilled before frozen, earliest expiry first, never an
  expired portion, and a fresh cook's leftovers only from the next day. A
  meal eats prepared portions or is cooked fresh, never a mix. Shopping no
  longer assumes all portions are usable all week.
- **Pantry use counts quantities.** A recipe scores on whether the pantry
  holds enough of each ingredient, not just whether it is there; stock is
  shared across the week's meals and recipes that use up food expiring this
  week are favoured ("uses spinach before Friday").
- **Rotation is measured from the planned day**, not from today: a recipe
  cooked 14 days before a day is eligible that day.
- **Daily balance.** Calories and protein are balanced across the whole day:
  any meal you keep or the planner picks moves the targets of the meals still
  to fill.
- A favourite with the once-a-week setting is never repeated by the planner.
- Setting values for planning (`planner_slots`, `allergy_exceptions`) that are
  not valid answer `422` with the field that is wrong.

### Fixed

- A meal planned for a day already past could be overwritten or cleared by
  committing a proposal.
- An unknown calorie or protein value made a recipe look like a perfect fit
  for a zero target and appeared as "0 kcal" in the plan.
- The same prepared portion could be offered to two meals, or to a meal after
  it expired.
- Around midnight in a time zone other than UTC, the planner, the pantry, and
  the shopping list could be a day apart.

### Migration

- No schema change; the SQLite schema version stays at `8`. Rebuild the image
  to pick up the new release.
- The service worker cache moves to `king-static-v13`, so open browsers drop
  the old cache and load the new scripts.

## 3.0.0 - 2026-12-08

### Removed

- **Sign-in is gone.** There is no account, password, login page, password
  reset, or sign-out any more: every page and API route answers whoever can
  reach the port. The network boundary is now the only access control, so run
  the app only on loopback, on a private network of trusted devices, or behind
  a reverse proxy that authenticates requests. Read `SECURITY.md` before
  upgrading a deployment that other people can reach.
- `ADMIN_USER`, `ADMIN_PASS_HASH`, and `SESSION_INACTIVITY_HOURS` are no
  longer read; they can be deleted from `runtime/app.env`. `SECRET_KEY` is
  still required. `scripts/init-local-env.py` no longer asks for a password.
- The `bcrypt` dependency and the "Security & Access" settings section
  (canonical URL, change password, sign out everywhere).
- **Email is gone.** Password reset was the only thing that ever sent mail, so
  the SMTP settings, their setup-wizard step, and the `SMTP_*` and
  `OWNER_EMAIL` variables are removed; delete them from `runtime/app.env`,
  where a stored SMTP password is otherwise kept for nothing. The setup wizard
  now has eight steps.

### Changed

- Schema version 8 drops the `reset_tokens` table and the `auth_epoch` and
  `public_base_url` settings. The migration is automatic and keeps a copy of
  the database first; an older release cannot open a version 8 database.
- The CSRF token now comes from `GET /api/csrf-token` instead of `/api/me`.
  Writes without the token and the `X-Requested-With` header answer `403`,
  with no exemptions; requests for an untrusted host name still answer `400`.

## 2.3.2 - 2026-12-08

### Security

- Error responses return only messages written in this codebase. Domain
  errors carry an explicit user-facing message; the text of any other
  exception is logged and replaced by a fixed sentence. A failed backup could
  previously return a filesystem error with its internal path, and a failed
  Gemini request the underlying network error.
- Three regular expressions ran in quadratic time on crafted input. A
  30,000-character recipe paste with a long run of spaces after `serves` or
  `time` held a worker thread for about eight seconds; the same input now
  parses in milliseconds, with identical results on ordinary text.

### Changed

- A backup that fails because storage is unavailable answers `500` with a
  generic message instead of `422`. Invalid passphrases and corrupted archives
  still answer `422`.
- The planner raises its own conflict and proposal errors. An unexpected
  internal planner failure is no longer reported to the browser as a `409`
  week conflict.

## 2.3.1 - 2026-12-08

### Changed

- The container image, continuous integration, and the documented setup
  commands move from Python 3.12 to Python 3.15.
- Gunicorn advances from 23.x to 27.x. The container still runs a single
  gthread worker with eight threads and a 120-second timeout.
- Dependency updates: `bcrypt` 5.0.0, `beautifulsoup4` 4.15.0,
  `cryptography` 50.0.2, `Flask-Limiter` 4.1.1, `httpx` 0.29.0, `lxml` 6.2.1,
  `lxml_html_clean` 0.4.7, `Pillow` 13.0.0 and `recipe-scrapers` 15.14.0.
- The README states the single-account deployment boundary before the
  installation steps.

### Fixed

- Gunicorn 25.1 and later open a control socket under `$HOME` when
  `XDG_RUNTIME_DIR` is unset, which fails on the read-only root filesystem and
  logged an error on every start. The image now points `XDG_RUNTIME_DIR` at the
  writable temporary filesystem, so the read-only root is preserved.
- Editing a pantry item no longer brings a fully consumed item back with its
  old stock; the update is now a single atomic read-modify-write on active
  rows only.
- The three dictionary-valued settings validate their values. A single string
  value previously made every pantry creation fail until the setting was
  reset.
- A non-numeric servings value returned by the recipe model is rejected with
  `422` instead of failing the import with a server error.
- `make js-check` now fails on a JavaScript syntax error and on a host without
  `node`. It previously exited `0` in both cases, in CI as well.

### Security

- Outgoing mail verifies the SMTP server certificate before STARTTLS. The
  SMTP credential and password-reset links were previously sent over an
  unverified channel.
- The CSRF check now requires a token for every authenticated session. It
  previously passed when a session had no stored token.

### Accessibility

- The sign-in page is a real form with labelled inputs, so Enter submits it.
- Form-field borders, the light-theme focus ring, and light-theme muted and
  warning text meet WCAG 2.1 AA contrast.
- A skip-to-content link is available, and the selected appearance is exposed
  through `aria-pressed`.

### Migration

- No schema change; the SQLite schema version stays at `7`. Rebuild the image
  to pick up the new base and dependencies.

## 2.3.0 - 2026-09-03

### Added

- A structured recipe-nutrition review with per-ingredient amount, unit,
  dataset match, calculation status, source, and macro preview.
- Pantry-first daily food logging that calculates label nutrition from an
  entered amount while leaving stock unchanged.
- Optional raw-pantry portion splitting in manual and barcode capture flows,
  with live per-portion amounts and a guarded one-portion consume action.
- A full-screen guided-cooking mode with scaled batch ingredients, persistent
  ingredient and step progress, inline ingredient reminders, local timers,
  keyboard/swipe navigation, and Wake Lock support.
- Recipe ratings and explicit make-again/avoid feedback on recipe detail and
  after meal completion.
- Human-readable reasons for every generated meal in planner proposal review.
- A dated comparative product and App Store satisfaction audit documenting
  which interaction patterns were adopted and why.

### Changed

- Recipe URL, text, and generated imports retain structured ingredient
  identity and provenance instead of flattening back to lossy text before
  save.
- Scanned and remembered barcode products retain available per-100-gram
  nutrition on pantry rows; cached profiles are recovered during migration.
- Count-based packaged foods ask for a weighed amount instead of borrowing a
  whole-fruit or vegetable weight from a word inside the product name.
- Incomplete nutrition is shown as missing rather than zero and requires an
  explicit confirmation before recipe save.
- Planned portion size remains stable while recipes consume or restore raw
  stock, so the pantry can show fractional portions after partial use without
  changing the authoritative total quantity.
- Automatic planning excludes recipes marked avoid and modestly favors strong
  ratings and make-again intent while preserving all existing nutrition,
  allergy, equipment, time, rotation, pantry, and prepared-food constraints.
- Fresh meals open guided cooking from Today and Week; prepared portions keep
  the faster direct logging path.
- The publication runbook and the required status checks now target GitHub
  Actions; the GitLab CI definition has been removed.

### Security

- `cryptography` is pinned to `50.0.1`, resolving PYSEC-2026-3552. The previous
  `49.0.0` pin was reported by `pip-audit` in continuous integration.
- The workflow uses `actions/checkout`, `actions/setup-python` and
  `actions/setup-node` v7, which run on a supported Node runtime.
- A `.gitattributes` file normalises line endings to LF so that a checkout on
  Windows cannot introduce CRLF into scripts executed on Linux.

### Migration

- SQLite schema version advances to `7`. Version `5` adds optional raw-pantry
  portion sizes; version `6` adds per-recipe rating and planning preference;
  version `7` adds durable pantry nutrition and traceable pantry-food log
  fields. Existing cached barcode profiles are backfilled where possible.

## 2.2.0 - 2026-07-18

### Added

- A durable recognition inbox for unknown barcodes, product photos, and
  uncertain receipt lines, with photo attachment, nutrition suggestions,
  resolve/dismiss actions, and Open Food Facts contribution links.
- Persistent receipt review sessions with bounded image processing, OCR line
  filtering, duplicate warnings, pantry add/merge/skip decisions, atomic
  commit, discard, and idempotent replay.
- Purchase price history with previous-price comparisons that exclude the
  receipt currently being viewed.
- Nutrition provenance on recipe and receipt ingredients, including source,
  match basis, high/medium/low/unknown confidence, and recipe-level summaries.
- Portable JSON and CSV ZIP exports that omit secrets, image bodies, and
  transient operational tables.
- AES-256-GCM full backups derived from a passphrase with scrypt, authenticated
  metadata, integrity validation, and a non-destructive staged restore CLI.

### Changed

- Unknown valid barcode misses and Open Food Facts outages now create or update
  one durable review item instead of ending as an ephemeral scan error.
- Receipt OCR now supports English and Italian and rejects common totals,
  payment, tax, loyalty, header, and footer lines before review.
- Stored product and receipt images are normalized to bounded,
  metadata-free JPEGs.
- Upload limits are route-specific: normal image routes remain bounded to
  8 MiB while backup validation accepts encrypted archives up to 512 MiB.
- Added native GitLab CI for tests, API smoke, JavaScript syntax checks,
  dependency auditing, and container builds.
- Reworked the public-release checklist for a clean NAS-hosted worktree and
  GitLab publication.

### Security And Privacy

- Full backups are encrypted and authenticated but contain secrets and private
  household data after decryption; portable exports exclude secrets but still
  contain personal application data.
- Spreadsheet formula prefixes are neutralized in CSV exports.
- Backup archives, database integrity, schema metadata, paths, entry types,
  sizes, and environment-file consistency are validated before staging.
- Product photos are decoded with format, byte, pixel, and dimension limits;
  EXIF and other source metadata are not retained.

### Migration

- SQLite schema version advances to `4`.
- Existing recipe ingredients gain nutrition source, confidence, and basis
  fields; known dataset keys are conservatively marked as migrated with low
  confidence.
- New tables store recognition items, receipt imports and lines, and price
  history.

## 2.1.0 - 2026-07-18

### Added

- Optional Open Food Facts lookup for barcodes absent from saved products and
  the bundled nutrition index.
- Local positive and negative lookup caching with package quantity, brand, and
  available nutrition data.
- A Settings > Scanning control for disabling outbound barcode lookups.
- GTIN-8, UPC-A, EAN-13, and GTIN-14 normalization, check-digit validation,
  and equivalent-code matching.

### Changed

- Reviewed barcode names now retain their package quantity and unit for later
  scans.
- The Open Food Facts importer covers common European origins, retains named
  products with incomplete nutrition, and indexes equivalent GTIN forms.
- Scan results identify whether data came from a reviewed override, offline
  index, local cache, or online lookup.

### Security And Privacy

- Barcode lookup is limited to 30 requests per minute.
- Open Food Facts responses are time- and size-bounded; redirects and
  environment proxies are disabled.
- Documentation now discloses that online misses send the normalized barcode
  to Open Food Facts and expose the server's public egress IP.

### Migration

- SQLite schema version advances to `3`.
- Existing `user_barcodes` rows are retained with a default quantity of one.
- A new `barcode_cache` table stores online results and expiry timestamps.

## 2.0.0 - 2026-07-18

### Added

- Explicit prepared-batch inventory with fridge/freezer expiry and editing.
- Fresh-batch and prepared-portion cooking modes across all meal views.
- Reversible prepared-portion movements tied to cook events.
- Persistent shopping checks with an offline synchronization queue.
- Raw-text recipe import and recipe-title translation.
- PWA manifest, service worker, theme selection, desktop sidebar, and mobile
  bottom navigation.
- Public repository handbook, CI, Compose setup, smoke test, and license
  provenance.

### Changed

- Recipe ingredient use now scales by batch yield instead of multiplying the
  full ingredient list by every eaten portion.
- Planner scoring accounts for serving count and prioritizes prepared food.
- Shopping demand rounds up to whole recipe batches and subtracts available
  prepared portions.
- Pantry matching uses exact canonical keys rather than name substrings.
- Unknown or unconvertible quantities no longer claim arbitrary per-100-gram
  nutrition.
- Difficulty labels and prepared shelf-life defaults are editable.
- The interface was redesigned for denser daily operation on desktop and
  mobile.

### Migration

- SQLite schema version advances to `2`.
- Startup creates a mode-`0600` SQLite backup before applying migrations.
- Existing application data is retained; prepared inventory begins empty.
