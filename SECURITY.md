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
`GET {base}/models`), never household data.

A provider receives the task's fixed instructions, the model name, and only
the task's declared input: the text typed into the AI recipe request, the text
of a recipe page fetched from a URL you give when recipe-scrapers cannot read
it, or the English names of a saved recipe and its ingredients that neither
the translation cache nor the built-in dictionary knows (sent in the
background after the save). Profile, pantry, meal history, and other household
data are not task inputs; a personal task is refused before any provider is
consulted. The key travels in a header (`x-goog-api-key` for Gemini,
`Authorization: Bearer` when an OpenAI-compatible provider has one), never in
the URL. Keys are stored only in `runtime/app.env` (mode `0600`;
`GEMINI_API_KEY`, `AI_PROVIDER_<n>_API_KEY`), which Compose also passes to the
container's environment; a backup made by an earlier release may hold that
file too (see Secret Handling). The API reports only whether a key is set and
its length. A provider can observe what it receives, request times, and the
address the request comes from. The AI activity log keeps attempt metadata
(time, task, provider, model, status, a fixed error code, token counts,
duration), never prompt, reply, or provider error text, and drops rows older
than 90 days at start-up.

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

Name resolution waits at most 5 seconds when saving and 2 before an attempt.
A name that does not resolve, a timeout, or `0.0.0.0` / `::` alone or next to
real addresses (a DNS blocker's answer) is a failed lookup: the URL is not
saved, or the attempt sends nothing and counts as a connection failure.

Each request is pinned to the addresses its attempt resolved: the name is not
resolved again, and the connected peer is checked against the dialled address
before TLS and before any request byte; a mismatch sends nothing. The Host
header and TLS server name stay the provider's name (a URL with an IP literal
sends no SNI); over https the certificate is verified with certifi's CAs.
Environment proxy, CA, and netrc settings are ignored, and redirects are never
followed.

Drift, an attempt or a manual Test finding another class or a refused
address, sends nothing and sets the provider's persistent
`boundary_violation_at` mark: a private name now resolving to a public
address, or a hosted name (Gemini's too) answered with a private one. The
provider is skipped until a passing manual Test finds the stored class again
or its URL is changed to a different one; saving the same URL does not clear
the mark, and Gemini's URL cannot be changed.

Providers are tried in the order set under Settings > AI providers, and a
failure falls back to the next enabled one, possibly hosted, with the same
inputs. To use local AI only, disable every hosted (internet) provider, as the
hint under the provider list says; a disabled provider runs no task (its
manual Test still runs, as above). An enabled hosted
provider other than Gemini needs a daily cap for every role it has a model
for.

Provider keys stay out of new backups (see Secret Handling), but a full
backup holds the database, including the provider list (labels, base URLs,
models, caps) and the AI activity log; portable exports leave both out.

Joining the app to a shared Docker network to reach an AI server by name
(`compose.ai-network.example.yaml`) is an accepted exposure: every container on
that network reaches the app's HTTP port directly, with owner rights.
`KING_BIND_ADDRESS`, CSRF tokens, and `TRUSTED_HOSTS` do not limit it; only
trusted containers may join that network.
