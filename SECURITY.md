# Security Policy

## Supported Version

Security fixes are applied to the current `4.x` release line. Older snapshots
are unsupported.

## Reporting

Do not open a public issue for a suspected vulnerability. Use the repository
host's private vulnerability-reporting feature, or contact the maintainer
through a private channel listed on the repository profile. Include affected
version, reproduction steps, impact, and any suggested mitigation.

## Deployment Boundary

King of Meal Prep is a single-household private application with **no
sign-in**. Anyone who can open a connection to it can read and change
everything (recipes, pantry, body profile, exports, backups) and can use the
stored provider keys, although their values are never returned. The network
boundary is the only access control.

It must therefore listen only on loopback, on a private network whose every
device you trust (for example a personal VPN or tailnet), or behind a reverse
proxy that authenticates each request itself. It is not designed as a public or
multi-tenant service, and it must never be reachable from the internet
directly.

Production deployments should:

- set a random `SECRET_KEY` (it signs the cookie that holds the CSRF token);
- set `FORCE_HTTPS=true` behind exactly one trusted proxy;
- restrict `TRUSTED_HOSTS` to the real hostname plus local health-check names;
- keep `runtime/app.env`, SQLite files, and backups mode `0600`;
- mount the source and root filesystem read-only where practical;
- drop Linux capabilities and enable `no-new-privileges`;
- back up SQLite before deployment and retain filesystem snapshots;
- update dependencies and rebuild the image regularly.

## Existing Controls

- per-session CSRF token plus requested-with validation on every write, held
  in an HttpOnly, Secure-in-HTTPS, SameSite=Strict cookie, so a web page open
  in a browser that can reach the app cannot change data through it
- exact trusted-host validation (which also stops DNS rebinding) and defensive
  response headers; no CORS header is ever sent
- OCR, generation, and barcode-lookup rate limits: per-client limits on
  receipt OCR, barcode lookups, AI recipe generation (`10 per hour`) and
  recipe import from a URL (`30 per hour`), plus per-day caps on AI calls,
  counted in the database: per task (5 generated recipes, 100 pages sent to
  AI import; runs that failed do not count) and per provider model role
  (attempts started or succeeded)
- parameterized SQL, foreign keys, explicit state transactions, and ledgers
- SSRF-resistant recipe fetching with DNS/IP validation, connection pinning,
  redirect revalidation, proxy bypass, response limits, and timeouts
- image size/type checks before receipt OCR
- metadata-stripped, dimension- and storage-bounded review images
- bounded, redirect-free, proxy-independent Open Food Facts requests
- portable exports that omit secrets, image bodies, and transient auth/provider
  state, with CSV formula-injection protection
- AES-256-GCM full backups using scrypt-derived keys and authenticated headers
- strict archive, SQLite integrity, foreign-key, and schema validation before
  a backup can be staged for restore
- secret-redacted settings responses and structured log redaction, which
  also covers AI provider keys and key-bearing request headers
- a non-root, read-only, capability-free reference container

## Secret Handling

Never commit or attach:

- `runtime/app.env` or any `.env` file;
- databases, WAL/SHM files, backups, nutrition datasets, or exports;
- API keys or session cookies;
- logs or screenshots containing household, pantry, body-profile, or network
  details.

The committed `app.env.example` contains names and safe defaults only.

Portable exports do not include credentials or stored image bodies, but they
still contain recipes, pantry contents, meal history, profile settings, and
other private household data. Treat them as confidential.

A `.kingbackup` contains the database and stored product/receipt photos. It
does not contain `app.env`, so `SECRET_KEY` and AI provider keys stay out of
new backups; a restore needs a fresh `app.env` from
`scripts/init-local-env.py` and the provider keys entered again. A backup made
by an earlier release may still contain `app.env`; the restore CLI stages it
as before, so keep such backups as protected as the secrets file itself.
Encryption does not make a weak or reused passphrase safe. Store the
backup and passphrase separately, never place the passphrase in a command line
or repository, and validate a backup before depending on it. The restore CLI
only stages files in an empty directory; an operator must stop the app and
perform the final replacement deliberately.

## Online Barcode Privacy

Online barcode lookup is enabled by default and can be disabled under
Settings > Scanning. After saved products, the bundled index, and the local
cache miss, the app sends the normalized barcode over HTTPS to
`world.openfoodfacts.org`. For standard GTINs, it may try equivalent
zero-padded representations in successive requests.

Open Food Facts can observe those values, request times, and the server's
public egress IP. The request does not include profile measurements, pantry
contents, recipes, meal history, credentials, cookies, or the administrator
username. Successful responses are cached locally for 90 days and misses for
24 hours.

The review inbox can open an Open Food Facts product page for a valid unknown
GTIN. Following that link is a separate browser request governed by Open Food
Facts' own privacy policy; no photo or household data is uploaded
automatically.

## AI Provider Privacy

AI is optional: with no enabled provider able to run a task, the AI features
are off, no task sends anything, and the rest of the app works unchanged. The
manual Test in Settings is separate: it runs on any saved provider, disabled
ones included, and sends its saved key, if any, with a fixed probe (Gemini: a
token count of a fixed text per model; OpenAI-compatible:
`GET {base}/models`), never household data. "Test with household data" is
another button (see Preview and Household Test).

Each task is general or personal. A general task can go to any eligible
provider. It receives the task's fixed instructions, the model name, and only
the task's declared input: the text typed into the AI recipe request, the text
of a recipe page fetched from a URL you give when recipe-scrapers cannot read
it, the English names of a saved recipe and its ingredients that neither
the translation cache nor the built-in dictionary knows (sent in the
background after the save), or, for AI nutrition, a recipe's servings and
ingredient lines, the English food names the AI returned for them and the
names of USDA entries (see
AI Nutrition). No general task takes household data. A personal
task goes only to a provider confirmed as local (see Household Data). The key
travels in a header (`x-goog-api-key` for Gemini, `Authorization: Bearer` when
an OpenAI-compatible provider has one), never in the URL. Keys are stored
only in `runtime/app.env` (mode `0600`; `GEMINI_API_KEY`,
`AI_PROVIDER_<n>_API_KEY`), which Compose also passes to the container's
environment; a backup made by an earlier release may hold that file too (see
Secret Handling). The API reports only whether a key is set and its length. A
provider can observe what it receives, request times, and the address the
request comes from. The AI activity log keeps attempt metadata (time, task,
whether it was general or personal, provider, where it went, model, status, a
fixed error code, token counts, duration), never prompt, reply, or provider
error text, and drops rows older than 90 days at start-up.

Each provider has an address class, decided from its base URL when saved and
again before every attempt, from every IPv4 and IPv6 address of the name:

- private: all in 127.0.0.0/8, ::1, 10.0.0.0/8, 172.16.0.0/12,
  192.168.0.0/16, 100.64.0.0/10, or fc00::/7. Plain `http://` is accepted,
  so a key set for such a provider crosses that network unencrypted.
  100.64.0.0/10 is also ISP carrier-grade NAT space, so traffic to a
  provider there may cross the ISP's network.
- hosted: all public, and the URL must use `https://`. Gemini is always
  hosted. NAT64 (64:ff9b::/96) is hosted only when the IPv4 it carries is.
- refused, so the URL cannot be saved: any other address, for example
  link-local, documentation, benchmarking (198.18.0.0/15, 2001:2::/48),
  multicast, reserved, discard (100::/64), site-local (fec0::/10), and zoned
  addresses; 0.0.0.0/8 other than 0.0.0.0 itself; relay-dependent IPv6 forms
  (6to4, Teredo, local-use NAT64, IPv4-compatible); NAT64 carrying a
  non-public IPv4; a literal `0.0.0.0` or `[::]` in the URL; or a mix of both
  classes. One refused address refuses the whole answer.

Name resolution waits at most 5 seconds when saving or confirming and 2
before an attempt. A name that does not resolve, a timeout, or `0.0.0.0` /
`::` alone or next to real addresses (a DNS blocker's answer) is a failed
lookup: the URL is not saved, or the attempt sends nothing and counts as a
connection failure.

Each request is pinned to the addresses its attempt resolved: the name is not
resolved again, and the connected peer is checked against the dialled address
before TLS and before any request byte; a mismatch sends nothing. The Host
header and TLS server name stay the provider's name (a URL with an IP literal
sends no SNI); over https the certificate is verified with certifi's CAs.
Environment proxy, CA, and netrc settings are ignored, and redirects are never
followed.

Drift sets the provider's persistent `boundary_violation_at` mark. It is an
attempt or a manual Test finding another class or a refused address (a
private name now resolving to a public address, or a hosted name, Gemini's
too, answered with a private one), and then nothing is sent; or a provider
confirmed as local answering with a redirect (3xx), which is not followed.
The provider is skipped until a passing manual Test finds the stored class
again or its URL is changed to a different one; saving the same URL does not
clear the mark, and Gemini's URL cannot be changed. Drift also ends a local
confirmation (see Confirmed Local Providers).

Providers are tried in the order set under Settings > AI providers. A general
task that fails falls back to the next enabled provider, possibly hosted, with
the same inputs; a personal task falls back only to another provider
confirmed as local. To use local AI only, disable every hosted (internet)
provider, as the hint under the provider list says; a disabled provider runs
no task (its manual Test still runs, as above). An enabled hosted provider
other than Gemini needs a daily cap for every role it has a model for.

Provider keys stay out of new backups (see Secret Handling), but a full
backup holds the database, including the provider list (labels, base URLs,
models, caps, local confirmations) and the AI activity log; portable exports
leave both out.

### AI Nutrition

The AI nutrition pass (4.2.0, extended in 4.3.0) fills the nutrition of
recipe ingredient lines through three general tasks. `ingredient_normalize`
receives the recipe's servings as a number and the ingredient lines it may
fill, each as "quantity unit name" built from the stored line;
`nutrition_pick` receives the English base-food names that the first task
returned and, for each, the names of up to 15 entries of the public USDA
table (each cut to 80 characters); `nutrition_estimate` receives the English
base-food names that are left after the pick. Nothing else is sent: not the
recipe name, its steps, notes or the translated (Italian) names the app
stores, not lines with values you typed or with an entry you picked, and no
household data. Picks made before 4.2.0 were not recorded, so those lines
are sent like any other until you pick again. Answers are validated before
anything is stored, and an AI estimate is stored labelled as one.

A provider at a private address can have a nutrition model, which the three
nutrition tasks use in place of its fast model. It cannot be set on a hosted
provider (Gemini included), and a provider that has one cannot be moved to a
hosted address: a hosted provider needs a daily cap for every model it
serves, and a second model under the fast cap would escape it. The name is
kept in `settings_kv` (`ai_provider_<id>_nutrition_model`), so a full backup
holds it and a portable export does not, like the provider's context figure.

Upgrading to schema 10 marks every recipe that is not archived as waiting
for this pass. That backfill, and every retry after a failed pass, runs only
on private providers: hosted ones, Gemini included, are dropped from the
candidates before anything is sent or reserved, and with no private provider
nothing is sent and the recipes stay waiting. A hosted provider can receive
recipe lines only in the single pass right after a save that includes the
ingredients (a new recipe, or an edit that sends its ingredient list) or
after "Recalculate nutrition with AI", and only if it is enabled and
reached in the provider order. To keep recipe lines off hosted providers,
disable every hosted provider. Private means the address only: a private
provider that forwards requests, such as a gateway in front of an internet
model, passes the lines on, and King cannot see behind it (see Confirmed
Local Providers). No AI is required: with none, nothing is
sent, saving works as before, and recipes stay waiting without an error.

### Confirmed Local Providers

A private provider can be confirmed as local under Settings > AI providers
(`POST /api/ai/providers/<id>/confirm-local`). Confirming states that the
server runs on your own machines, and it is what lets the provider receive
personal tasks. It is refused, and nothing is stored, for Gemini (the
database forbids it too), for a provider with a `boundary_violation_at` mark
(a passing manual Test first), and for a provider whose stored class is not
private or whose base URL, classified again at that moment, is not private
or does not resolve. The confirmation is stored with the base URL it was
given for and holds only while the provider has that URL: an edit of the URL
ends it. Revoke (`DELETE` on the same route) ends it at any time.

Drift ends the confirmation in the same write that sets the mark. A passing
manual Test then clears the mark but does not restore the confirmation: the
provider comes back as an unconfirmed private provider, which receives only
general tasks, and it must be confirmed again before it receives a personal
one. A confirmed provider also receives general tasks, like any private
provider.

King checks addresses, not what a server does with a request. A confirmed
provider may be a gateway that passes requests on to other servers, and King
cannot see where. The confirmation dialog shows this rule, word for word:

> Confirm only a server on machines you run that forwards requests only to
> machines you run; King cannot see behind a gateway, so if where it
> forwards requests changes, revoke the confirmation.

### Household Data

Household data reach a request only as the blocks below. Each block reads
its household rows with one read-only query of named columns (the blocks
that depend on today's date also read the timezone setting), has a row and a
size limit (text values cut to 120 characters), and is written as JSON
Lines:

- pantry list: name, quantity, unit and expiry date of each item in stock
  (at most 100);
- expiring soon: the same for items in stock that expire within 7 days,
  expired ones included;
- targets: goal, weight, the rest-day calorie, protein, carbohydrate and fat
  targets, and the training-day calorie and protein changes; never height,
  age, sex, or activity level;
- preferences: allergies, dislikes, equipment, shops, and favourite recipes
  by name (archived recipes left out);
- recent meals: date, slot, servings, and recipe name or free text of the
  cooked planned meals and logged meals of the last 1 to 14 days;
- week plan: date, slot, servings, status, training-day flag, and recipe name
  for 7 days;
- a receipt: merchant, purchase date, and text lines, with long numbers
  redacted (below); never the photo, and nothing for a discarded receipt.

In this release one feature sends a block: "Test with household data" sends
the pantry list. The other blocks appear only in the preview.

A personal task's candidates are only enabled providers confirmed as local:
never Gemini, another hosted provider, or an unconfirmed private one. With
none, nothing is read or sent and the task answers that a local AI is
required. The blocks are read for an attempt only after that attempt has
resolved the provider's name, found the stored private class, and verified
that the confirmation holds for the provider's current URL, that there is no
mark, and that every address of the answer is private (`verify_local`). The
transport sends a personal request only to an endpoint of the exact type that
check returns, which the router uses for that attempt only and which cannot
be copied, and refuses any other before connecting. The attempt's activity
row is written before sending: the database refuses a personal row for any
destination other than a confirmed local provider, and the destination is
checked against the stored provider.

Receipt redaction replaces with `[number]` every number of 8 digits or more
in the merchant and the text lines, counting digits across groups joined by
spaces, tabs, `/`, `_`, `-`, an en dash, a dot before a group of 3 or 4
digits, or a thousands comma: card, loyalty, phone, VAT, and barcode numbers
and transaction ids. Prices and other numbers under 8 digits stay, except as
below. It is a pattern, not a detector. It also hides amounts of 8 digits or
more; dates of 8 digits written plain or with `/` or `-` (21/12/2026); and a
price grouped in thousands by spaces right after another number and one
space, when together they reach 8 digits (`TV 55 799 356,80` becomes
`TV [number],80`). It leaves numbers under 8 digits (a card's last four
digits, a short code); numbers split by other characters (letters, `:`,
other dashes, " - "); the part of a long number written right before a
decimal part that can be read as a price (the last group of a card number
followed by `,00`); and a number that a column gap (two or more spaces, or a
tab) splits into parts each under 8 digits, followed by a decimal part:
`1234567  8901234,00` stays whole. It does not look for names, addresses, or
e-mail addresses, and no other block is redacted: pantry names, free-text
meals, and preferences go as stored.

### Preview and Household Test

"Preview household context" (`GET /api/ai/context-preview`) shows the
blocks exactly as a request would carry them, built by the same call an
attempt makes: every block by default, a receipt only when one is named, the
meals of the last 7 days and this week's plan unless other values are given.
It reads the database only: no provider is needed or contacted and nothing is
sent.

"Test with household data" (`POST /api/ai/providers/<id>/self-test`) is
offered for a confirmed provider. It sends that provider the pantry list and
a fixed question asking how many items it holds, through the path of every
personal task (checked again for that attempt, logged, at most 20 a day).
The answer is compared with the true count, and only a fixed sentence comes
back: passed, wrong count, no answer, no number, unavailable, too long,
today's limit reached, busy, or could not run. The model's text and the count
are never shown or stored. A provider that is not confirmed as local, or has
a mark, is refused before anything is read or sent. For a confirmed one the
pantry list is read once first, as the preview reads it; with an empty pantry
the test sends nothing and answers "Not tested".

### Typed Recipe Requests

The switch "Typed recipe requests stay on your local AI", under Settings > AI
providers, is off by default. Off, Generate with AI is a general task and can
go to any eligible provider, internet ones included. On, the same request
runs as a personal task, so the typed text goes only to a provider confirmed
as local and verified for that attempt, or nowhere: with none, or none
answering, generation fails and nothing is sent elsewhere. If the switch
cannot be read, generation sends nothing. Either way it sends no household
data, only the fixed instructions and what you type, and both settings share
the limit of 5 a day. With the switch on, these requests are personal tasks,
so "Where your data went" counts them under household data, although they
carry only the typed text.

### Where Your Data Went

AI activity in Settings opens with the table "Where your data went": for
today (UTC), the last 7 days, and the last 30 days, the number of tries of
general requests and of household data, by destination (a local AI you
confirmed, your network but not confirmed as local, the internet, or nothing
sent). Each try is one activity row and counts once: a retry and a fallback
to the next provider are separate tries. A try counts as sent once its row
was written to send it, even if it failed or is still running, since part of
it may have arrived, except a try stopped by the connection checks before
any of the request left (such as a connection that reached the wrong
address): that one counts as nothing sent under its destination, "stopped at
the connection check". A refused run (limit reached, busy, no local AI) and a
provider skipped because the text is too long count as nothing sent. A run
with no AI set up writes no row, and neither does a try stopped by the
address check before its row is written (a failed lookup, drift, or a
provider not verified as local): such tries are not in the table. Each row
keeps where it went when it was written. Only a combination the app cannot
write, such as household data recorded for a provider not confirmed as local,
is shown as an unexpected record, to be reported.

### Shared Docker Network

Joining the app to a shared Docker network to reach an AI server by name
(`compose.ai-network.example.yaml`) is an accepted exposure: every container on
that network reaches the app's HTTP port directly, with owner rights.
`KING_BIND_ADDRESS`, CSRF tokens, and `TRUSTED_HOSTS` do not limit it; only
trusted containers may join that network. Prefer a network created for this
purpose that holds only the app and the AI gateway it calls.
