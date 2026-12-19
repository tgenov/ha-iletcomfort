# AGENTS.md — context & hard-won knowledge for ha-iletcomfort

Guidance for AI agents (and humans) working on this repo. Read this **before** triaging issues or
changing the decoder. It records domain knowledge and, crucially, the **wrong turns we've already
made** so they aren't repeated.

---

## Principles: what we publish to the user

The integration does what the iLetComfort app does, for users who build automations and long-term
statistics on its entities. Use these rules when you decide whether to publish a decoded value, how
to name it and where to use it. The detailed rules in §3–§4 apply them.

**P1. An entity makes a claim, and it claims no more than the evidence shows.** Name an entity for
what the evidence supports, not for what the value probably means. If a bit is set at the same time
as power draw, the evidence supports "heating active", not "compressor running". `comp_running` is
`None` on every ATW `0x01` layout for this reason.

**P2. Unknown shows as unknown.** Never publish a default, a placeholder or a guess as a reading.
A telemetry field is `None` until a decoder that carries it sets it. In HA statistics an unknown
energy counter that reads 0 is a meter reset. Template frames are suppressed, not decoded. A dialect
with no mapped fault field reports `error_code = None`, not `0`.

**P3. Do not hide what the evidence supports.** If a value has good evidence, publish it; at a
minimum, publish it as a diagnostic entity. If HA hides a value that the vendor layout names and
hardware confirms, the user knows less than the app shows them.

**P4. The evidence bar: a candidate meaning plus a Dollin hardware observation.** A candidate
comes from `midea-local`, the vendor bundle or an app capture. The observation is a paired capture or
log that matches the app, the controller, or an independent meter (for example a power meter).
A candidate alone is not enough, and a correlation in one log with no candidate meaning is not enough.
Record the limit of the evidence (units, cycles, conditions) next to the decode. A model with no
evidence keeps the default behaviour; it is never given a guessed decode.

**P5. Names and unique IDs are permanent.** A unique ID cannot change without breaking user
automations and history (`tests/test_hardware_corpus.py`). When the meaning is still uncertain,
choose the name that stays true if a stronger meaning is confirmed later. "Heating active" stays
true if the bit turns out to be the compressor, because the compressor runs during heating.
"Compressor running" would be false if the bit turns out to be the heating mode.

**P6. A weak signal stays out of primary state.** A value that rests on one unit or on an
inference is published as its own diagnostic entity. It does not feed derived or primary state:
`comp_running`, the climate `hvac_action` or mode, availability, or another entity's value. It
goes there only after it is confirmed on more than one unit or by a direct signal. In the same way,
a push-only value does not make a polled entity depend on MQTT health.

**Example (#129, `0x04` `body[1] & 0x01`):** `midea-local` names the bit "heating" (P4 candidate).
On one Hyundai HPSI-Split, over four cycles on 2026-12-01, the bit came on 2.7–5.3 min after Zone-1
power, at the same time as the power meter rise. It went off together with Zone-1 power (P4
observation). This shows that the bit is not Zone-1 power and not the thermostat demand. It does not
separate compressor operation from the heating mode. The result (2026-12-01): a diagnostic "Heating Active"
binary sensor (P1, P3, P5). It is push-only and gated like "DHW Active". It is unknown until a `0x04`
frame arrives (P2). It never sets `comp_running` or `hvac_action` (P6).

---

## 1. What this integration is (scope)

A Home Assistant integration for **iLetComfort (ITS / BTRI) heat pumps** via the **Midea Dollin cloud**.

**It emulates the iLetComfort app** — it speaks the iLetComfort/Dollin **cloud protocol**, doing what
the app does. The protocol was originally reverse-engineered from the **iLetComfort iOS app** (see
[`tgenov/iletcomfort-cli`](https://github.com/tgenov/iletcomfort-cli)).

**Scope boundary is the cloud/app protocol layer, not the device.** A heat pump may be reachable by
several vendor apps (iLetComfort, SMARTHOME, …); each app uses its **own cloud protocol** even when the
heat pump shares the same underlying device protocol (Midea `0xC3`).

- **In-scope test:** does the device work in the **iLetComfort app**? If yes → in scope.
- **Do NOT add a second cloud/protocol.** We will not implement Midea **MSmartHome** (`*.appsmb.com`)
  support. A device that works *only* via a Midea/MSmartHome app (and not iLetComfort) → out of scope;
  point the user to a Midea integration (`midea_ac_lan`, `midea-local`).

---

## 2. Wrong turns we made — DO NOT REPEAT

These are real mistakes from the project history. Each cost a public retraction.

### 2a. "It's a Midea device, therefore out of scope" — WRONG
A reporter (KJRH-120L, #21/#5) shared a capture from the **SMARTHOME** app hitting `appsmb.com`. It was
concluded the device was "Midea-only / out of scope" and the issues were closed.
**That was false** — the reporter's **screenshots showed the unit working in the iLetComfort app too.**
- **Lesson:** A SMARTHOME / `appsmb.com` capture, or the device also working on Midea, does **not**
  prove out-of-scope. **Verify whether it works in the iLetComfort app first** (re-read the thread /
  screenshots). Only out of scope if it does **not** work via iLetComfort at all.

### 2b. "The app uses certificate pinning, so you need a rooted device" — WRONG
A reporter's Android proxy attempt showed an error and a `14005` response; it was concluded the app pins
its TLS cert and a rooted-Android + Frida bypass was needed.
**That was false:**
- The original protocol RE was done on **iPhone + mitmproxy with NO pinning** in the way.
- The reporter had **actually decrypted traffic** (a `bizGroup:msmart,datakey` request + JSON response
  came through the proxy in the clear). **True pinning shows only TLS handshake failures, never a
  decrypted request/response.**
- The real blocker was the **`14005` single-active-session** response (auth), not pinning.
- **Lesson:** Don't claim pinning unless you see handshake failures with **no** decrypted bodies. If a
  request/response decrypts, the proxy works. The known-good capture setup is **iPhone + mitmproxy**.

### 2c. Don't gate model decoding on a full/per-device serial
The original instinct to gate on the device serial was correctly rejected (targets one device). See §4.
**Lesson:** gate on the `sn8` **model code** (shared by all units of a model), default unknown → STANDARD.

### Meta-lesson
Both 2a and 2b came from **over-reading one new signal instead of reconciling it with facts already in
the thread.** Before asserting a root cause as settled — especially when closing an issue or telling a
user to do hard work — re-read the whole thread and check the new signal against what's already known.

---

## 3. Cloud protocol & error codes

- **Auth & framing:** login + `list_appliances` first, then C3 status/sensor queries.
- **`code=1214` ("System error") / truncated C3 frame:** the Dollin cloud rejected or stubbed our standard query for that model (not auth, not offline, not out-of-scope). Capture what the iLetComfort app sends to fix.
- **Stale keep-alive retry (#306):** reads retry once on `requests.ConnectionError` (`cloud.call_with_stale_retry`), never on timeout; SETs are never retried and always preceded by a fresh read (or warm-up status read for static plans).
- **`code=9999`:** transient single-poll `ApiError` — falls back to cached status, no retry/re-auth.
- **`code=14005` / `12001` (single active session):** Dollin allows one active login per account. HA auto-re-auths via `DollinSessionManager` (single-flight lock). Workarounds: separate shared account, or read-only **phone app coexistence** mode (session-independent X.509 MQTT cert, no periodic account polling/writes).
- **MQTT push & combined mode (#312–#317, #334, #368, #385):** see [`docs/COMBINED_MODE.md`](docs/COMBINED_MODE.md) and [`docs/PROTOCOL_NOTES.md`](docs/PROTOCOL_NOTES.md) for `0x04` push-energy flags, retained-replay counter guard, 3-poll contradiction guard, and per-dialect `periodic_status_push` heartbeat gating.
- **Energy-statistics service & sync (#275–#281):** separate vendor host (`us.ibuildinghvac.com` / `eu.ibuildinghvac.com` / `hbtapp-prod.mideaibp.com`), Dollin v1 app-key signing + `accessToken` header; fixed UTC+1 (`Etc/GMT-1`) label rule; minimum HA **2025.11.0** (`hacs.json`). See [`docs/ENERGY_HISTORY_DESIGN.md`](docs/ENERGY_HISTORY_DESIGN.md) and [`docs/PROTOCOL_NOTES.md`](docs/PROTOCOL_NOTES.md).

---

## 4. Decoding, model variants & `sn8` profiles

Model decoding is gated on the `sn8` model code (shared by all units of a model; unknown `sn8` defaults to `STANDARD`). Never gate on a per-device serial, and never branch on `ModelProfile` outside `protocols/` (enforced by `tests/test_architecture.py`).

- **Adding or modifying a dialect:** implement a `ProtocolAdapter` under `custom_components/iletcomfort/protocols/`, register its `sn8` in `protocols/profile.py` and `protocols/__init__.py`, and pin real captured frames in `tests/corpus/`.
- **Detailed byte-level decode history, hardware-validation evidence, entity routing, vendor plugin schema, and Android MQTT notes:** moved verbatim to [`docs/PROTOCOL_NOTES.md`](docs/PROTOCOL_NOTES.md) so this file stays within agent rule-context budgets.
- **Quick references:** [`docs/MODELS.md`](docs/MODELS.md) (supported models), [`docs/C3_PROTOCOL_MATRIX.md`](docs/C3_PROTOCOL_MATRIX.md) (Dollin vs. `midea-local` matrix), [`docs/COMBINED_MODE.md`](docs/COMBINED_MODE.md) (HA-primary + MQTT push), [`docs/ENERGY_HISTORY_DESIGN.md`](docs/ENERGY_HISTORY_DESIGN.md).

---

## 5. Code map

| File | Responsibility |
|------|----------------|
| `dollin_protocol.py` / `cloud.py` / `api.py` | Pure sans-I/O Dollin v1/v2 request/response core; sync/async `DollinCloudClient` (`call_with_stale_retry`); pure-transport `ILetComfortClient` (re-exporting ITS models/codecs for tests & scripts). |
| `protocols/` | Pure sans-I/O C3 wire codecs (`codecs.py`), ITS models/decoders (`its.py`), dialect adapters (`standard`, `aquapura`, `atw/`, `kjrh120l/`, `kjr86t3`, `kjrh120l2`), `HeatPumpState`, `DialectStateView` & `ProtocolAdapter` (`base.py`), `EntityCapabilities`/`ClimateView` (`views.py`), `ReadPlan`/`WritePlan`, `OptionalProbe`, `PushEnergyRules`/`EnergyLedger`, `build_snapshot`/`flatten_status` (`__init__.py`), serial redaction (`redact.py`). |
| `coordinator.py` | `ILetComfortCoordinator` (`DataUpdateCoordinator[HeatPumpState | None]`): polling, re-auth, cache fallback, offline Repair, write lock, `PushSupervisorHost`. |
| `energy_latest.py` | `EnergyLatestPoller`: optional cloud `getEnergyLatest` live electrical/thermal kW poller, session-disable latching, and allowlisted DEBUG logging. |
| `health.py` / `telemetry_merge.py` | Pure acquisition & link-health state machine (poll streaks, offline Repair, push freshness) and pure combined-mode telemetry merger (poll/push merge, `EnergyLedger`, contradiction guard, `Undecided`/`Latched` counter-source policy). |
| `session.py` / `probe_runner.py` / `push_supervisor.py` | Single-flight auth/re-auth session manager; dialect optional subtype probe runner; MQTT push lifecycle, retry, Repair, outage grace, and link token. |
| `mqtt.py` / `mqtt_credentials.py` | AWS IoT mutual-TLS MQTT client (TLS 1.2 max pin) and X.509 cert rotation/rollback. |
| `energy_cloud.py` / `energy_history.py` / `energy_statistics.py` / `energy_sync.py` | HA-free signed energy client; pure hourly/daily parser; pure recorder statistics planner; backfill/lookback sync orchestration and HA recorder adapter. |
| `probe_capture.py` / `diagnostics.py` | Remote HA-native read-only diagnostic probes (`iletcomfort.capture_probe`) and redacted diagnostics export. |
| `entity.py` + platform files | `CapabilityGatedEntity`, `async_add_supported`/`async_remove_unsupported`, and thin entity platforms (`climate`, `sensor`, `binary_sensor`, `switch`, `select`, `number`, `water_heater`) reading `HeatPumpState` and dialect projections only. |
| `config_flow.py` / `const.py` / `error_codes.py` / `strings.json` | Config/options flow, constants, C3 fault-code table, and translations (edit `strings.json` and copy to `translations/en.json`; enforced by `tests/test_translations.py`). |
| `scripts/` | Dev tools (not shipped): `fetch_plugin.py`, `c3_probe.py`, `energy_probe.py`, `capture_mqtt.py`, `extract_semantic_api.py`, `probe_semantic_parser.py`. |
| `tests/` | pytest suite, architectural fitness tests (`tests/test_architecture.py`), and pinned hardware corpus (`tests/corpus/`, `tests/test_hardware_corpus.py`). |

---

## 6. Diagnosing a "wrong/empty sensor" report (playbook)

1. Ask for a **diagnostics file** (Settings → Devices & Services → iLetComfort → ⋮ → Download
   diagnostics) **and** the **real value from the iLetComfort/BTRI app** at the same moment.
2. From diagnostics, read the `appliance` block (`sn8`!) and `sensors_temperature_scan`.
3. For an unfamiliar `sn8` (or unmapped query/control/fault behavior), fetch the official Weex bundle
   with no credentials via `python3 scripts/fetch_plugin.py --source ibuilding --region eu --model <sn8> --unpack`
   (or `--list-models` to check whether `sn8` aliases an existing bundle) to inspect its `query_type`/
   `control_type` schema, gating flags, and fault tables — still verify raw C3 byte offsets against
   live hardware captures (P4).
4. Cross-reference the app's real value against the scan / raw bytes to find the correct byte.
5. If it's model-specific, add/extend an `sn8` dialect under `protocols/` (default-safe), TDD against
   the real frames, keep STANDARD unchanged.
6. If setup fails before diagnostics exist (`1214` / truncated): get **debug logs**; the fix needs the
   command the **iLetComfort app** sends (mitmproxy capture — see §2b, no rooting assumptions).

---

## 7. Dev & release workflow

- **`main` is protected:** required status checks `pytest` (which runs `ruff`, `mypy`, and `pytest`
  in one runner via `tests.yml`) + `Validate Conventional Commits title`, and `enforce_admins=true`.
  **No direct pushes** — they're rejected. Land changes via a PR (CI auto-runs, ~30s) and merge.
- **release-please** drives versioning from Conventional Commits on `main` (`feat:` → minor, `fix:`/
  `docs:` → patch/none). It uses the `RELEASE_PLEASE_TOKEN` repo secret so release PRs trigger CI
  and enable `--auto --squash` merge automatically (repo auto-merge is enabled). If
  `RELEASE_PLEASE_TOKEN` expires, workflow runs fail with 401 until rotated or removed; if unset,
  it falls back to `GITHUB_TOKEN`, where bot-authored release PRs do not trigger CI → close+reopen
  the release PR as a real user to trigger checks, then merge.
- **Release gate:** normal pushes to `main` run `release-please` immediately to open/update the
  release PR (PR checks already passed). Release commits (`chore(main): release ...`) run
  `validate.yml` (`hassfest` + `HACS`, `workflow_call`, read-only token) through `release-please.yml`
  first; release-please creates the release only after they pass and only if that commit is still the
  head of `main` (a newer push hands release-please to the newer run). So a release is created after a
  successful HACS + hassfest run on its commit (the HACS default submission asks for this). On `main`
  those checks show as `validate / HACS` and `validate / hassfest` under the release-please workflow.
  `hacs-zip.yml` then uploads `iletcomfort.zip`; run it by hand with a tag if that job fails.
- **Conventional Commits** required (PR title is checked). Squash-merge keeps the conventional message on
  `main`.
- **TDD & local quality gates**: write failing tests first; run `pytest`, `ruff check .`, and
  `mypy custom_components/iletcomfort/` locally before pushing. Never break the STANDARD-decode
  regression tests or the entity-stability contract in `tests/test_hardware_corpus.py`.
- **Mandatory clean-context self-review before PR**: before opening any PR, run an independent
  code review of the full `git diff main...HEAD` in a **new subagent / clear context** to catch
  edge cases, push/poll parity gaps, redaction leaks, and test gaps before they burn a human
  review cycle.
- Tooling preference: `rg` / `fd` / `bat` over `grep` / `find` / `cat`.
- Distributed via **HACS**.

---

## 8. References

- Protocol RE / CLI: <https://github.com/tgenov/iletcomfort-cli> (captured via iLetComfort **iOS app** +
  mitmproxy).
- Out-of-scope (Midea MSmartHome) devices: <https://github.com/georgezhao2010/midea_ac_lan>,
  <https://github.com/midea-lan/midea-local>.
- `docs/COMBINED_MODE.md` (HA-primary mode with MQTT push: merge rules, counter source, availability, push health).
- `docs/C3_PROTOCOL_MATRIX.md` (Hardware-Verified Dollin vs. `midea-local` candidate matrix across `0x01`/`0x02`/`0x05`/`0x0A`/`0x10` and write dialects).
- `README.md` (scope, install, login-war note) and `docs/TROUBLESHOOTING.md`, `CONTRIBUTING.md`.
