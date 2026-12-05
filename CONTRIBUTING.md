# Contributing to ha-iletcomfort

Thanks for helping out. This project uses **Conventional Commits** and **release-please** to drive versioning, changelogs, and HACS releases — there is no manual tagging.

## Commit & PR title format

Every PR title (and every commit landing on `main`) **must** start with a Conventional Commits type:

```
<type>[optional scope][!]: <subject>
```

The PR-title check (`.github/workflows/conventional-pr-title.yml`) blocks merges that don't follow this format.

### Types

| Type        | Triggers release | Effect on version (currently 0.x) |
|-------------|------------------|-----------------------------------|
| `feat`      | yes              | minor bump (`0.2.0` → `0.3.0`)    |
| `fix`       | yes              | patch bump (`0.2.0` → `0.2.1`)    |
| `feat!` / `fix!` / `BREAKING CHANGE:` in body | yes | major bump (`0.2.0` → `1.0.0`) |
| `docs`      | no               | —                                 |
| `chore`     | no               | —                                 |
| `ci`        | no               | —                                 |
| `test`      | no               | —                                 |
| `refactor`  | no               | —                                 |
| `style`     | no               | —                                 |
| `perf`      | yes (patch)      | patch bump                        |
| `build`     | no               | —                                 |
| `revert`    | yes (patch)      | patch bump                        |

### Examples

```
feat: add EU region selection to config flow
fix(api): raise AuthError only for 14xxx login codes
docs: document HACS install steps for EU users
chore: bump pytest-homeassistant-custom-component
feat!: drop Python 3.11 support
```

For a breaking change without the `!`, include a `BREAKING CHANGE:` paragraph in the commit body.

## How a release happens

1. Land your PR on `main` with a Conventional Commits title.
2. `release-please` notices the unreleased `feat:` / `fix:` commits and opens (or updates) a **release PR** titled something like `chore(main): release 0.3.0`. That PR contains the version bump in `custom_components/iletcomfort/manifest.json` and a new `CHANGELOG.md` entry.
3. Merge the release PR. `release-please` then:
   - tags the commit as `v0.3.0`
   - creates a GitHub Release with the changelog as the body
4. HACS picks up the new release within ~1 hour and shows installed users an "Update available" prompt.

You never run `git tag` by hand.

## Running tests locally

Local and CI environments share the same Python version (`.python-version`) and
pinned dependency versions (`uv.lock`):

```bash
uv sync --frozen
uv run pytest tests/
uv run ruff check .
uv run mypy custom_components/iletcomfort/
```

The suite runs in parallel with `pytest-xdist` (installed with
`pytest-homeassistant-custom-component`): `uv run pytest tests/ -n 6` takes about 10 s
instead of about 30 s. Choose a worker count of about the number of performance cores;
on an Apple Silicon Mac `-n auto` also uses the efficiency cores and is slower. A test
that uses `hass` gets the custom integration enabled automatically (`tests/conftest.py`);
other tests do not start Home Assistant. Regenerate the diagnostics golden file
(`ILET_UPDATE_DIAGNOSTICS_GOLDEN=1`) without `-n`: every worker rewrites the same file.

To upgrade locked dev dependencies intentionally, run `uv lock --upgrade` and
commit the updated `uv.lock`.

CI runs `ruff`, `mypy`, and `pytest` in a single job on every PR via `.github/workflows/tests.yml`, plus `hassfest` and `HACS` validation on non-release PRs via `.github/workflows/validate.yml`. On a push to `main`, `.github/workflows/release-please.yml` opens/updates the release PR immediately for normal merges, and gates release commits (`chore(main): release ...`) on `validate.yml` (`hassfest` + `HACS`) before creating the release and building the HACS zip.

## Changing UI text

Home Assistant shows a custom integration's config flow, options flow, selector
and Repair text from `custom_components/iletcomfort/translations/en.json`. It does
not read `strings.json`. Edit `strings.json`, then copy it:

```bash
cp custom_components/iletcomfort/strings.json custom_components/iletcomfort/translations/en.json
```

`tests/test_translations.py` fails if the two files differ, or if the code uses an
error, step, form field, selector option, abort reason, placeholder or Repair issue
key that has no text.

### Contributing community localizations

Community translations live in `custom_components/iletcomfort/translations/<lang>.json`
(using standard Home Assistant BCP-47 / ISO 639-1 codes such as `de.json`, `pl.json`,
`fr.json`, `it.json`, `es.json`, `pt.json`, `nl.json`, `bg.json`).

To add or update a language:

1. Copy `custom_components/iletcomfort/translations/en.json` to `translations/<lang>.json`
   (or edit the existing locale file).
2. Translate the string values while keeping:
   - all JSON keys unchanged,
   - every `{placeholder}` (such as `{appliance_code}`, `{error}`, `{reason}`, `{mode}`, `{value}`, `{option}`, `{feature}`) exact and untranslated,
   - technical identifiers (`iLetComfort`, `Dollin`, `MQTT`, `171H120F`, `KJRH-120L`, `0x10`, `coordinator.push`, `snapshot`, `pages`, `subtypes`, `energy_temp_profile`) recognizable,
   - no `[%key:...%]` references (HA core tooling only).
3. Partial translations are supported (Home Assistant falls back to `en.json` for omitted keys).
4. Validate locally before opening a PR:

```bash
uv run pytest tests/test_translations.py
```

`tests/test_translations.py` automatically verifies every `translations/<lang>.json` file
for valid JSON, non-empty strings, no stale/unknown keys, no `[%key:...%]` references, and
exact `{placeholder}` parity with `en.json`.

## Mandatory Pre-PR Self-Review (Clean Context)

Before opening or pushing a PR for review, **always perform a self-review of the full diff in a fresh, clean context** (for AI agents: invoke an independent read-only subagent with zero shared session bias; for humans: review the complete `git diff main...HEAD` from scratch).

Check explicitly for:
1. **Correctness & edge cases:** cache fallbacks, MQTT push vs. poll parity, transient cloud errors vs. permanent capability latching, listener teardown on unload/profile change.
2. **Backwards compatibility:** HA entity `unique_id`, `device_class`, `state_class`, `native_unit_of_measurement`, and `ConfigEntry` rollback safety (`tests/test_hardware_corpus.py`).
3. **Privacy & redaction:** no tokens, credentials, full `applianceCode`, or per-device serials in logs, diagnostics, or test fixtures.
4. **Local quality gates:** `pytest`, `ruff check .`, and `mypy custom_components/iletcomfort/` all green before pushing.

## Reading raw C3 frames (`scripts/c3_probe.py`)

A dev-only, **read-only** probe for `sn8 171H120F` units: it sends C3 queries
(message type `0x03`) and decodes the replies; it cannot send control frames.
Put exactly these keys in a git-ignored `.env` in the repository root — no
other key is read:

```
ILET_EMAIL=...
ILET_PASSWORD=...
ILET_REGION=eu
```

Disable the Home Assistant integration first (one active session per account),
then run `python3 scripts/c3_probe.py status`, `probe` (every known query body
type) or `decode "<hex>"` (offline). Replies are appended to the git-ignored
`captures/c3_probe.jsonl` without account data, tokens or the full appliance
code.

## Fetching a vendor plugin bundle (reverse-engineering aid)

`scripts/fetch_plugin.py` downloads the vendor's own per-model plugin bundle from the Dollin cloud. For `0xC3` that bundle is a [Weex](https://weex.apache.org/) package — one readable (minified) JS file per app screen — and it is the vendor's source of truth for **control field names, their value domains, and the fault-code table**.

This is a **development tool only**. Nothing under `custom_components/` imports it, and it is never loaded at runtime.

Why it exists: it beats guessing control-frame layouts from status-frame offsets, and it does not need a packet capture. Capture is a dead end on Android anyway — the Android app controls the appliance over **MQTT (TLS :8883)**, which an HTTP proxy cannot intercept (see issue #42). Credit for the technique: @dzerik in issue #48.

### Usage

```bash
export ILETCOMFORT_ACCOUNT='you@example.com'
export ILETCOMFORT_PASSWORD='...'

# look up what is available without downloading
python3 scripts/fetch_plugin.py --model 17100007 --metadata-only

# download and unpack
python3 scripts/fetch_plugin.py --model 17100007 --unpack
```

`--model` takes an **`sn8` model code** (e.g. `17100007`), not a per-device serial. Find yours in a diagnostics download under the `appliance` block.

### How it works

It POSTs to `/v1/product/upgrade/plugin/get/latest` claiming the installed plugin version is `0.0.0`. The server then believes the client is out of date and answers with a `packageUrl`; claim the real version and it correctly reports you are already current and returns **no URL** (`code=0` with metadata but no `packageUrl`).

Two protocol details that are easy to get wrong, both established against the live endpoint:

- the request body must be signed with the **iot-key** prefix (`meicloud`), not the app-key prefix used by other v1 calls — otherwise `code=3301 Signature Failed`;
- the token goes in its own **`accessToken` header**; this endpoint does not accept `Authorization: Bearer` — otherwise `code=1105 ... accessToken[REQUIRE]`.

There is **no ownership check**: any model code can be requested from any account, so you do not need to own the appliance whose bundle you want.

### Common responses

| code | meaning |
|---|---|
| `0` + `packageUrl` | bundle available |
| `0`, no `packageUrl` | the claimed version is already current — request `0.0.0` |
| `2200004` | the product exists but has **no plugin registered** for this region/tenant |
| `2200007` | the product does not exist in this region's catalogue |
| `1105` | no `accessToken` header |
| `3301` | wrong signing prefix |
| `14005` | token rejected (see the single-session note below) |
| `9999` | the server refused the request outright — seen when querying the EU host with a US-account token |

### Regions — EU result recorded for the ATW and KJRH models

The EU host still answers `9999` to a **US-account token**, which proves nothing about an EU account
against the EU tenant. However, an EU-account community lookup has now checked the two relevant models:
`171H120F` and `17100003` both returned `2200004`, matching the US lookup. In other words, neither
surveyed tenant has a registered bundle for those models; repeating these two lookups is not useful.

The US tenant does provide a `0xC3` bundle for `17100007`. `171000AU` remains unresolved: the US lookup
returns `2200007`, while an EU-account lookup has not yet been reported. If an EU AQUAPURA owner can run
the following command with an account they are willing to sign out and back into, report **only** the
numeric result on issue #84 — no tokens, serials, URLs, or bundle contents:

```bash
python3 scripts/fetch_plugin.py --model 171000AU --region eu --metadata-only
```

### Credentials, privacy, and the login war

- Credentials are read **only** from `ILETCOMFORT_ACCOUNT` / `ILETCOMFORT_PASSWORD`. There is deliberately no command-line option for them, so they cannot leak through shell history or `ps`.
- Nothing the script prints or writes contains the account, password, access token, account UID, or the presigned download URL — that URL embeds AWS SigV4 credentials and is always shown as `<redacted>`. This matches the PII discipline in `diagnostics.py`.
- The access token is cached (`--token-file`, default `~/.iletcomfort_plugin_token.json`) so repeat runs do not log in again.
- **The cloud allows one active session per account** (`AGENTS.md` §3). Logging in invalidates the session held by the iLetComfort app *and* by a running Home Assistant instance. Prefer a separate account, or expect HA to re-auth.

### Do not commit bundles

Downloads land in `plugin-bundles/`, which is gitignored. Keep it that way: the bundles are the vendor's proprietary app code and contain hardcoded third-party credentials.

## Probing the energy-statistics API (#265)

`scripts/energy_probe.py` checks if the vendor energy-statistics service has history for the heat pumps on your account. The iLetComfort app shows its energy screens from this service. The script sends the same read-only queries as the app. It does not change settings on the heat pump.

This is a **development tool only**. Nothing under `custom_components/` imports it. It does not need Home Assistant.

### Usage

```bash
python3 -m pip install requests cryptography
export ILETCOMFORT_ACCOUNT='you@example.com'
export ILETCOMFORT_PASSWORD='...'
python3 scripts/energy_probe.py
```

The script needs Python 3.11 or later. Find your version with `python3 --version`. The built-in `python3` of macOS is 3.9, which is too old: install a newer Python, for example with Homebrew (`brew install python@3.12`, then use `python3.12` in the commands above), or from <https://www.python.org/downloads/>. On Windows, install Python from python.org or the Microsoft Store. Run the command from the root of a clone of this repository. The default region is `eu`. For a US account, add `--region us`.

The energy host depends on the region of your account:

- `us`: the script asks `us.ibuildinghvac.com`.
- `eu`: the script asks `eu.ibuildinghvac.com` and then `hbtapp-prod.mideaibp.com`. Both hosts have the energy routes, but we do not know which host an EU account must use. The summary has one block for each host, so one run gives the result for the two hosts.

The script signs each request like the app: v1 signing with the app key, and the access token in an `accessToken` header. The request bodies, the signed headers and the hosts come from the integration module `energy_cloud.py` (the signing code is in `cloud.py`), so the script and the integration send the same requests. The script does not use the host fallback of `EnergyCloudClient`: it asks every host of the region. If the service rejects the signature, the summary shows `errorCode=3014`. If the token's region does not match the host, the summary shows `errorCode=3114016`. With the two EU hosts, this code on one host can tell that it is the wrong host.

Options:

- `--day YYYY-MM-DD`: the day for the hourly list. The default is yesterday.
- `--start` / `--end YYYY-MM-DD`: the range for the daily list. The default is the 30 days up to yesterday.
- `--host`: ask only this energy host, not the hosts of the region. It must use `https://`.
- `--save-raw PATH`: also write the full raw responses to `PATH` for your own check.
- `--token-file PATH`: the cache file for the access token. The default is `~/.iletcomfort_energy_token_<region>.json`.
- `--timeout SECONDS`: the timeout for each request. It must be a finite number more than 0. The default is 30.
- `--checks`: also print a `checks:` block for each host and appliance. See "The checks block" below. The default is off. When it is off, the summary does not change.
- `--recheck-minutes N`: use only with `--checks`. N is a whole number from 0 to 30. The default is 0 (no recheck). The script waits N minutes one time, after all the blocks. Then it asks again for the hourly list of the requested day and for the hourly list of today.

The script probes only the appliances on your own account. There is no option for a serial number.

### What it prints

The script prints a summary between the `BEGIN ENERGY PROBE SUMMARY` and `END ENERGY PROBE SUMMARY` lines. Each host starts a block with a `host #N <hostname>` line. For each appliance it shows the `sn8` model code. For each endpoint it shows the HTTP status, `success`, `errorCode`, a short `errorMsg`, and the structure of `data`: keys, list lengths and value types. It does not show the values. Exceptions:

- for `type`, `unit` and `yunit`, it shows short enum strings without digits, for example `"heat"` or `"kWh"`. It shows other values as `<other>`;
- for date keys, it shows only the format, for example `"9999-99-99"`;
- for numbers, it shows if all the numbers at that position are zero or null. This tells "no data" from "data".

The summary does not contain the account, the password, the access token, the request signature, the serial number, the appliance code or the appliance name. The script also removes them when the server sends them in a different case or URL-encoded. In `errorMsg`, the script replaces every number with `<n>`, and it removes e-mail addresses and long letter-digit runs. Thus the summary contains no energy value. The only numbers in the summary are the HTTP status, `errorCode`, list lengths, value counts, the host and appliance numbers, the number of hosts, the `sn8` model code, the length of the serial number and the dates that you asked for. With `--checks`, the summary also contains the numbers in the list below.

### The checks block (`--checks`)

The checks read the values in the responses, but they print only yes/no results and these numbers and labels:

- counts (points, days, types, and how many points pass or fail a check);
- differences in whole hours (from `-48 h` to `48 h`) and whole minutes (from `-1440 min` to `1440 min`). The script rounds each difference down (for example, -30 seconds becomes -1 minute). A larger difference shows as `>48 h`, `<-48 h`, `>1440 min` or `<-1440 min`, because a large difference can tell a date;
- the UTC offset of your computer, for example `+01:00`;
- whole percents, from `-999%` to `+999%`. A larger difference shows as `>999%` or `<-999%`;
- time-of-day labels (`HH:MM:SS`) without the date;
- units from a short list: `°C`, `℃`, `°F`, `℉`, `K`, `kWh`, `Wh`, `kW`, `W`, `%`, `Hz`, `kPa`, `bar`. The script shows other units as `<other>`;
- type names without digits (for example `heat`), and the names of other data keys that contain only letters (maximum 48). The script shows other key names as `<data key>`.

The checks do not print energy values, serial numbers, tokens, account data or dates. If a check cannot read its input, it prints `unknown (<reason>)`, and the run continues. The reason is a fixed text. It is never a value from the response.

`--checks` sends one more `getHourInfoList` query for each host and appliance: the hourly list for today (the local date of your computer). The summary does not show a block for this query.

The checks:

1. `hour labels`: for the `all` electricity series of the hourly list: the number of points, the first and the last time-of-day label, if each label is exactly 1 hour after the label before it, and if all labels are on the requested day.
2. `time zone`: the UTC offset of your computer. For the hourly list of today: the latest label with a value and the latest label with a non-zero value, and the difference in hours from your local time and from UTC to each label. The latest label with a value tells how far the service has filled the list. The latest label with a non-zero value tells when the heat pump last used energy, so it can be earlier. For `getEnergyLatest` `electricityDTO.statisticalTime`: the difference in minutes from your local time and from UTC. The script reads the clock after the query for today. Limit: the labels have no time zone, and the script uses the wall time of your computer. On a day with a daylight-saving change, a difference can be 1 hour wrong.
3. `hourly vs daily`: for each electricity type and each energy type (`allEnergyProduce`) in the hourly list and in the daily list: is the sum of the hourly values equal to the daily value of the requested day? The result is `yes`, `within rounding` or `no, difference X%` (see "Rounding" below). The percent is the difference divided by the daily value. If the daily value is zero, the percent is `unknown`. The COP is not compared (it is a ratio). If the daily range does not include the requested day, the result is `unknown`.
4. `thermal fields`: for each hourly and daily energy point: is `allEnergyProduce` equal to `energyProduce + energyReProduce`? The counts of yes, within rounding, no and not checked, and the count of points where `energyReProduce` is zero.
5. `category sums`: for each hourly and daily label: is the electricity `all` value equal to the sum of the other types, and is the energy `all` value equal to the sum of `heat`, `dhw` and `cool`? If one of these parts is missing, the script adds the parts that are present, and the line shows them. The counts of yes, within rounding, no and not checked. A point without a value (null or `""`) is not checked.
6. `daily range`: the number of days that you asked for, the number of daily points, and if the start date and the end date have a point.
7. `recheck` (only with `--recheck-minutes N`): the script writes a line to stderr (not to the summary), waits N minutes, and then asks again for the hourly list of the requested day and of today. For each list it compares the `all` electricity series of the two replies, label by label, and gives the counts: labels before and now, new values (no value before, a value now), changed values (a different value), and removed values (a value before, no value now). The list of today shows if the service adds the current hours during the day. The list of the requested day shows if the service changes old hours.
8. `other data key`: for each key in the hourly `data` that is not one of the three known lists: the key name (see the rules above), the number of items, the number of points (also in lists one level deeper, for example a list of type groups) and the units.

#### Rounding

The service sends rounded values. The script reads each value exactly, with its decimal places (`"0.30"` has 2 decimal places). Each value can be up to half a unit of its last decimal place from the true value (`"0.30"`: 0.005). A zero counts as exact. For each comparison, the tolerance is the sum of these half units of all the values in the comparison. The result is:

- `yes`: the two sides are exactly equal;
- `within rounding`: the difference is not more than the tolerance;
- `no`: the difference is more than the tolerance.

#### Stop and errors

If you push Ctrl-C, the script stops with exit code 130 and a short message. If an unexpected error occurs, the script stops with exit code 1 and shows only the name of the error class. The script does not show a traceback, because a traceback shows folder paths.

### Credentials, privacy, and the login war

- The script reads the credentials **only** from `ILETCOMFORT_ACCOUNT` / `ILETCOMFORT_PASSWORD`. There is no command-line option for them.
- The script keeps the access token in `--token-file` (default `~/.iletcomfort_energy_token_<region>.json`, mode `0600`). A second run does not log in again. The script uses the cached token first to read the appliance list. If the cloud rejects the token at that step (a vendor error code, or HTTP 401 or 403), and both credentials are set, the script logs in again one time. If a credential is missing, the script stops with exit code 1.
- **The cloud allows one active session for each account** (`AGENTS.md` §3). A login stops the session of the iLetComfort app *and* of a running Home Assistant instance. Use a separate account, or expect Home Assistant to log in again.
- **Paste only the printed summary into the issue.** The lines outside the summary are for you. They show only the file name of the token file and of the `--save-raw` file, not the folder, but they are not necessary in the issue.
- **Never post the `--save-raw` file.** It contains your serial number and your energy values. The file does not contain the request headers. The script removes the access token, the request signature, the account and the password from that file (in any case), also when the server sends them back, but nothing else.

## Extracting a semantic API catalogue

After fetching and unpacking an authorized bundle, use the development-only
`scripts/extract_semantic_api.py` command to replace manual reading of minified
Weex files with a deterministic JSON catalogue:

```bash
python3 scripts/extract_semantic_api.py \
  plugin-bundles/171000AU_0xC3_v2024032801 \
  --model 171000AU \
  --plugin-version 2024032801 \
  --output /tmp/171000AU-semantic-api.json
```

The source may be an unpacked directory or one JavaScript entry file. The
catalogue records literal `luaQuery`/`luaControl` operations, selectors,
parameters, enum domains, numeric constraints, state merges, parser endpoint
configuration, and source module/line provenance. The extractor never executes
the bundle. Expressions it cannot prove statically are listed under
`unresolved`; they must be reviewed, not promoted to schema values by hand.

Review a generated catalogue against the locally authorized bundle before
committing it:

- confirm the `sn8` model code and plugin version came from bundle metadata;
- inspect every unresolved finding and record absence as absence, not as an
  inferred shared `0xC3` behavior;
- distinguish extracted facts from interpretations and hardware validation in
  accompanying documentation;
- regenerate a second time and compare the files byte-for-byte; identical input
  is expected to produce identical output.

Only a small reviewed catalogue or sanitized synthetic fixture belongs in Git.
Never commit the source bundle, account credentials, tokens, a per-device
serial, presigned URLs, or captured appliance state. Catalogue provenance uses
a deterministic 12-character SHA-256 prefix of each source-relative path plus
the source line; this can be matched locally without publishing potentially
sensitive filenames. Source snippets are deliberately omitted.

## Probing the semantic parser

`scripts/probe_semantic_parser.py` is a development-only client for the
model-aware semantic encode/decode endpoints referenced by the Weex plugins.
Those endpoints are undocumented vendor implementation details. A probe sends
the semantic state in your input file to Midea; use only data you are authorized
to disclose and a base URL recovered from your own authorized bundle.

```bash
# Semantic control/query object -> locally validated C3 frame summary
python3 scripts/probe_semantic_parser.py encode-control \
  --sn8 171000AU \
  --base-url https://parser-host.example \
  --encode-path /path/from/catalogue \
  --input /tmp/sanitized-control.json

# Raw C3 response -> redacted semantic shape summary
python3 scripts/probe_semantic_parser.py decode \
  --sn8 171000AU \
  --base-url https://parser-host.example \
  --decode-path /path/from/catalogue \
  --input /tmp/sanitized-frame.json
```

Decode input is `{"commandHex":"..."}`. Encode input is the semantic object
placed under `query` or `control`; the command supplies the surrounding
`deviceinfo` with `modelSN8`, `deviceType`, and `deviceSubType`.

The client bounds timeouts and separates transport, HTTP, vendor-code,
malformed-response, and frame-validation failures. Every raw or generated frame
must have valid hexadecimal syntax, an `0xAA` header, device type `0xC3`, a
matching declared length, a nonempty response body, and a valid two's-complement
checksum. The command prints only structural summaries: it does not print or
save semantic values, frames, endpoint URLs, credentials, or device identifiers.

Most importantly, this script contains no Dollin appliance-control request and
cannot transmit a generated frame to an appliance. It is for offline protocol
research and fixture review. Keep fixture inputs synthetic or minimally
sanitized; never commit tokens, full device serials, signed URLs, or private
telemetry.
