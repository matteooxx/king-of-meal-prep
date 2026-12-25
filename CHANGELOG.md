# Changelog

All notable changes are documented here. The project follows semantic
versioning from the first public release.

## 5.0.0 - 2026-12-25

A new look for every page, with no change to the data, the schema or the
API.

### Changed

- **New look.** Every page is redrawn in one palette with a light and a dark
  theme, one typeface (Nunito, bundled in the app), larger touch targets and
  rounded cards. Body text is 16 px and captions are 14 px (the labels under
  the navigation icons are 13 px).
- **One navigation at every size.** Five destinations (Today, Week, Recipes,
  Pantry, Shop) sit in a bar at the bottom on phones, a rail from 760 px and
  a sidebar from 1200 px. The sidebar also lists Log, Scan, Prepared portions
  and Settings.
- **The theme follows the device.** With no choice made, the page is light or
  dark as the device is. Light or Dark is chosen in the More panel or at the
  top of Settings and kept in the browser under a new key
  (`king-theme-choice`); System removes it. The first-run setup page follows
  the same rule. The browser's address-bar colour matches the page in each
  case. 4.3.0 showed the dark theme unless told otherwise.
- **The More panel replaces the side drawer.** It holds Log, Scan, Prepared
  portions, All settings, the theme choice and the connection state. It
  keeps focus inside while open and closes with Close, Escape or a tap
  outside. The drawer's "Today's macros" strip is gone; Today shows the
  figures.
- **Week is in the bar on phones** (4.3.0 showed it only on wider screens).
  Under 1024 px the page is a strip of seven day links, a week total and one
  card per day; each link scrolls to its day with room above it. The
  seven-by-four grid starts at 1024 px (4.3.0: above 760 px).
- **Scan is a button on the Pantry page at every size** (4.3.0: wider screens
  only) and a link in the More panel and the sidebar.
- **Log is out of the bar.** It is reached from the More panel and the
  sidebar, and Today is the highlighted destination while you are on it.
  The page is titled "Log" whatever the day (4.3.0: "Today" or the date,
  the same title as the Today page); the day stays in the line under it.
- **Today no longer has a "See week" button** and Week no longer has a
  "Today" link back; the bar and the rail do that.
- **Dialogs open on the first visible field**, else the first button other
  than Close, else Close (4.3.0 focused the first focusable element, which
  could be a hidden field). Escape, Close and a tap outside close a dialog
  and return focus to what opened it, as before; the two dialogs of the
  Recipes page gain a Close button. A dialog has a head and a foot that stay
  in view while its content scrolls, with Cancel and the main action at the
  foot. Under 760 px a dialog is a sheet from the bottom; from 760 px it is
  a centred card.
- **The wake button on the cooking page** always shows its label, on every
  width. Its words: "Screen awake", "Allow sleep" and, when the browser has
  no wake lock or the request failed, "Screen may turn off" (4.3.0 said
  "Wake Lock unavailable" or "Keep screen awake", and hid the label at 820 px
  and below). The wake logic is unchanged.
- **Ingredients on the cooking page open from 760 px** (4.3.0: above 820 px)
  and are a left column from 1024 px.
- **Nutrition source badges explain themselves on touch.** On a touch
  device a tap on a badge of the recipe page shows its explanation in a
  toast, as a tap on an Italian name already did; the tap target is 44 px.
- **Every number field asks for the numeric keypad** (`inputmode` whole or
  decimal).
- **The recipe page puts its actions first.** Start cooking and Plan a meal
  follow the title and the facts and stay fixed above the bar on phones
  (4.3.0: at the end of the page); Use prepared moved into the prepared
  portions banner; Favorite, Edit and Archive stay in the head.
- **First-run setup.** A refused step now marks each field it names with a
  message next to it and puts focus on the first one; one plain message at
  the top replaces the earlier one on a new try. The review step shows the
  labels you picked, not the stored keys.
- **The page head no longer moves while data loads.** The title block keeps
  its width, so a subtitle that arrives late does not push the head's
  buttons or the page down.
- **Icons: 68, not the whole library.** Pages load a 16 KB file with the 68
  icons they draw (4.3.0 loaded all of Lucide, 357,796 bytes). The new app
  icon and the manifest colours follow the new look.

### Fixed

- **Backup buttons stayed disabled after one use.** In Settings > Backup,
  "Create backup" and "Validate" stayed disabled after one run until the
  page was reloaded: the handler read its button after the first `await`,
  where it was no longer available. This was so in 4.3.0 too.

### Upgrade, what you will notice

- The theme follows the device. A Light or Dark choice made in 4.x is not
  carried over; choose again in the More panel or in Settings.
- The first load after the update fetches the new files: every `/static/`
  URL now carries the release (`?v=5.0.0`), and the font file has a new name.
- The old service worker. The worker file changes with the release and its
  cache is named after it (`king-static-5.0.0`; 4.3.0 used `king-static-v19`).
  When a browser installs the new worker it takes over at once and, on
  activating, deletes every cache with another name, which removes the 4.x
  one. Pages register it only over HTTPS or on localhost.
- iPhones and iPads below iOS 17.5 get the light theme only (the dark theme
  needs the CSS `light-dark()` function, which Safari has from 17.5).
- No data, schema or API change. The schema stays 10: no migration, so
  rolling back is the 4.3.0 image.

### Developers

- The version lives in `templates/_version.html` and on line 1 of
  `static/sw.js`; a test keeps the two equal, and a release edits both.
- Every `/static/` URL in a template goes through the `asset()` macro and
  carries `?v=<version>`. The font is the exception: a changed font ships
  under a new file name.
- The stylesheet is one file in four cascade layers (design values first,
  then `base`, `components` and `pages`); colours are written once with
  `light-dark()`.
  `scripts/build-icon-subset.sh` rebuilds the icon file from
  `static/js/vendor/lucide-icons.txt`.

### Performance

Measured in Chromium on a 390x844 phone viewport with the network and the
processor slowed, three runs per page, the median of the three.

- Largest contentful paint: 1.5 to 2.1 s on every page.
- Layout shift: 0.00 to 0.05.
- Interaction delay: 16 to 24 ms. The recipe form and the first-run setup
  page have no interaction figure.
- Static bytes a page loads: 229 to 298 KB, against 557 to 624 KB at 4.3.0.
  The scan page loads 632 KB against 960 KB. The first-run setup page loads
  220 KB against 204 KB at 4.3.0: the one page that grew, because it now
  uses the app's font and stylesheet.

## 4.3.0 - 2026-12-24

### Added

- **A nutrition model per private provider.** A provider at a private
  address can have one optional "nutrition model" (Settings > AI providers,
  `nutrition_model` in the provider API). The three nutrition tasks
  (`ingredient_normalize`, `nutrition_pick`, `nutrition_estimate`) use it in
  place of that provider's fast model; every other task keeps using the
  fast model. Empty: the fast model, as before. There is no fallback from
  the nutrition model to the fast model, and a provider with no fast model
  is still not offered the nutrition tasks. A hosted provider (Gemini
  included) cannot have one: the store refuses it, and refuses moving a
  provider that has one to a hosted address. The provider Test probes the
  nutrition model with the other models. The name is kept in `settings_kv`
  (`ai_provider_<id>_nutrition_model`), is part of a full backup and is left
  out of the portable export, like the provider's context figure.
- **A third nutrition task, `nutrition_pick` ("Food table matching" in
  Settings).** For each food that has no USDA entry of exactly that name,
  the app builds a numbered list of up to 15 USDA entries by name and state
  and the AI answers one entry number per food (0: none of them). It sends
  recipe content only: the English food names the AI returned and the names
  of the entries of the public USDA table (each cut to 80 characters), at
  most 5 foods a call. It is a general task of the fast role with no task
  cap, like the other two. A reply is read by the food number it names; a
  food it does not answer clearly goes to the estimate; a reply that
  answers fewer than half of the foods is invalid (`check_too_few_answers`
  in AI activity) and the pass fails and is retried like any failed pass.

### Changed

- **Matching order of the AI nutrition pass.** After the AI names each line:
  (1) a USDA entry with exactly that name is taken as it is (basis
  `ai_mapped_exact_name`); (2) every other food with an option list goes to
  `nutrition_pick`, and the entry picked is taken (basis
  `ai_mapped_by_name`, confidence `medium`, `low` when the grams are
  estimated); (3) only the foods left (entry 0, no clear answer, or no
  options) get an AI estimate, then an Open Food Facts entry with exactly
  that name when it is close to the estimate, else the estimate itself,
  labelled "AI estimate" with low confidence. The estimate is no longer
  used to check a pick, and `ai_mapped_checked` is no longer written. A
  line that 4.2.0 stored with that basis keeps it and is shown as before;
  "Recalculate nutrition with AI" redoes it in the new order.
- **Spoons, glasses and cups of a food with a known density.** When a line's
  unit (or, with no unit, the first word of its name) is a household measure
  (cucchiaio, cucchiaino, bicchiere, tazza, glass, tsp, tbsp, cup and their
  plurals) and the English name has a known density (olive oil, sugar,
  flour, milk, honey, ...), the grams are computed in code (quantity x
  millilitres x density) and stored unrounded, instead of the AI's guess;
  they count as known grams. A spoon of a food without a known density
  still uses the AI's grams.
- **Batch sizes.** `ingredient_normalize` takes 6 lines a call (was 12),
  `nutrition_estimate` 6 foods (was 10), `nutrition_pick` 5 foods.
- **Three sentences in the `ingredient_normalize` prompt**: a grain, pasta,
  rice, couscous, flour or dried legume with no word that implies a state
  is the dry, uncooked product; a pasta shape is named "pasta" ("pasta,
  dry", or "pasta, cooked" when the line says cooked); for a count of
  pieces the AI gives the typical weight of that many pieces, never the
  count. The longer prompt raises the smallest context window a hosted
  Gemini provider may declare from 2821 to 2875 tokens; the floor for an
  OpenAI-compatible server (1520) and a private provider's 4096 default are
  unchanged. Upgrading: a Gemini provider saved with a context figure from
  2821 to 2874 has to raise or clear it before its card saves again (the
  error names the minimum).
- Settings: the card of a private provider has the nutrition model field,
  and the task list shows "Food table matching". The service worker cache
  moves to `king-static-v19`.

### Upgrade

- The schema stays 10: no migration. From 4.1.1 the 9 to 10 migration of
  4.2.0 applies, as described there.
- Rollback needs the stopped backup taken before the upgrade: 4.1.1
  refuses schema 10.

### Security

- SECURITY.md "AI Nutrition" lists what `nutrition_pick` sends (the English
  food names the AI returned and names of entries of the public USDA table)
  and where the nutrition model is kept. The nutrition model exists only on
  a private provider.
- AI stays optional. With no AI set up nothing fails and nothing is
  written.

### Known limits

- A food the USDA table lacks (speck, prosciutto crudo) gets the nearest
  relative or the AI's estimate; the same for a food stored under a
  spelling the word search misses (soy milk against "Soymilk").
- The AI can pick a wrong entry while a right one is on the list; the pick
  is stored with medium confidence and nothing compares it with an
  estimate.
- An invented or unknown food is "translated" by the AI into something
  plausible and matched with medium confidence.
- Grams of pieces ("2 carote") and of a spoon of a food with no known
  density are the AI's guess. A known density can still be wrong for a
  processed form (whipped cream, cooked pasta by the cup, powdered sugar).
- The same line can end on another entry when its recipe has other lines:
  the AI answers several foods per call and its answers move with their
  neighbours.
- Without a nutrition model the three tasks run on the provider's fast
  model, which with a small model is clearly less accurate.
- A mistyped nutrition model that is saved and not tested stops every AI
  feature on that provider at the first nutrition call, until it is
  corrected or a Test passes. Press Test after changing it.
- While a nutrition pass runs, other AI features on the same gateway may
  answer "busy": the nutrition model shares the gateway's request slot.

## 4.2.0 - 2026-12-23

### Added

- **AI nutrition for recipe ingredients.** After a recipe is saved, an AI
  pass in the background fills the nutrition of its ingredient lines, every
  line except those you typed or picked (see Changed). The AI names each
  ingredient's base food in English and its grams, and the numbers come
  from the nutrition index whenever an entry fits: a USDA entry with exactly
  that name, else the USDA entry closest to the AI's own estimate, else an
  Open Food Facts entry with exactly that name that is also close to it.
  Only when no entry is close enough are the AI's own values stored,
  labelled "AI estimate" with low confidence. Save answers at once and
  never waits for the AI. Reopen the recipe to see the values.
- **Missing amounts are estimated for nutrition only.** A line with no
  amount ("salt to taste", "q.b.", or just a name) gets a typical amount for
  the recipe's servings, shown as "≈ 110 g (estimate)". The line's quantity
  and unit stay as you wrote them, so the pantry and the shopping list never
  use an estimated amount.
- **Every existing recipe is filled once.** The upgrade marks every recipe
  that is not archived as waiting for the AI pass. That backlog, and every
  retry, runs only on a private provider (an AI server at a private
  address), never on an internet provider (see Security). The totals shown
  for planned and cooked meals and for prepared batches follow a recipe's
  new values, as they already did after an edit.
- **Where each number came from.** Each ingredient on the recipe page shows
  "USDA", "Open Food Facts", "AI estimate" or "Manual", the name of the
  dataset entry the AI pass matched (so a wrong match can be seen and
  corrected with the picker), and the estimated amount when there is one.
- **Recalculate nutrition with AI.** A button on the recipe page, and
  `POST /api/recipes/<id>/nutrition/recalculate` (10 an hour), run the pass
  again over every line it may fill. It answers `202` at once with
  `{"pending": true, "ai_ready": ...}`.
- **Status on the recipe page.** While a recipe waits and an AI server on
  your network can complete it, the page says "Nutrition is being completed
  by AI."; after 3 failed passes it says the pass will be tried again. With
  only an internet provider it shows "Not filled yet. Recalculate to
  complete it with AI." instead.
- Two general AI tasks, `ingredient_normalize` ("Ingredient matching" in
  Settings) and `nutrition_estimate` ("Nutrition estimates"). They send
  recipe content only: the servings, the ingredient lines and the English
  food names. Neither has a task cap; each is bounded by the provider's cap
  for the fast model.

### Changed

- **Values you type and entries you pick are kept.** The AI pass never
  touches a line with values you typed (`user`, or `manual` with values) or
  a line whose dataset entry you picked in the ingredient review. A pick is
  now stored (`nutrition_picked`) and survives every save that leaves its
  line unchanged, the raw-text view of the edit form included. Changing
  that line's name, amount or unit makes it a new line and drops the pick,
  so pick the entry again after such a change. Picks made before 4.2.0 were
  not recorded: 4.1.x stored a picked entry exactly like an automatic
  match, so the first pass after the upgrade treats those lines like any
  other and may replace the entry. Values you typed are kept. Pick the
  entry again where the new match is wrong; a pick made in 4.2.0 is
  recorded.
- **An unchanged save keeps what the AI filled.** Saving the edit form
  without changing a line keeps that line's AI values, its pick or your
  typed values. A line you change is resolved as before and filled again by
  the next pass.
- **Ingredient badges show the source.** On the recipe page the badge of
  each counted ingredient is now the source alone ("USDA", "Open Food
  Facts", "AI estimate", "Manual", or "No source"); the confidence stays in
  the badge's colour and tooltip. Values you typed, shown as "Reviewed"
  before, are now "Manual". In the edit form's review a `manual` line with
  values is "Manual" instead of "Unmatched". This applies with or without
  AI.
- The edit form's ingredient review shows the stored values and badges of
  the lines you did not change, so lines the AI already filled are counted
  and do not ask for "Save with gaps".
- `GET /api/recipes/<id>` adds `nutrition_ai` (`pending`, `retrying`,
  `completes_in_background`, `can_recalculate`) and, per ingredient,
  `nutrition_match_name` and the new provenance columns.
  `POST /api/nutrition/ingredients/preview` takes an optional `recipe_id`.
- A request can no longer store its own values labelled as filled by the
  AI: a `nutrition_basis` starting with `ai_` is replaced, and
  `nutrition_source: "ai"` with values is stored as `user`, as any source
  other than `usda` or `off` was. Only an unchanged line keeps an AI label
  it already had.
- The service worker cache moves to `king-static-v18`.

### Fixed

- **An unchanged save no longer clears typed nutrition values.** The edit
  form resolves its lines again before saving, so a line with values you
  had typed came back with the dataset's values, or none, even when you
  had not changed it. This was wrong before 4.2.0 too. The values are now
  kept unless you send different ones.

### Security

- SECURITY.md "AI Provider Privacy" lists what the two nutrition tasks send:
  a recipe's servings and ingredient lines, and the English food names the
  AI returned; never the recipe name, its steps or household data. An
  internet provider can receive them only in the pass right after a save
  that includes the ingredients (a new recipe, or an edit that sends its
  ingredient list) or after Recalculate, and only if it is enabled. The
  backlog and the retries use only private providers. To keep recipe lines
  off internet providers, disable them. Private means the address only: a
  private provider that forwards requests, such as a gateway in front of an
  internet model, passes the lines on.
- AI stays optional. With no AI set up nothing fails: Save is unchanged,
  recipes simply stay waiting, and the recipe page shows no AI note or
  button.

### Developer-facing

- `ai.run(task, allow_hosted=False, ...)` and
  `ai.available(task, allow_hosted=False)` drop every hosted provider from
  the candidates; with none left the run ends `not_configured` and sends
  nothing. No task input may be named `allow_hosted`.
- `nutrition/ai_fill.py` is the fill pass and the save's carry-over
  (`keep_provenance`); `nutrition/ai_worker.py` is the background worker.
  `gunicorn.conf.py` starts the worker thread in the Gunicorn worker
  process only, so the tests and `scripts/smoke-api.py` run no thread.
- `scripts/check-ai-provider.py` has golden samples for both tasks, with
  Italian ingredient lines.
- The suite has 1620 tests.

### Migration

- SQLite schema version `10`. `recipe_ingredients` gains `nutrition_key`,
  `nutrition_grams`, `grams_estimated` and `nutrition_picked`, and its
  `nutrition_source` check accepts `ai`; the table is rebuilt with every
  row, id and value unchanged. `recipes` gains `nutrition_ai_pending_at`,
  `nutrition_ai_done_at`, `nutrition_ai_attempted_at`,
  `nutrition_ai_attempts` and `nutrition_ai_error`, and every recipe that
  is not archived is marked pending. The usual
  `data.db.pre-v9-to-v10.<timestamp>` backup is written before it runs.
- Rollback: 4.1.x refuses a version 10 database, so going back needs the
  stopped backup taken before the deploy.
- The first page load after the upgrade may still run the previous
  release's cached JavaScript; reload once.

## 4.1.1 - 2026-12-22

### Fixed

- **Recipe Save no longer looks dead.** Save first checks the ingredients,
  and on a large nutrition index that check could take a minute with no
  sign of progress, so a second press sent it again. The status line now
  says "Checking ingredients…" at once, then "Saving…", and further presses
  are ignored until the first one finishes (the button keeps its focus and
  is marked `aria-disabled`). Check nutrition behaves the same way. The
  status line is a `role="status"` region.
- **Nutrition lookups use indexes.** The name lookups behind the ingredient
  preview, recipe save, pantry entry and the match search no longer read
  every row: exact and prefix matches search a name index, and each source
  is queried on its own, USDA first, so a USDA match reads only USDA rows.
  A lookup that misses no longer repeats queries that cannot find
  anything. The matches themselves are unchanged (same rows, same order;
  between equally good rows the one stored first still wins).

### Added

- **An index on `(source, name)`** in the nutrition index
  (`idx_ingredients_source_name`). New and refreshed indexes get it when
  they are built.
- **`python -m nutrition.bootstrap --add-indexes`** adds the missing
  indexes to an existing `nutrition.db` without a download or a rebuild.
  It is idempotent, leaves the rows as they are and swaps the file in
  atomically. See "Nutrition Index" in `docs/HANDBOOK.md`.

### Developer-facing

- `tests/test_nutrition_lookup.py` pins the match results (written against
  4.1.0), checks the query plans, a dataset without the new index, the
  `--add-indexes` swap and owner rules, and the Save and Check nutrition
  guards.
- The service worker cache is `king-static-v17`.
- The suite has 1375 tests.

### Migration

- No schema change in `data.db`. Without the new nutrition index the app
  works as before, only slower; after deploying 4.1.1, run
  `--add-indexes` once on the existing `nutrition.db`, or wait for the
  next refresh.

## 4.1.0 - 2026-12-21

### Added

- **Confirm a private provider as local.**
  `POST /api/ai/providers/<id>/confirm-local` confirms that a private
  provider runs on machines you control, and `DELETE` on the same route
  revokes it (30 an hour each; neither is allowed while setup is
  unfinished). A confirmation is refused for Gemini, for a provider with a
  `boundary_violation_at` mark and for any class but private. It is stored
  with the base URL it was given for and holds only while the provider has
  that URL. `GET /api/ai/providers` shows `local_confirmed` and
  `local_confirmed_at`. In Settings, "Confirm as local" opens a native
  `<dialog>` that carries the caveat (below), and Revoke is offered for a
  confirmed provider.
- **Household data for a local AI.** A task marked personal can now reach a
  provider, but only one confirmed as local, and only after that attempt's
  own address check found the confirmed URL, no mark and private addresses
  only. It receives the household data as blocks: pantry list, items
  expiring soon, targets (goal, weight and the calorie and macro targets;
  never height, age, sex or activity level), preferences (allergies,
  dislikes, equipment, shops, and favourite recipes by name, archived ones
  left out), recent meals, the week plan and one receipt's text. Each block
  reads named columns, has row and size limits and is written as JSON
  Lines. A receipt is skipped when it is discarded, and every number of 8
  digits or more is replaced with `[number]` before sending (card, loyalty,
  phone and barcode numbers; SECURITY.md lists the limits). With no
  confirmed provider, nothing is read or sent. In this release only the
  household data test sends a block.
- **Preview household context.** `GET /api/ai/context-preview` (60 an hour)
  returns the blocks exactly as a request would carry them, built by the
  same call an attempt makes. The defaults are the last 7 days of meals and
  this week's plan; a receipt appears only when named. It reads the
  database only: no provider is needed and nothing is sent.
- **Test with household data.** `POST /api/ai/providers/<id>/self-test` (10
  an hour, at most 20 a day) sends a confirmed local provider the pantry
  list and asks how many items it holds, then compares the answer with the
  true count. It answers a fixed sentence, never the model's text. A
  provider that is not confirmed answers `409`. With an empty pantry
  nothing is sent and the answer is "Not tested".
- **Where your data went.** AI activity in Settings opens with a table
  (`ledger` in `GET /api/ai/usage`, for today, 7 days and 30 days) of the
  tries of general requests and of household data, by destination: a local
  AI you confirmed, your network but not confirmed, the internet, or
  nothing sent. It counts tries, not requests. A try that started or
  failed counts as sent (part of it may have arrived). A try stopped by the
  transport's connection checks reads "stopped at the connection check,
  nothing sent", and any pair the code cannot write is shown first as
  unexpected.
- **"Typed recipe requests stay on your local AI".** A switch in Settings
  (`ai_generate_local_only`, off by default, kept in `settings_kv` and in
  the portable exports). On, Generate with AI runs `recipe_generate_local`:
  the same prompt, schema and limits, registered as personal, so the typed
  text goes only to a provider confirmed as local, or nowhere
  (`local_ai_required`). It sends no household data. Both tasks share the 5
  a day limit. The switch is
  read on the server for every request, and if it cannot be read the route
  answers `503` and sends nothing. `GET /api/ai/status` names the task in
  `generate_task`, and the Recipes and Today pages show where a request
  will go.

### Changed

- **Drift ends a local confirmation.** Any boundary violation (a class
  change, a refused address, a redirect in a run or in a Test) clears the
  confirmation in the same write that sets the mark. A passing Test
  clears the mark but brings the provider back as private and
  unconfirmed; confirm it again to send it household data.
- `recipe_generate`, `recipe_import_page` and `translate_terms` stay
  general tasks: no household data. The "household data never reaches a
  hosted request" canary now runs with real household blocks in every
  scenario.
- The service worker cache moves to `king-static-v16`.

### Security

- The confirmation dialog and SECURITY.md carry the same caveat: confirm
  only a server on machines you run that forwards requests only to
  machines you run. King checks addresses, not what a gateway does with a
  request, so revoke if where it forwards requests changes.
- SECURITY.md "AI Provider Privacy" is rewritten for household data: the
  confirmation, drift, the blocks and what each reads, receipt redaction
  and its limits, the preview and test, the switch and the ledger.

### Developer-facing

- `ai/personal.py` builds the household blocks, and only `ai/router.py`
  imports it. `boundary.verify_local()` is the only way to a local
  endpoint, and the transport sends a personal request only to one.
- `scripts/check-ai-provider.py` always tests the generic routing, even
  with the switch on; it does not test confirmation or household data.
- The suite has 1356 tests.

### Migration

- No schema change: the schema stays at version `9`. A 4.0.0 install
  upgrades in place.
- Nothing is confirmed after the upgrade. To use household data, confirm a
  provider in Settings (after checking where it forwards requests) and
  run "Test with household data".

## 4.0.0 - 2026-12-21

### Breaking

- `GET /api/llm/budget` is removed (deprecated in 3.2.0). Use
  `GET /api/ai/usage`.
- `POST /api/settings/test/gemini` is removed (deprecated in 3.2.0). Use
  `POST /api/ai/providers/<id>/test`.
- `PATCH /api/settings/secrets` is removed. A key is set, changed or removed
  with `PATCH /api/ai/providers/<id>` (`key`), or given when the provider is
  created with `POST /api/ai/providers`.
- The `env` field of `GET /api/settings` is removed. `GET /api/ai/providers`
  says per provider whether a key is set and its length (`key`: `{set,
  length}`); no route returns a key.
- New backups no longer contain `app.env` (`contains_app_env` is `false`), so
  `SECRET_KEY` and the AI provider keys are not in them. After a restore, keep
  the current `runtime/app.env` or create one with
  `scripts/init-local-env.py`, and enter the provider keys again. Backups made
  by earlier releases that hold `app.env` still validate and stage as before
  (same format version).
- `PATCH /api/ai/providers/<id>` answers `400` instead of `422` for a refused
  change, with `{error, field}` where a field is at fault.

### Added

- **An OpenAI-compatible provider.** A server that speaks the OpenAI chat
  API (for example Ollama, llama.cpp or LM Studio) can be added as a
  provider next to Gemini, on a private network or on the internet. The key
  is optional; when set it is sent as `Authorization: Bearer`. It asks for
  structured output at the best level the server accepts (`json_schema`,
  then `json_object`, then plain instructions), steps down when the server
  refuses a level, and remembers the level for the life of the process.
  `GET /api/ai/providers` shows it as `rung`.
- **Address classes.** Each provider's base URL is classified when it is
  saved and again before every attempt, from every IPv4 and IPv6 address of
  its name: private (loopback, 10/8, 172.16/12, 192.168/16, 100.64/10,
  fc00::/7; plain `http://` allowed), hosted (public addresses, `https://`
  required), or refused (anything else, or a mix; the URL cannot be saved).
  A name that does not resolve is not saved. An enabled hosted provider other
  than Gemini needs a daily cap for every role it has a model for.
- **Pinned connections and drift.** A request goes only to the addresses its
  attempt resolved, and the connected peer is checked before TLS and before
  any request byte. A provider whose address no longer has the class it was
  saved with is marked (`boundary_violation_at`, kept across restarts),
  nothing is sent, and it is skipped until a passing Test finds the saved
  class again or its URL is changed. Gemini is checked the same way.
- **Fallback across providers.** Providers are tried in the order set in
  Settings, and a failure moves on to the next enabled one, hosted ones
  included. To keep recipe text on your network, disable the hosted
  providers.
- **Add, delete and order providers.** `POST /api/ai/providers`
  (`kind` `gemini` or `openai_compat`, `label`, `base_url`, `enabled`,
  `priority`, `models`, `daily_caps`, `context_tokens`, `key`),
  `DELETE /api/ai/providers/<id>` and `POST /api/ai/providers/order`
  (`{"ids": [...]}`, every id once). `PATCH /api/ai/providers/<id>` now also
  takes `label`, `base_url`, `context_tokens` and `key` (a string sets the
  key, `null` removes it). Gemini can be deleted like any provider and is not
  created again at start-up; it can be added back. A key must be printable
  with no spaces, quotes, `#`, `$` or backslashes, and a label must be one
  line of 1 to 60 characters without invisible formatting characters. A
  deleted provider's key line in `app.env` is written empty.
  `GET /api/ai/providers` also lists the kinds that can be added, the
  suggested daily cap for an internet provider (50) and
  `context_tokens_min`.
- **Rate limits.** `PATCH /api/ai/providers/<id>` 60 an hour,
  `POST /api/ai/providers/order` 60 an hour, `DELETE /api/ai/providers/<id>`
  30 an hour; `POST /api/ai/providers` is 30 an hour.
- **A size check before sending.** A provider with a context figure (the
  owner's, else 4096 for a private provider; a hosted one has none unless
  set) gets a request only when the prompt and a useful answer fit. For an
  OpenAI-compatible provider the output limit is cut to the room left, down
  to a per-task minimum; a provider that cannot take the text is skipped
  and the skip is recorded in AI activity. When length is the only obstacle
  for every provider, the task answers `422` with a "too long" sentence; a
  URL import answers that the page is too long and says to copy the recipe
  and use "Paste raw text", or to add a provider with a larger context.
- **The context figure.** `context_tokens` per provider (`context_tokens_set`
  is the owner's figure, `context_tokens` the one in force,
  `context_tokens_default` the class default). It cannot be set below
  `context_tokens_min` for its kind (the shortest request of every AI feature
  needs that much). It is kept in `settings_kv` and left out of the portable
  exports.
- **Test sentences for a server with no key.** A passing Test says "The
  server answered and the models exist." A 401 or 403 says the server may
  need a key, and a failure does not mention a key. New sentences cover an
  address that cannot be resolved, an address whose class changed, a model
  missing from the server's list, and a base URL with no model list (it
  usually ends in `/v1`).
- **AI usage names the provider.** Rows in `GET /api/ai/usage` carry
  `provider_id` and `provider_deleted`.
- **The setup wizard has an AI step** on the review page: No AI (the default),
  Local server, or a Gemini key, with "Save and test". Choosing "Local
  server" turns an enabled Gemini off (its key is kept), the keyless
  Gemini of a fresh install included. While setup is unfinished the setup
  gate lets through only `GET` and `POST /api/ai/providers`,
  `PATCH /api/ai/providers/<id>` and `POST /api/ai/providers/<id>/test`;
  delete and order wait until setup is finished.
- **Settings: AI provider cards.** Add, edit, delete, reorder and test
  providers, set a context figure, and remove a key, each with a
  confirmation where data is lost.
- `scripts/check-ai-provider.py` runs the golden samples in
  `tests/fixtures/ai/` through the configured providers. Manual only, never
  in CI: run it with
  `docker exec -it <king container> python scripts/check-ai-provider.py`.
  It uses the daily caps (2 of the 5 recipe generations) and writes
  `ai_calls` rows.
- `compose.ai-network.example.yaml`: a template overlay that joins the app to
  an existing Docker network to reach an AI server by name. Every container on
  that network reaches the app's HTTP port with owner rights; see SECURITY.md.
- SECURITY.md "AI Provider Privacy": what a provider receives, address
  classes, pinning, drift, fallback, and what a backup holds.

### Changed

- **Settings on a phone.** Under 480 px wide, the label and value rows of
  Settings shrink to fit instead of scrolling the page sideways.
- The service worker cache moves to `king-static-v15`.
- `cryptography` moves from 50.0.2 to 51.0.1. Backups written under the old
  version read under the new one, and the reverse.

### Developer-facing

- The golden samples in `tests/fixtures/ai/` and `scripts/check-ai-provider.py`
  ship in the image (`.dockerignore` lets `tests/fixtures/ai/` through).
- The suite has 1172 tests.

### Migration

- No schema change: the schema stays at version `9`.
- `AI_PROVIDER_<n>_API_KEY` lines in `app.env` belong to the provider id, not
  its URL. Restoring a database from another install, or one where a provider
  had another base URL, while keeping the current `app.env` can send a kept
  key to a different server. Changing a provider's base URL does not clear
  its key.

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
