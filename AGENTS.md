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

- Auth/login + `list_appliances` happen first; the C3 status/sensor queries follow.
- **`code=1214` ("System error")**: the Dollin cloud **rejects our C3 hex command** for a device
  (raised in `ILetComfortClient.send_hex_command`). It is **not** auth, not offline, not a parsing bug,
  and **not proof of out-of-scope**. It means the command we send isn't what the cloud accepts for that
  model — the app sends something different. Fixing it requires capturing what the iLetComfort app sends.
- **Truncated C3 frame** (e.g. `aa,0b,c3,…,01,2e`): the cloud relays the command but the device returns
  a near-empty stub instead of a full status frame. Same family of "this model doesn't answer our
  standard query" as `1214` (see #5 vs #21).
- **Stale keep-alive connection (#306):** the cloud closes an idle keep-alive connection after about
  60 s, and the HA-primary poll interval is also about 60 s. The first query of a cycle then sometimes
  goes out on a closed socket and fails with `RemoteDisconnected` / `ConnectionResetError`
  (`requests.ConnectionError`). In the #129 log this was 13 of 40 status polls; #12 and #41 show the
  same line. Reads therefore go through `DollinCloudClient.query_hex_command` /
  `cloud.call_with_stale_retry`, which repeat the query **once** on `requests.ConnectionError`:
  status, sensors, the extended subtypes and `list_appliances`. A DNS failure is also a
  `ConnectionError`, so it is repeated once too (harmless for a read). A timeout
  (`requests.Timeout`, also `ConnectTimeout`) is not repeated. A SET (`send_hex_command`) is
  **never** repeated. Writes get a fresh connection from a read first, in
  `coordinator.async_execute_plan`: a read-modify-write plan sends its fresh read through the
  retrying `read` of `run_write_plan`, and a static plan (e.g. the KJRH-120L short writes) first
  sends one warm-up status read (the dialect's `plan_status_read().commands[0]`, reply ignored).
  When that read still fails, the write fails with "Heat pump command failed" and no SET is sent.
  The re-auth INFO line includes the vendor code (`AuthError.code`), e.g.
  `Auth error during poll (code=14005), re-authenticating`.
  Result on #129 (v0.43.0, 2026-12-01): 448 of 449 polls got a fresh status (before: about 76 %),
  with 113 retries. The retry line logs only `ConnectionError`, not the inner `RemoteDisconnected`.
- **`code=9999` ("System error") on a status query:** seen once on #129 (2026-12-01) between good
  polls. `send_hex_command` raises a plain `ApiError` (not repeated, no re-auth). The poll uses
  the cached status, logged at DEBUG, and the next poll works. It counts toward the offline Repair
  only like any other failed query. No handling is needed for a single event.
- **`code=14005`**: token rejected / **single active session**. The cloud allows **one active login per
  account** — logging in from the app invalidates HA's token and vice versa (the "login war"). The
  integration auto-re-auths on `14005`/`12001`. Workaround for users: give HA its own account and share
  the device to it, or select the read-only **phone app coexistence** operation mode. That mode performs
  one account login during setup/restart to mint a session-independent MQTT certificate, then disables
  account polling and writes. Long-running processes rotate before the X.509 expiry (up to seven days
  early), retain
  the old connection and retry hourly after a mint failure, and re-authenticate only after the current
  token is actually rejected. An MQTT outage marks entities unavailable instead of starting polling.
  C3 has no dedicated `hbt` topic, but valid `dev` status frames have been observed from an idle/off
  AQUAPURA roughly every 15 minutes. The integration treats those frames as an end-to-end device-status
  heartbeat and allows up to 45 minutes for missed cycles before marking push stale; MQTT PINGREQ/PINGRESP
  remains transport-level liveness. **That cadence is not universal:** a `171H120F` Hyundai HPSI-Split
  (#129) sent no `0x01` pushes at all and only sporadic `0x04` (`C3EnergyBody`) change notifications,
  so the 45-minute watchdog expired on a healthy link in every test. The heartbeat is therefore gated
  per dialect (`ProtocolAdapter.periodic_status_push`, `False` for ATW). ATW availability follows MQTT
  connect/disconnect only. Unknown `sn8` → STANDARD keeps the heartbeat.
  After an MQTT outage longer than `PUSH_OUTAGE_GRACE_SECONDS` (60 s, `const.py`), the `0x04`
  flags (IBH Running, DHW Active, Heating Active, TBH) read unknown until the next **live** `0x04`
  frame, in phone app mode too (#368; combined mode since #315). The outage is measured from the
  first disconnect in `health.on_push_connected`; a shorter outage republishes the cached snapshot.
  On ATW units, phone-app mode only sees the optional subtypes from the setup poll; pushes carry 0x01
  and/or 0x04 only, if anything (#225). Cumulative counters (0x10 energy, 0x0A run hours) are kept on
  push, but live 0x10 telemetry (compressor frequency/running, pressures, EXV, temperatures, flow,
  voltages, DC current, capacity, fan speed) is only available from the setup poll and goes unknown
  after the first `0x01` or `0x04` push (#372; fresh `0x04` `t4` still applies). ECO state reflects
  the setup poll until restart,
  because no push frame carries it (0x01 `body[3]` does not change with ECO, #139). Silent on/off
  follows the pushed 0x01 bit; the level comes from the setup 0x05 only while both agree.
  The ATW `0x04` push `body[1]` is the midea-local `C3EnergyBody` status byte: `0x01` heating,
  `0x02` cooling, `0x04` DHW, `0x08` TBH, `0x10` IBH. A #129 debug log (Hyundai HPSI-Split,
  29–30 Nov 2026, 55 frames) has `0x00`, `0x01`, `0x11` (at −6 to −15 °C outdoor, with 3 kW steps
  on the reporter's power meter), `0x04` and `0x14` (in the DHW disinfection window). A frame
  arrives when this byte changes, and also without a change: in a 7 h 51 min #129 log
  (2026-12-01, combined mode, 16 frames, all `retain=False`) five frames had the same `body[1]`
  as the frame before. All five arrived between xx:00 and xx:02, but not every hour (no frame at
  09:00, 12:00 or 15:00). A counter increase or a t4 change did not cause a frame. The longest gap
  between frames was 62.5 min. Two frames 3 s apart (14:01:05 and 14:01:08) had the same counters,
  t4 and flags, but are not duplicates: they differ at `body[156]`. `T_0000_C3_171H120F_2023062601.lua`
  (L4363) confirms `body[156]` is `voltage0` (232–240 V mains voltage on #129), decoded onto
  `sensors.odu_voltage` (skipping `0`/`0xFF` sentinels and keeping live `0x10` voltage when fresher).
  `0x04` change notifications are **best-effort**: in a 5.5 h #129 log (2026-12-02, v0.46.0, zero
  MQTT disconnects or errors), the unit/cloud dropped both `0x11 → 0x01` (IBH off) and `0x01 → 0x00`
  (heating off) for 55 min (15m 22s after polled Zone-1 power went off and house power fell to
  267 W) until the periodic `12:00:25` push resynced flags to `0x00`; a second recurrence on
  2026-12-05 (v0.51.0) lasted 19m 49s (`17:40:14` POLL OFF to `18:00:03` periodic `0x04` `0x00`,
  house power 306 W). Physical observations on #129 (2026-12-03..05, Hyundai HPSI All-in-One 16 kW)
  confirmed that Heating Active (`0x04` `body[1] & 0x01`) switches OFF with the compressor before
  the circulation pump overrun ends, and arrived before polled `zone1_power=False` on 9 of 9 normal
  shutdowns; internal compressor pauses (12–16 min) legitimately have `zone1_power=True` with
  `heating_active=False`, and healthy overnight steady heating can go ~3 hours between `0x04`
  frames. In combined mode, `health.py` therefore applies a **sustained contradiction guard (#385)**:
  after `ENERGY_FLAG_CONTRADICTION_THRESHOLD` (3) consecutive fresh polls whose `0x01` status
  contradicts the cached `0x04` flags (`AtwPushEnergy.flags_contradict_status`: all heating zones
  OFF while `heating_active` is ON), `energy_flags_stale` is set so `0x04` operating flags read
  unknown until the next live `0x04` frame while counters/t4/voltage stay intact. Never cross-check
  heating demand ON vs `heating_active=False` (internal pauses/startup) or `dhw_power=False` vs
  `dhw_active`/`ibh_running` (scheduled DHW disinfection). Physically observed defrost cycles on
  2026-12-03 and 2026-12-04 (and the 2026-12-02 6-minute power dip) left `Heating Active` ON, IBH
  OFF, and emitted no new `0x04` push while the outdoor fan stopped and the compressor kept running,
  confirming neither `0x01` nor `0x04` carries a defrost flag on `171H120F`.
  `body[11..14]` copy the status setpoints (Zone-1, Zone-2, DHW, room ×2).
  `apply_atw_energy_notify` sets `ibh_running` from `0x10` and
  `ITSStatus.atw.{operation_flags,dhw_active,tbh_running}`. TBH is decoded for diagnostics only
  (never seen set). `0x01` is published as the diagnostic "Heating Active" binary sensor
  (`HeatPumpState.heating_active`, `atw.atw_heating_active`, from `operation_flags`, so it is
  unknown until a `0x04` frame and after stale flags); `0x02` is not decoded. Evidence for `0x01` (#129,
  one unit, four cycles on 2026-12-01): at each heating start the bit came on 2.7–5.3 min after
  the polled Zone-1 power bit (`0x01` status `body[1] & 0x01`), at the same time as the rise on the
  reporter's power meter; at each stop both went off within one poll. So it is neither Zone-1
  power nor thermostat demand, but nothing separates compressor operation from the heating mode.
  Never map it to `comp_running` or the climate `hvac_action` (see "Principles", P1 and P6). On ATW,
  `ibh_running` is `None` until a `0x04` frame arrives (only the push carries it), so it stays
  unknown in HA primary mode without push. "DHW Active", "Heating Active" and "Last Energy Update" exist only where
  `0x04` can arrive: the ATW `push_operation` capability, gated on `ViewContext.receives_push`
  (phone app mode, or HA-primary mode with "Also receive MQTT push"; see the next bullet).
  In the same log the only two `0x01` pushes in about 30 hours were the fault set (`body[23]=0x45`,
  69 = E8) and the fault clear 5 minutes later. That suggests the unit pushes `0x01` on a fault
  change; one event only, and the app was also opened near that time.
  The acquisition state machine stamps every snapshot with the receive times of the last `0x01`
  (`status_received_at`, `status_source` `poll`/`push`; a poll with a cache fallback keeps the old
  time) and the last accepted `0x04` (`energy_received_at`). The "Last Status Update" (all models)
  and "Last Energy Update" diagnostic sensors and the diagnostics `coordinator` block show them.
  **Retained `0x04` counter guard (#334):** on #129 both counters went back from 14154 / 32267 to
  14151 / 32260 kWh. A **retained** `0x04` frame (MQTT `retain=True`, a broker replay) whose
  `total_kwh` or `total_thermal_kwh` is lower than the counter in use keeps the counter in use,
  each counter on its own (`atw.guard_retained_energy_counters`, through `atw.AtwPushEnergy` and
  `push_energy.EnergyLedger.record`, from `health.on_push_energy(retained=True)`). Its flags and t4 still apply, and a retained higher value
  applies. The guarded counter is written as the invalid sentinel into the merged `0x04` state, so
  `merge_atw_energy_notify` keeps the previous value and no later poll or push rebuild brings the
  lower value back. This covers phone app mode and HA-primary mode with the latched `push` source.
  The counter in use is the higher of the published counter and the merged `0x04` counter (#344):
  before the source latches the `0x04` counters are not published, but a replay must not lower the
  latest live value that the latch then publishes.
  A **live** frame is never guarded, so a real meter reset (a replaced or reset controller) still
  shows on its first live frame. Edge case: if an MQTT reconnect after a real reset replays the
  retained (lower, post-reset) frame before any live frame, the sensor keeps the old higher value
  until the next live `0x04` frame, which then applies. On the latched `poll` source the `0x04`
  counters never apply, so the guard and its log are skipped there. The ignored values are logged at
  DEBUG with `retain=True` as the cause evidence, and diagnostics show the last guard
  (`coordinator.energy_counter_guarded`: field names and time). `atw_energy_notify_merged` can then
  hold `ffffffff` for a guarded counter that had no earlier merged value. Do **not** extend this to a general monotonic
  guard: one source per unit and session (#314) already removes the `0x10`/`0x04` alternation, and a
  general guard would freeze a sensor after a real reset and hide the evidence. A live late duplicate
  from the cloud is not confirmed and is not covered; add a rule only after a log shows it.
  This is documented in `README.md` / `docs/TROUBLESHOOTING.md`. `14xxx` codes are the auth range.
- **HA-primary mode with MQTT push ("combined mode", epic #312, #313–#317, #334):** the
  options-flow toggle `CONF_HA_PRIMARY_PUSH` ("Also receive MQTT push") runs the MQTT push
  client next to polling, only on a dialect with `ProtocolAdapter.supports_primary_push` (ATW).
  Polling continues. The health machine merges poll and push data: a pushed `0x01` that arrives
  after the poll start wins over the poll's status, and one energy counter source (`poll` = `0x10`,
  `push` = `0x04`) is latched per unit and session and kept across restarts
  (`entry.data[CONF_COUNTER_SOURCE]`). Only a latched source reaches the overlay (#344). The
  gate, the merge rules, the counter-source table, the persisted source and the reused frames
  are in [`docs/COMBINED_MODE.md`](docs/COMBINED_MODE.md). Read it before you change
  `health.py`, `counter_source.py`, `push_supervisor.py`, `probe_runner.py` or
  `protocols/push_energy.py`.
- **Energy-statistics service (#275, #277):** the app reads its energy history from a separate
  vendor service, `POST /api/apps-oem/...` on `https://us.ibuildinghvac.com` (`us`) or
  `https://eu.ibuildinghvac.com`, then `https://hbtapp-prod.mideaibp.com` (`eu`). It uses the Dollin
  v1 header set signed with the **app** key (not the iot key), plus the account token in an
  `accessToken` header. A good response has `success: true` and `errorCode: 200`; `data: null` means
  "no statistics" and is not an error. Codes: `3014` signature rejected, `3010` no token, `3114016`
  token from another region (try the next host), `500` for a bogus token. A token that another login replaced gives
  `14005` (seen in #265, when Home Assistant logged in with the same account during a probe run), so
  `14005`/`12001` start a re-auth (`EnergyAuthError`). Do not start a login on `500` (login war).
  `energy_cloud.py` implements this; the details are in #275.
- **Energy-history sync (#278, `energy_sync.py`):** the sync never logs in on its own. The energy
  client reads `coordinator.client.access_token` for each request and has its own `requests`
  session. In HA primary mode each request goes through `coordinator.session.async_run_authenticated`,
  so `14005`/`12001` use the coordinator's single-flight re-auth (one login, also when a poll fails at
  the same time) and a `500` never logs in. In phone app mode the sync runs **one time, after the
  setup login**, with direct client calls: no timer, no service, and a later `14005` stops the run
  without a login. A pass allows **one** re-auth; a second rejected token ends the pass, and the
  next hourly run or the poll goes on. `3014` and `3114016` on all hosts stop the sync until a
  restart or a reload of the entry and create a Repair issue. One request is retried two times
  (5 s, 15 s) only after an energy-client transport error, an HTTP 5xx or `errorCode 500`; a raw
  `requests` error from the re-auth login is never retried, and a failed re-auth attempt also uses
  the one re-auth of the pass. An energy-service error ends the day: the lookback pass still runs,
  and a day that fails in 3 runs one after the other is skipped (`energy_backfill_skipped`). A
  recorder error or a `ValueError` ends the whole pass with no day count, no progress and no lookback.
  **Vendor label time zone (#281 / #265):** `energy_sync.LABEL_TIME_RULE` is set to
  `CANDIDATE_RULE_FIXED_UTC1` (`Etc/GMT-1`, fixed UTC+1 start-of-hour, no DST), confirmed by the
  winter active-hour check, 24-hour `2026-10-25` day, and 7-day summer outdoor-temp profile
  (`2026-09-15..21`, Poland). `tests/test_energy_sync.py::test_the_time_rule_is_fixed_utc1` pins
  the rule behavior.
  Release steps: `docs/ENERGY_HISTORY_DESIGN.md` "Release checklist (#280)". The minimum Home
  Assistant version is **2025.11.0** (`hacs.json`; first release with `StatisticMetaData.mean_type`
  + `unit_class` and `SynchronizeTask.future`, #278). State it as the release, not as a recorder
  schema number.

---

## 4. Decoding, model variants & `sn8` profiles

Heat-pump models pack the status frame (C3 subtype `0x01`) at **different byte offsets**. The cloud
appliance metadata has **NO device-class field**: both an ATW and an ATA unit report
`applianceType="0xC3"` and `modelNumber="0"`. The **only** differentiator is **`sn8`** — the 8-char
model-code serial prefix (e.g. `171H120F` vs `171000AU`). However, #11 and #12 both report
`sn8=171000AU` with different frame semantics, so `sn8` is not proven to uniquely identify a layout.
The full per-device serial `sn` is **redacted** and never stored.
The serial has the Midea layout `<4 manufacturer code><2 device type>…`, and `sn[9:17]` is the `sn8`
(the same rule as `midea-local`; the serial inside a captured `171H120F` `0x10` frame from #118
agrees). When the cloud `sn8` field is empty, `protocols.appliance_sn8` derives the code from the
serial, but only when the serial starts with upper-case `<4 chars>C3` and the code is 8 upper-case
alphanumeric characters. The format of the Dollin `sn` field is not confirmed (other Midea clouds
send it encrypted as lower-case hex, which the guard rejects). A derived code keeps the metadata
lookup running on each poll, so a cloud value that arrives later still wins. Diagnostics show
`protocol.resolved_sn8` and `protocol.sn8_source`. The coordinator logs the `sn8`, its source
(`cloud`/`serial`) and the selected dialect at INFO when they change, and once per coordinator (so
again at each setup retry) (#260). A report then shows the model code even when setup fails and no
diagnostics file exists. Never log the serial itself.

**Model-specific behaviour is gated on an `sn8 → profile` table** (`protocols/profile.py`) and selected
**once** as a per-dialect `ProtocolAdapter` (`protocols.get_adapter(sn8)`, registry in
`protocols/__init__.py`):
- `resolve_profile(sn8)` → `ModelProfile.{STANDARD,ATW,AQUAPURA,KJRH120L}`. **Unknown/missing sn8 → STANDARD
  (unchanged today's behavior).** So a new model can never be *corrupted* — worst case it doesn't get a
  profile yet. Caveat: `sn8` is assumed model-level (shared across units of a model); only ever confirmed
  on one unit per model so far. Do not select or extend a profile from `sn8` alone without corroborating
  frame evidence.
- `17100007` (`KJRH-120L2`) selects the KJRH-120L2 **page** dialect (#272; see the
  "KJRH-120L2 page dialect" section below). It answers no C3 subtype query; Zone 1 power (`0x0000`)
  and Zone 1 target temperature (`0x0004`) writes on page `0x2010` are validated on hardware (#378),
  while run-mode switching and all other fields remain refused.
- **Callers never branch on `ModelProfile` (#110).** Outside `protocols/`, code asks the adapter: reads
  (`decode_status`/`decode_sensors`, `build_snapshot` → `apply_overlays`), writes (`plan_write`),
  entity projections (`entity_capabilities`, `climate_view`), which optional subtypes to query
  (`optional_probes` → `OptionalProbe` specs that name their client `fetcher`, their
  `capability` (the key of the session `ProbeState` in `DeviceCapabilities`, a map filled from
  `protocols.all_probe_specs()`, #360) and their `diagnostics_key` (the key in the diagnostics
  `probes` block, a contract: every dialect shows the same keys); `probe_catalogue` lists every
  probe for the probe outcomes;
  `reusable_subtypes` names what a poll may reuse; `OptionalProbeRunner` keeps `ProbeState`,
  session-disable and transient fallback, #348), the push energy frame (`push_energy` rules, None
  on a dialect that does not overlay a push energy frame; #358 removed the separate
  `accepts_energy_notify` flag; `mqtt.py` routes a frame with `protocols.is_push_energy_frame`,
  which asks the rules of every dialect: the union, because the push client has no `sn8`; the
  health machine applies a frame only when its subtype is the selected dialect's
  `rules.subtype`, else it only counts as push activity, #360), and capability flags (`offers_c3_basic_control`,
  `latches_zone1_capability` + `observed_zone1`, `periodic_status_push`, `accepts_status_push`,
  `polls_extended_telemetry`, `sensors_placeholder`).
  Only `diagnostics.py` and `protocols.dialect_label` (for the INFO model log) read `adapter.profile.value`, as an output label. Need a new model-specific
  decision? Add an adapter method or flag (named for the behaviour, not the model) to
  `ProtocolAdapter` (`protocols/base.py`) and implement it in every dialect.
- **Adding a dialect:** create `protocols/<dialect>.py` with an adapter class implementing every
  `ProtocolAdapter` member, add a `ModelProfile` member and its sn8 code to `protocols/profile.py`,
  register the adapter in `protocols/__init__.py::_ADAPTERS`, and add its captures to `tests/corpus/`.
  A new optional probe needs a unique `capability` and `diagnostics_key`; its key then shows in
  the diagnostics `probes` block of every dialect (the golden file changes). Code outside
  `protocols/` must not use a dialect symbol: `tests/test_architecture.py` checks every import and
  `protocols.<dialect>.X` access by name against `DIALECT_IMPORT_ALLOWLIST` (#360).

Key decode constants (`api.py`): base offset `d=1` (body[0] is the subtype byte);
`_temp_offset(raw) = raw - TEMP_OFFSET` with `TEMP_OFFSET=35`, returning `None` for
`SENSOR_DISCONNECTED=204`; `STATUS_MIN_BODY_LEN=6`.

### ATW profile (`sn8 171H120F`, Italtherm air-to-water, #22) — hardware-validated
Status `raw_body` (0-indexed; STANDARD misreads this 25-byte frame):
- `byte[8]`  = DHW setpoint, **direct °C** (`ATW_DHW_SETPOINT_INDEX`).
- `byte[9]`  = Zone-1 setpoint **×2** (0.5° resolution) → divide by 2.
- `byte[22]` = DHW tank current temp, **direct °C** (`ATW_DHW_TANK_TEMP_INDEX`).
- `byte[1]`  = flags (`ATW_FLAGS_INDEX`); bit `0x01` = space-heat demand (`ATW_SPACE_HEAT_DEMAND_BIT`).
- `byte[24]` = flags byte — **NOT an error code** (STANDARD wrongly read it as 128). `midea-local`
  (`C3BasicBody`, offset 23) names the bits: `0x80` `tbh_control`, `0x40` `HMIEnergyAnaSetEN`, `0x20`
  `SysEnergyAnaEN`. This explains the captured values: `0x80` (Italtherm #22, Rotenso #124), `0xe0`
  (Galmet #38/#118, Airwell #139), `0x60` (NØRDIS #120/#132), `0x00` (Italtherm Hydrablock #138, EcoSpar #141).
  One more NØRDIS frame has `0x40` (`NORDIS_ATW_STATUS_FRAMES["unit2"]` in
  `tests/test_dialect_profiles.py`; it is not in the corpus). `decode_c3_basic` decodes them into `C3BasicStatus.tbh_control` / `hmi_energy_analysis` /
  `sys_energy_analysis` (`None` on a 24-byte frame) for **diagnostics only**. The bit names are a
  `midea-local` candidate and are not confirmed on Dollin hardware.
  **Disproved hypothesis, do not use as a gate:** it was thought that `body[24] & 0x20` is set on
  the units where the `0x10` query works (NØRDIS #120, Galmet #118, Airwell #139) and clear on
  Rotenso, where `0x10` gives `1214`. The EcoSpar #141 diagnostics (v0.35.3) disprove it: that unit
  answers `0x10` (and `0x0A`, `0x05`, `0x07`) with `body[24]=0x00`, so both `0x20` and `0x40` are
  clear. No byte of the `0x01` frame is known to predict `0x10` support, so the probe-and-disable
  logic stays the only test. The earlier evidence and its limits:
  - In the corpus, `0x20` and `0x40` are set together on all 27-byte frames and on no 25-byte frame.
    The corpus cannot separate the two bits, and inside the corpus the frame length is an equal
    predictor.
  - The corpus has no `1214` record. The Rotenso (#143) and M-Thermal (#142) rejections are known
    from the issue threads only, and the corpus Airwell #139 case has no `0x10` frame.
  - The NØRDIS `unit2` frame is 27 bytes with `0x40` set and `0x20` clear. It has `body[2]=0x17`,
    the same as the #120 unit, which has tail `0x60` in the corpus. It is not known if `unit2` is
    the #120 unit. If it is, `0x20` changes at run time and is not a static capability flag.
  - An EcoSpar ECOSPAR-S10KAW-1N (#141, debug log on v0.33.4, not in the corpus) sends a 27-byte
    frame with `body[3:6] == a0,03,03`, `body[2]=0x13` and `body[24]=0x00` in all 292 polls
    (`body[25]` was `0x91`, and `0x90` in one frame). Both bits are clear on a 27-byte frame, so
    this unit can separate the frame length from the bits. It cannot separate `0x20` from `0x40`.
    v0.33.4 did not recognise the `0x02` frame of this unit as a placeholder, so it did not send
    the `0x10` probe. The v0.35.3 diagnostics (attached to #141 on 2026-11-27) show
    `0x10_unit_params.supported = True` with a full `0x10` frame, so `0x10` works with both bits
    clear.
- ATW reads `error_code` from `body[23]` only when the frame matches the C3 basic layout, else 0.
  It is 0 in every corpus capture. #129 (Hyundai HPSI-Split) pushed `0x45` (69 = panel E8, water flow
  fault) and then `0x00` five minutes later (corpus cases `atw_hyundai_25byte_e8_*_push_issue129`).
  Before #129 the ATW dialect forced it to 0, so the fault never showed. Known limit:
  `decode_c3_basic` returns None in Auto mode (`[4]` not 2/3), so `error_code` stays 0 in Auto mode,
  also when the unit has a fault. Do not decode `[23]` without a C3 basic match until a capture
  confirms the layout in Auto mode.
- ATW sets `comp_running=None` (no confirmed running signal in any 0x01 layout; only 0x10 sets it).
  On #129 (`171H120F`, v0.47.0 `iletcomfort.capture_probe` `mode: pages`, 2026-12-02), all four
  KJRH-120L2 page queries (`0x2010`, `0x2F10`, `0x2F12`, `0x2F17`) were also rejected with
  `code=1214`, like `0x10`.
- `decode_atw_status(body)` implements this. Uncertain HVAC mode/action is left conservative — validate
  on hardware before adding.
- **Sensor-template variant (#38, Galmet Prima 8GT):** a 75-byte `0x02` response containing only the
  subtype, 50 zeroes, and twelve `03,1e` pairs is a cloud placeholder, not live telemetry. The app can
  show live Zone-1 water/outdoor values that do not occur in that frame. Suppress template-derived
  temperatures and ODU current/voltage as unavailable, while retaining the status-derived Zone-1/DHW
  setpoints and DHW tank temperature. Since #341 `AtwAdapter.decode_sensors` keeps no field from a template:
  it returns a fresh `ITSSensors` with only `raw_body`. Before, the device `sw_version` showed
  `2000-00-00 v0` from the template, and the diagnostics showed template values for water flow,
  DC current/voltage and the online unit count. Gate on the frame structure as well as the ATW profile;
  never suppress or remap all `171H120F` sensor frames from `sn8` alone. The template also appears as
  38 bytes with constant `0x28` and no separator (Rotenso #124, Kaisai #123) and, on NØRDIS (#132),
  in Galmet's 75-byte shape with non-zero group payloads that read like `hh,00,hh,00` time slots — the
  app's live water/outdoor values appear nowhere in it. `atw_sensors_are_placeholder` therefore matches
  the structure: `02,00`, then only `03,<c>,x,x,x,x` groups sharing one `c` (≥ 6 groups, at most a
  single `00` between groups), plus the 38-byte active-schedule form (#128 Airwell Wellea M, #150
  Sinclair MSH-100IB-3/9) with a 6-bit enable mask in `body[1]` and six `[03|05, temp, sh, sm, eh, em]`
  slots carrying valid `HH:MM` clock bytes and uniform `03,<c>` idle slots. The active-schedule
  form also comes as **75 bytes** (#120 NØRDIS, `02,05,…`): `02` then two blocks of
  `[mask, 6 slots]`. `body[38]` is most likely the **second block's enable mask** (`00` on #120
  only because no block-2 slot is enabled), **not a fixed separator**; accept it as `<= 0x3F`
  like `body[1]`. Each block is validated by the same per-slot rules, with the cap of two idle
  headers applied **per block**, and the frame needs at least one active slot. The masks do not
  map consistently to `05`-tagged or active slots (#125 `0x13` has no `05` slots; #120/#128 have
  active `03` windows outside the mask), so do not gate on mask/slot agreement. Before this was matched, the unit showed bogus
  −35/−32 °C sensors and was never probed for `0x10`/`0x0A`, which it does answer.
- **27-byte status variant (#38 Galmet Prima 8GT, #132 NØRDIS Optimus Pro):** the same `sn8` also
  emits a 27-byte status layout. Galmet ends `e0,03,03`; two NØRDIS units end `60,04,03` and `40,05,00`
  and differ at `body[2]` (`0x15`/`0x17`). The shared signature is length 27 with
  `body[3:6] == a0,03,03`; every captured 25-byte frame has `0x90`/`0x50`/`0x68` at `body[3]`. Both
  NØRDIS captures match the app (Zone-1 Heating, target 33/35 °C at `body[6]`, DHW 50/60 °C, tank
  46/57–58 °C). In two same-moment Galmet captures, `body[6]` tracked the Zone-1 target directly (25/28 °C),
  while the Italtherm `body[9] / 2` field stayed at a false 24 °C. Gate this mapping on the status
  frame's structural signature, not `sn8` alone. When paired with the sensor template, climate current
  temperature is unavailable; do not relabel the separately exposed DHW tank temperature as Zone-1
  water temperature. Three controlled captures establish `body[1] & 0x01` as Zone-1 power for this
  layout: it is set (`0x05`) in both active-heating and compressor-stopped states, and clear (`0x04`)
  when Zone-1 is off. Decode that as Heat/Off only for this structural variant. The active and stopped
  frames were otherwise identical, so compressor running state and frequency are unavailable—never
  infer them from this bit or report false/0.

### `171H120F` frames match the standard Midea C3 basic body (`c3_basic.py`)
- Every `171H120F` status capture so far (Italtherm #22, Galmet #38, Rotenso Aquami #124 and a second
  Rotenso) is laid out like midea-local's `C3BasicBody` (`data_offset=1`): `[1]` power/flags (zone1
  `0x01`, zone2 `0x02`, DHW `0x04`, zone1 curve `0x08`, TBH `0x20`, fast DHW `0x40`), `[2]`
  capabilities (`0x10` = zone1 water-temperature control), `[3]` silent `0x02` / ECO `0x08`, `[4]`
  mode (3 heat, 2 cool), `[6]` zone1 water target, `[7]` zone2, `[8]` DHW target, `[9]` room target
  ×2, `[10..21]` limits, `[22]` tank, `[23]` error. `decode_c3_basic` decodes the raw fields into
  `ITSStatus.c3_basic`; `ProtocolAdapter.c3_basic(status)` returns it only for the ATW dialect.
- **DHW tank is gated on `cap_dhw` (#138):** units without DHW (`body[2] & 0x04` clear) still fill
  `[22]` with a non-reading: `0xf1` (shown as 241 °C) on an Italtherm Hydrablock 12 M (#138), and a
  constant `0x19` (25 °C) on five other no-DHW units (#47 Dantex DN-30CEV/AG, whose reporter says
  it has no DHW tank; #123 Kaisai KMK-100RY; #124 "western" `[2]=0x73`; #139 Airwell Wellea Split;
  #142 `@blahavl` `[2]=0x11`). `midea-local` also decodes `[2] & 0x04` as `dhw`. When the status
  matches the C3 basic layout and `cap_dhw` is False, `decode_atw_status` leaves `box_bottom_temp` unset, `AtwAdapter.decode_sensors` sets `th_temp=None`,
  and the `0x10` `body[38]` tank fallback is skipped. The "DHW Tank Temperature" sensor and the
  climate `th_temp` fallback therefore read unavailable (the water heater is not created without
  `cap_dhw`). The raw `C3BasicStatus.dhw_tank_temp` is still decoded for diagnostics. Frames without
  a C3 basic match keep `[22]` (no capability evidence). Known limit: `decode_c3_basic` returns
  None in Auto mode (`[4]` not 2/3), so a no-DHW unit in Auto takes the non-C3 path and its `[22]`
  is not gated. That is consistent with the no-evidence rule. There is deliberately no
  plausibility/range gate: `cap_dhw` captures in the corpus and reporter diagnostics read 28–58 °C
  (28, 35, 39 and 41 all occur), and `midea-local` reads `[22]` directly with no sentinel, so a
  range bound would be unfounded.
- **Unified `C3BasicStatus` read decode (`171H120F`):** Cross-checking `midea-local`
  (`MideaC3Device.process_message`) against 10+ Dollin hardware captures (`#22`, `#38`, `#120`, `#125`,
  `#129`, `#132`, `#134`, `#143`, `#150`, `#151`) confirms all `C3BasicStatus` frames use `[1] & 0x01`
  as Zone-1 power (`[4]` Cool/Heat), and `body[2] & 0x10` (`zone1_water_temp`) to select `body[6]`
  (direct water target) vs `body[9]/2` (0.5 °C room target). Compressor state stays `None` in `0x01`
  and is overlaid by `0x10` when supported. Note: `#124` (`merol77a`, `[2]=0x15`) had one snapshot
  reporting 24 °C (`[9]/2`) while `[6]=40` (unconfirmed since Comment 7); both `zone1_water_target`
  and `room_target` remain exposed as climate attributes alongside `zone1_temp_mode`.
- The DHW water-heater entity (`water_heater.py`) is added only after a status frame for an ATW unit
  matched the layout (re-evaluated on coordinator updates, since `sn8` can be unknown at setup).
- **Subtype `0x10` live telemetry (`v0.21.0`, #120 / #139 / #142):** `171H120F` firmware splits on
  whether the Dollin cloud accepts a `0x10` query. Confirmed working on NØRDIS (#120) and Airwell
  Wellea Split (#139: outdoor, water inlet/outlet, compressor frequency, ODU voltage, total energy,
  condenser/evaporator/plate-HX/refrigerant temps, and high pressure in kPa). Rejected/unsupported
  on Rotenso (#143) and Midea M-Thermal 16 kW (#142 `@blahavl`, 25-byte `[2]=0x11` with 38-byte
  schedule template). The ATW dialect's `optional_probes` asks for `0x10` only when `0x02` is a
  placeholder; the coordinator runs it and disables
  it for the session after the first `ApiError` or invalid frame. Compressor total run hours are not
  in `0x10`; they sit in subtype `0x0A` (`body[4..5]`, verified on NØRDIS #120) and are polled only
  when `0x10` succeeds, with their own single-probe `ApiError` session disable. The `0x10` energy
  counters (`total_kwh`, `total_thermal_kwh`) use the same sentinel filter as `0x04`
  (`atw.valid_energy_counter`: `0`/`0xFFFFFFFF` are never applied; the field keeps the base status
  value, i.e. unknown after a fresh poll/push decode, never `0`; #232).
- **`0x10` / `0x0A` values matched to the wired controller (#341, #366):** a Kanion S10kW-1N sent
  two diagnostics files, each within one minute of photos of the nine `OPERATION PARAMETER #00`
  pages (2026-12-01). Exact in both: Heat Pump Capacity `0x10[58..59]` u16 /100 kW (3.02, 2.20;
  midea-local reads one byte at `[58]`), compressor suction Th `[47]` s8 (−3, −2; new field
  `suction_temp`, **not** `th_temp`, which is the DHW tank), target frequency `[49]` (32, 38; also
  #118), and compressor run time in minutes `0x0A[2..3]` u16 (3620, 3694). Fan speed `[3]`×10 and
  compressor current `[17]` also match (#118 has four varying Sinum pairs for `[17]`). All six are
  diagnostic sensors, disabled by default, gated on a live `0x10` frame like EXV. They are live
  values: a reused or retained `0x10`/`0x0A` gives only its counters and **clears** these six
  values (`_ATW_UNIT_LIVE_STATUS_FIELDS`, `sensors.suction_temp`, `live=False`), because a phone-app
  push rebuild starts from the cached snapshot and would otherwise republish the setup-poll value
  (P2). A transient probe failure reuses the last good frame for one poll, as for `comp_frq`. The run time is a timer of unknown reset behaviour, so it is `MEASUREMENT`, not
  `TOTAL_INCREASING`. The same captures confirm water flow (0.72/1.48 m³/h) and `total_kwh`
  (= controller POWER CONSUM 729/730 kWh). Not decodable yet: SV1–3, pumps, backup heaters and gas
  boiler (identical in both sets; `0x10[28..33]` constant). Without a T1 sensor, `[34]` copies TW_O,
  so never publish T1 from it. `0x19` (25) is not a "not connected" marker: the controller shows
  Tw2 `[35]` and Ta `[39]` as `--` but T5 `[38]` as 25 °C with the same byte.
- **The `0x10` reply holds the unit serial:** the full reply is about 200 bytes. From `body[96]` it
  has string blocks: `-` padding at 96..159 on #118, and the unit serial in ASCII at 160..191 (the
  `sn8` at 169..176). No decoded field is at or after `body[96]` (the last one is the thermal counter
  at 71..74). `mask_atw_unit_params_serial` sets `body[96:]` to zero and keeps the length. It runs
  in `query_atw_unit_params`, in the coordinator before the body goes into `raw_frames` or the
  transient cache (`OptionalProbe.sanitize`), and in `apply_atw_unit_params` before `raw_body`
  is set. So diagnostics (`raw_frames`, `sensors.raw_body`) never show the serial. The debug log
  lines use `protocols.redact.redact_frame_hex_for_log`, which masks any C3 body that starts with
  `0x10`, and the fresh-read and short-sensors `ApiError`s give only the body length and the first
  3 bytes. Before this fix the diagnostics file and the debug log published the serial. If a new
  field is decoded from `body[96]` or later, move the mask start and pin the change with a test.
- **Airwell Wellea Split (`sn8 171H120F`, #139) controlled Silent/ECO test:** 27-byte status with
  `body[2]=0x73`, `body[3]=0x90`, tail `e0,05,00` (does not match the `body[3:6] == a0,03,03`
  Galmet/NØRDIS signature). Both Silent Level 1 and Super Silent (Level 2) set `body[3] & 0x02`
  (`0x90 → 0x92`), confirming `0x01` only carries binary Silent ON/OFF (`super_silent_level` lives
  in `0x05`), while ECO left `body[3]=0x90` unchanged. Follow-up forced-mode captures (#139 C8)
  confirmed separate responses matching `midea-local` (`main`): **`0x05`** 10-byte Silent (`bit 0`
  ON/OFF, `bit 1` timer 1, `bit 3` Super Silent retained even when OFF, `body[2..9]` timer slots)
  and **`0x07`** 7-byte ECO (`bit 0` ON/OFF, `bit 1` timer, `body[2..6]` timer slots). We also
  retain the `0x05 <= 6B` ECO fallback (`midea-local` #300) in `apply_atw_silent` / `apply_atw_eco`.
- **Cross-checking `wuwentao/midea-lua` and `midea-local` before reverse-engineering `0xC3`:**
  Before guessing any `0xC3` byte offset, bitmask, scaling rule, or SET frame format, check the
  official vendor-authored Lua 5.1 protocol scripts archived in
  [`wuwentao/midea-lua`](https://github.com/wuwentao/midea-lua/tree/main/lua/0xC3) (`lua/0xC3/`):
  `T_0000_C3_171H120F_2023062601.lua` (ATW), `T_0000_C3_17100003_2024011601.lua` (KJRH-120L),
  `T_0000_C3_171000AU_2024010201.lua` (AQUAPURA), and `T_0000_C3_10004830_2025112601.lua`
  (KJRH-120L2 `17100007`). Also cross-check
  [`midea-lan/midea-local`](https://github.com/midea-lan/midea-local)
  (`midealocal/devices/c3/message.py`), without adding `midea-local` as a runtime dependency (it
  couples to local LAN/MSmartHome and risks HA Core dependency clashes). Treat both Lua scripts and
  `midea-local` as **P4 candidate byte maps** — still verify against at least one real Dollin
  hardware capture before publishing.
  Known divergence: `midea-local` reads the `0x10` fan speed at `body[4] * 10`, while Galmet #118
  hardware (and `T_0000_C3_171H120F_2023062601.lua`) show `body[3]` (`0x35` → 530 RPM, matched to
  Sinum). Do not copy that offset.

### `171H120F` control: standard Midea C3 SET — hardware-validated on Rotenso Aquami (water) & Heiwa (#42, room), opt-in
- **Writes work with the standard Midea C3 SET**, not the 62-byte ITS frame (`build_c3_set`, `1214`):
  `c3_frame.build_c3_frame` (same AA header as the query), message type `0x02`, body `01 [power]
  [mode] [z1] [z2] [dhw] [room×2] [curve flags]`, direct °C (no +35). Accepted with `code=0`; the
  device answers with its full new status. Validated one at a time on a Rotenso Aquami (EU,
  2026-11-17), each re-queried and reverted, all in Heat mode with water-temperature control: DHW
  target, DHW power, Zone-1 water target, Zone-1 curve, Zone-1 power (from HA, confirmed in the
  app). The exact accepted frames are pinned in `tests/test_c3_basic.py`.
- Silent = SET body `05` + 9 bytes, ECO = `07` + 6 bytes; bit 0 of the first byte is on/off (and
  bit 3 is Super Silent for `0x05`, cleared explicitly when selecting Silent Level 1 via
  `ILetComfortMuteSelect`) and the rest is the unit's timer schedule, copied from a fresh `05`/`07`
  query (midea-local zeroes it). A reply shorter than the validated layout (silence 9 data bytes,
  ECO 5 + one accepted `00` pad) is rejected before any SET — never zero-fill a schedule.
- **Gating:** control is an options-flow opt-in (`CONF_C3_BASIC_CONTROL`, offered only for ATW units)
  because Italtherm (#22), Galmet (#38), and other `171H120F` frames also match the layout but are
  not validated for writes. Only the ATW dialect plans C3 SETs (other dialects refuse C3-only
  intents) and it never plans the legacy ITS frame; `c3_basic.apply_basic_changes` refuses mode changes, any Zone-1
  power-on/setpoint/curve change unless the unit is already in Heat (a Heat request must never power
  on Cool), water-target writes on room-mode units (and vice versa), and DHW/Fast-DHW writes when
  `cap_dhw` is False. Both water-temperature (`body[6]`) and room-temperature (`body[9]`, 0.5 °C)
  setpoint writes, `Fast DHW` (`switch.*_fast_dhw` when `cap_dhw`), and `select.*_silent_mode`
  (Off / Level 1 / Level 2) are routed through C3 basic/feature SET when opt-in is enabled.
- **One write path (#113):** entities send typed commands (`commands.py`) to
  `coordinator.async_send_command`, which asks the selected dialect's pure
  `ProtocolAdapter.plan_write(command, WriteContext)` for a `WritePlan` (`protocols/write.py`).
  Capability checks, ranges, refusals and frame encoding live in the dialect
  (`protocols/{standard,aquapura,atw,kjrh120l}.py`). A plan is static (KJRH-120L short writes) or
  read-modify-write: it names the `FreshRead` query and a pure `encode(fresh_body)`.
  `run_write_plan` does read → encode → send inside `coordinator.async_execute_command`, which
  handles the phone-app guard, a per-appliance `_write_lock` spanning the fresh read → SET (and any
  auth retry, which repeats the read), one re-auth, `HomeAssistantError` wrapping, and refresh on
  success only. `WriteRefused` is surfaced verbatim; `ApiError`/`ValueError` as "Heat pump command
  failed: …". The client is write transport only (`send_hex_command`). Frame builders live in
  `c3_basic.py` / `protocols/kjrh120l.py` / `c3_frame.py`; entities pass semantic commands only
  (no hex). `tests/test_write_planning.py` is the (dialect, state, command) → hex | refusal table.
- Query support on Rotenso (`171H120F`): `01`, `05`, `07` return real data; `02` returns the
  placeholder template; `04` zeros; `08`, `09`, `0A`, `10` are rejected with `1214` (whereas `0x10`
  and `0x0A` succeed on NØRDIS #120 and Airwell #139).

### KJRH-120L dual variant (`sn8 17100003`, #5 / #69) — hardware-validated reads & Zone-1 writes
- The same `sn8` covers pure-DHW and Zone-1 + DHW controllers. Gate the dual layout only when status
  `body[8] == 1` and `body[9] == 1`; pure-DHW captures have `0/0`.
- Dual layout: `body[12]` is the Zone-1 setpoint and `body[15]` is the DHW setpoint.
- Zone-1 is read-only in the climate entity. A field `0x08` write was tested on hardware and always
  forced 23 °C, regardless of the requested value, so do **not** use it.
- The app's Zone-1 setpoint write is field `0x04` (`00 04 01 <°C> ff`), confirmed by read-back. Run
  mode is field `0x03` (heat 3, cool 2; paired with the Zone-1 setpoint clamped into the destination
  mode's reported range) and Zone-1 power is field `0x00`. Implemented in PR #149 / v0.19.0 as
  dedicated Zone-1 Target (`number`), Mode (`select`), and Zone-1 Power (`switch`) entities gated on
  a latched `CONF_KJRH120L_ZONE1_CAPABLE` observation in `entry.data`; see
  `docs/KJRH120L_CONTROL_PROTOCOL.md`.
- Evidence limit on the gate above: on one dual unit, `body[8]`/`body[9]` follow the Zone-1/Zone-2
  power state, not a fixed hardware marker. With Zone 1 switched off they read `0/0`, so the
  unlatched `kjrh120l_has_zone1` check reads that unit as pure-DHW (the new Zone-1 entities use the
  latched flag to stay available across off states and restarts). Whether the issue #5 pure-DHW
  hardware lacks a zone is not known. See `docs/KJRH120L_SYSTEM_DECODE.md`.
- DHW uses a separate Number entity and the confirmed short field `0x07` write. Pure-DHW keeps its
  existing climate behavior.
- **Controls from the 2026-12-01 app capture (#69)**, each confirmed by read-back on one dual unit
  (docs PR #353). All are gated like the Zone-1 entities (`kjrh120l_zone1`, the latched flag). The
  DHW Power switch uses that gate too: there is no wider KJRH-120L entity gate, and the evidence
  comes from a dual unit only.
  - Auto run mode: field `0x03` value 5, read at status `body[11]`. The Mode select offers
    `heat`/`cool`/`auto`. Auto is paired with the current Zone-1 setpoint unchanged, as the app sent
    it (`00030105ff00040123ff`); no Auto range is decoded, so Zone 1 Target is unavailable in Auto.
  - Zone 1 Weather Curve switch: `00 36 01 <0/1> ff`. Its state is read from `body[16]` and
    `body[80]`, which moved together in the capture; the vendor has separate heat and cool curve
    states and which byte is which is unknown (`kjrh120l_zone1_curve_state`). On when either byte
    is 1, off only when both are 0, otherwise unknown (also on a body of 80 bytes or less; the
    captured `0x01` body is 94 bytes). With the curve on, `body[12]` is the curve's target and the
    unit ignores field `0x04`. A mode change (heat, cool or auto) would store the curve's target as
    the fixed setpoint through its paired `0x04` (52 against 35 on the test unit), and no app
    capture shows a mode change with the curve on. The projection carries this:
    `EntityCapabilities.kjrh120l_zone1_target` (`kjrh120l_zone1_target_support`) is available and
    writable only while the curve is known to be off. While it is on or unknown, Zone 1 Target is
    unavailable (as in Auto) and the Mode select keeps its state but raises the support's
    `read_only_reason` (`KJRH120L_RUN_MODE_CURVE_ACTIVE` or `KJRH120L_ZONE1_CURVE_UNKNOWN`) before
    anything is sent. The Heat Pump climate still shows the target. `plan_write` stays the last
    guard: it refuses a Zone-1 target write (`KJRH120L_ZONE1_CURVE_ACTIVE`) and a mode change
    (`KJRH120L_RUN_MODE_CURVE_ACTIVE`), and an unknown curve state with
    `KJRH120L_ZONE1_CURVE_UNKNOWN`. The climate entity writes neither field on this model (dual:
    read-only Zone-1 card; pure-DHW: the DHW field `0x07`). In phone app mode
    `read_only_capabilities` replaces a `read_only_reason` with `PHONE_APP_READ_ONLY`, the same
    text as the session refusal.
  - Fast DHW (`00 0b 01 <0/1> ff`, `body[19]`) and TBH (`00 0a 01 <0/1> ff`, `body[18]`) switches.
    The unit acks either with code 0 and drops it unless the tank is below the DHW setpoint, so the
    state comes from the read-back only, never from the command.
  - Silent Mode switch and Silent Level select (Silent / Super silent). The switch state is status
    `body[21]` (`silence_set_state`; `body[31]` is `silence_on_state`, off outside a timer window).
    Every Silent write is a read-modify-write plan: a fresh `ffff050505ff` read
    (`build_kjrh120l_query(0x05)`, the one builder that `Kjrh120lAdapter.build_query` also uses),
    then the whole group `02` block, fields `0x3a`..`0x45` in order (`02 <field> 01 <value> ff`),
    copied from 0x05 `body[field - 0x32]` (`body[8..19]`) with only the target fields changed. The
    unit's 0x05 reply of 2026-12-01 (pinned in `tests/test_kjrh120l_controls.py`) has a 21-byte
    body: header `05 fe 02 3a 02 45 00 0c` (group `02`, fields `0x3a` to `0x45`, count 12), the
    twelve values, then `ff`.
    It holds no serial, so it is stored unmasked. `kjrh120l_silent_block` refuses a 0x05 reply
    shorter than 20 bytes, one whose first 8 bytes are not that full header, one with enables or
    level outside 0/1, or one with timer bytes outside 0-23 / 0-59: the write is refused before any
    SET, and timer bytes are never invented. On changes only `0x3a` and the level only `0x3b`. Off
    sends `0x3a` = 0 **and** clears both timer enables (`0x3c`, `0x41`), keeping the times, as the
    app does: in the iOS capture of 2026-12-01 (third session, same unit), Silent off with timer 1
    enabled (block `1,0,1,12,0,15,0,0,22,0,7,0`) sent `0x3a` = 0 together with `0x3c` = 0, and the
    next reads showed `body[21]` 1 to 0 and every enable 0. Only timer 1 was armed there; `0x41` is
    cleared too because the unit holds `0x3a` at 1 while either enable is 1 (script replay,
    2026-12-01). This app capture replaces the earlier script-replay-only reason. The level is kept
    while Silent is off and selecting it does not switch Silent on. A Silent write is refused
    (`KJRH120L_SILENT_NEEDS_ZONE1`) unless the unit is dual (latched or Zone 1 in the status).
  - Subtype 0x05 for the level comes from the KJRH `OptionalProbe` in `probe_catalogue`
    (`fetcher="query_kjrh120l_silent"`, `capability="kjrh120l_silent"`). The dialect asks for it
    only with the Silent entities' evidence: `optional_probes(..., zone1_latched=...)` (the
    coordinator passes its latch through `OptionalProbeRunner.async_run`) or Zone 1 in this frame,
    and only when the status carries `body[21]`. A pure-DHW unit never sends it.
    `ILetComfortClient.query_kjrh120l_silent` sends the short query (the cloud rejects the long C3
    query here) and raises `ApiError` when the reply fails `kjrh120l_silent_block`, so the first
    rejection or invalid block disables the probe for the session and the level select goes
    unavailable; Silent writes still try their own fresh read. Its `ProbeState` is its own
    (diagnostics `0x05_kjrh120l_silent`), never the ATW `atw_silent` / `0x05_silent`. On a push
    rebuild the retained 0x05 level applies only while its `0x3a` agrees with the pushed
    `body[21]` (the ATW rule).
  - Silent Mode state never falls back to the legacy `ctrl_flag`: the adapter flag
    `legacy_silent_flag` is False for the KJRH-120L, so a body without `body[21]`, also one too
    short to decode at all, reads unknown, not off.
  - Not written: the curve type (`0x2d`, only values 1 and 6 captured, range unknown) and the Silent
    timer times (never changed in the app).
- Outdoor ambient temperature (`t4_temp`) is decoded from `body[57] - 196` (v0.20.0, #156), live-
  verified on v0.22.0 (#142 `@keramys`: `0xca` → 6.0 °C matching app 6 °C). In `@keramys`'s Normal vs
  Silent Level 2 capture diff, `body[21]` and `body[31]` both flipped `0x00 → 0x01` (#69
  confirmed them as `silence_set_state` and `silence_on_state`; only `body[21]` is decoded)
  while `body[49]` remained `0xdd` (tank temp remains unmapped). `@keramys`'s working unit also
  reports `authStatus=0, activeStatus=0` in `appliance` metadata, so those zero flags alone do not
  explain `code=1214` (relevant to #121).
- **The KJRH-120L `0x02` frame is mostly zero and no field in it has ever matched the app, so nothing
  from it is published** (#119, #131, #136, #142). It is not byte-identical across captures: #119's two
  differ at `body[12]` (`0x1e`/`0x00`), and #142 v0.18.3 has `03,64,08` at `body[14..16]` (decoded as
  refrigerant 100 °C / plate HX 8 °C) that v0.22.0 lacks. `Kjrh120lAdapter.decode_sensors` is therefore an **allowlist**:
  it returns a fresh `ITSSensors` holding only `raw_body` (for diagnostics) and `t4_temp` from status
  `body[57]`. DHW tank (`th`), refrigerant/plate HX (`tf`/`tp`), water inlet/outlet, condenser,
  evaporator, ODU voltage/current, water flow, DC bus, and the ODU firmware version (device
  `sw_version`) are unknown, not 0. Climate current temperature (`twin_temp`) is unknown. Add a field
  back only with app-matched evidence from a frame that changes; the likely source for outlet water,
  energy and compressor data is the 247-byte `0x10` (`docs/KJRH120L_SYSTEM_DECODE.md`, unmapped).
- **`comp_running` is unknown (`None`) on KJRH-120L.** The status frame has no confirmed
  compressor-running signal, and DHW/Zone-1 power is not one. Never report it as `False`.
- **`ibh_running` is unknown (`None`) on KJRH-120L and KJR-86T3 (#130).** No IBH signal is mapped
  from their frames. `ITSStatus.ibh_running` defaults to `False`, so each of these decoders must set
  it to `None`. Before this fix, "IBH Running" showed "Not running" on a KJR-86T3 unit.
- **`error_code` is unknown (`None`) on KJRH-120L, KJR-86T3 and KJRH-120L2 (#319).** No fault field
  is mapped in their frames, tables or pages. `ITSStatus.error_code` defaults to `0`, so each of these
  decoders must set it to `None`. "Error Code" and "Error" then show unknown, not `0` and OK.
  `HeatPumpState.has_error` is `None` when the code is `None`. No Repair issue reads the error code.
  To map a fault field, get diagnostics while the app or the controller shows a fault (see #319).
- The #148 corpus cases' `0x02` frame appears byte-identical to the #5 frame (50 bytes), while
  `docs/KJRH120L_SYSTEM_DECODE.md` says the #148 unit's `0x02` is 99 bytes, so it is likely filler,
  not a #148 capture.

### KJR-86T3 table dialect (`sn8 17186T3A`, AQS Energie AQUAPURA variant, #126) — hardware-validated on one unit
- The controller ignores every C3 subtype query (the cloud returns the 1-byte `aa,0b,c3,…,01,2e`
  echo of #126). It answers **table** queries: message type `0x03`, 16-byte body `01 <table u16 BE>`
  zero-padded (the unpadded form is echoed too). The app reads tables 0/100/400/500/600/610/900/1000
  via `luaQuery({"u16_table": N})`. Reply body: `[0]=00`, `[1..2]` table, `[5]` series `0x83`,
  `[11]` period, then data; u16 big-endian signed, temperatures ×10, `7fff`/`ffff` = unused.
- Decoded (matched against the app's decoded `luaQuery` JSON at the same moment): table 500 `[13]`
  power, `[14]` mode (`0x40` Eco), `[15..16]` DHW setpoint, `[17]` silence, `[20]` SG-ready; table 900
  `[30]` tank temp (→ `th_temp`); table 1000 `[31]` voltage, `[43]` Tp, `[45]` Th, `[47]` T3, `[49]` T4,
  `[85..88]` energy u32 /100 kWh. Table 100 reports the 38–70 °C DHW range.
- **Table 1000 holds the unit serial (#130):** from byte 125 the table is a zero-padded string area.
  On the #130 unit, bytes 157..178 held a 22-character ASCII serial; the #126 unit had zeros. Only
  the firmware string (`V8`/`V10`, bytes 205..212) is kept; `mask_kjr86t3_serial` sets every other
  byte from 125 to the end to zero (no decoded field is there). It runs before the frame is stored,
  so diagnostics (`raw_body`, `sensors_temperature_scan`) never show the serial.
  `redact_kjr86t3_frame` masks the same bytes in the MQTT debug log lines, and the table-mismatch
  `ApiError` gives only the body length and the first 3 bytes, never the reply. Before this fix the
  diagnostics file published the serial.
  **General rule:** never store, log or raise a raw table 1000 reply or a raw ATW `0x10` reply
  (both hold the unit serial). Mask the body before it is stored. Send every frame hex that goes
  into a log line through `protocols.redact.redact_frame_hex_for_log` (it applies both rules). An
  error text gives only the body length and the first 3 body bytes, never the reply.
  A second unit (#130) agrees with the app: setpoint 46 °C, tank 50.2 °C (app 50), T4 14.1 °C
  (app 14), energy 210.49 kWh (exact).
- **Reads are declarative (`ReadPlan`):** `ProtocolAdapter.plan_status_read` / `plan_sensors_read`
  (pure/sans-I/O, mirrored after `WritePlan`) return table 500+1000 and 1000+900 read plans for
  KJR-86T3, page 0x2010+0x2F12 and 0x2F10 read plans for KJRH-120L2, and standard subtype 0x01/0x02
  read plans for every other dialect.
- **Writes:** message type `0x02`, body `00 <table> ff ff 83 ff 00` + data; a field read at reply
  body[k] is written at body[k−4], `0xff` leaves a byte unchanged, and the body keeps the table length
  (a 35-byte table-500 write is echoed). The device replies with the updated table; an **echo of the
  command means rejected** (`WritePlan.verify`). Validated: DHW setpoint and silence (table 500).
  Power at `[13]` is not applied through table 500, and SG-ready accepted 0 but refused 1, so power,
  mode, boost and SG are refused before sending. Silent Mode is single-level (Level 2 refused).
- `accepts_status_push` is False (#308): a pushed `0x01` frame does not use the table layout, so the
  acquisition state machine keeps the polled table status. No `0x01` push has been seen from this
  controller.
- No table field is mapped to a fault code, so `error_code` is `None` (unknown, #319). Tables 0, 400,
  600 and 610 are not read; one of them can hold the fault code.

### KJRH-120L2 page dialect (`sn8 17100007`, Kaisai KHC-12RY3-B, #272) — read-only, one unit
- The controller echoes the C3 `0x01` query (1-byte body `aa,0b,c3,…,03,01,2e`), so STANDARD setup
  failed. It answers **page** queries through the same `send_hex_command`: message type `0x03`,
  body `00 <page u16 BE> ff 1c ff ff 00 ff ff` (`build_kjrh120l2_page_query`). Reply body
  (frame[10:-1]): `00 <page u16 BE>`, then the page data. A reply shorter than 20 bytes or for another
  page is an `ApiError`; its text gives only the body length and the first 3 body bytes, never the
  reply (#320, same rule as KJR-86T3 #130). Values are big-endian: temperatures i16 ×10 (`7fff`/`8000` = unused), other
  u16 `ffff` = unused, u32 counters `0`/`ffffffff` = unknown (`None`, never 0).
- Reads: `plan_status_read` = pages `0x2010` + `0x2F12`, `plan_sensors_read` = page `0x2F10`.
  Page `0x2F12` is optional: an echo or a reply for another page leaves both energy counters
  `None` and the status is still decoded from `0x2010`. A cloud `ApiError` from
  `send_hex_command` (for example `1214`) still stops the whole status read.
  In phone app mode the values come from the setup read only (no usable push).
  `apply_overlays` copies the `0x2F10` status fields (compressor, pressure, EXV, run hours) into the
  status. When the sensors query fails, the cached `0x2F10` page gives those values.
- `0x2010` (configuration): `[10]` Zone-1 power, `[13]` run mode (midea-local C3: 1 auto, 2 cool,
  3 heat; only heat seen), `[14..15]` Zone-1 water target. Power off → status mode 0; on → heat 1,
  cool 2, auto 3 (the legacy view shows auto as off); another run mode → 0 `Unknown(<n>)`.
  For diagnostics only (`ITSStatus.kjrh120l2`, `Kjrh120l2Status`): `[16..17]` Zone-2, `[18..19]` room
  and `[20..21]` DHW targets, `[30]` DHW capability, u16 ×10 limits `[43..50]` Zone-1 heat max/min and
  cool max/min, `[59..62]` room max/min, `[63..66]` DHW max/min, and the raw `0x2F12` body as hex.
- `0x2F10` (telemetry): `[10]` compressor Hz (`comp_running = comp_frq > 0`), `[13]` T3, `[15]` T4,
  `[19]` water inlet, `[21]` water outlet, `[23]` ODU current A, `[25]` ODU voltage V, `[39]` high
  pressure ×10 = kPa, `[52]` water flow (/100 m³/h), `[88..91]` compressor run hours, `[127]` EXV steps,
  `[141]` DC bus V, `[143]` DC current /100 A.
- `0x2F12` (energy): `[25..28]` produced thermal energy and `[37..40]` consumed electrical energy,
  u32 /100 kWh.
- Not mapped: `0x2F10` Tp (discharge, `[17]`), Th (suction, `[43]`), TF (`[46]`), buffer tank (`[137]`),
  fans, pump hours and pump PWM. The integration's `tp_temp`/`tf_temp`/`th_temp` mean plate HX,
  refrigerant and DHW tank, which are different sensors, so they stay `None`. The `0x2F12`
  instantaneous power and capacity are not mapped. Page `0x2F17` is not read. `0x2010[104..108]`
  is the controller clock (`YY MM DD HH MM`, local time; about 10 minutes fast on the #272 unit); not
  published.
- Evidence limit: one unit, captured 2026-11-30 with the compressor running (plus a 2026-11-29 `0x2010`
  frame with Zone 1 off), compared with controller photos taken at a different time. **Paired** on
  2026-12-01 (a log of 8 records, 18:05–18:11 UTC, with controller photos taken in the same
  seconds; two records are pinned in `tests/test_kjrh120l2.py`): the Zone-1 target (`[14..15]`
  followed a change 64 → 65 → 64 °C), water outlet (58.1 °C exact), T4 and run mode (Heating).
  Zone-1 power `[10]` went 1 → 0 in the log, but no controller screen shows Zone-1 power, so it is
  not paired: the controller's "Operating status" is another field (it read Off at 18:05 while `[10]`
  was 1). No value was photographed while the compressor ran (frequency, pressure, EXV, currents,
  `0x2F12` power/capacity), so those are still not paired with a controller reading. Who sent the 2026-12-01 target and Zone-1 changes (app,
  controller or the reporter's prototype) is not known, so they are no write evidence.
- `0x2F17[11]` is a candidate for the controller's "Operating status" (from the reporter's prototype
  only; not mapped). It read 0 at both Off photos and 1 in the one frame with the compressor at
  24 Hz (no photo). At 18:10:51 it read 0 with the compressor still at 11 Hz, so it is **not**
  compressor running (P1). Not published until a paired On capture and a P4 candidate exist; reading
  it would add a fourth page query to every poll. If published: a diagnostic entity that never sets
  `comp_running` or `hvac_action` (P6).
- Flags: `periodic_status_push = False`, `accepts_status_push = False` (a pushed `0x01` frame does not
  change the polled state), `polls_extended_telemetry = True` (`HeatPumpState` then publishes EXV, water
  flow, DC bus and thermal energy, which are otherwise ATW `0x10` only). No optional entities; the
  climate is a read-only Zone-1 card (target from `[14..15]`, bounds from the decoded limits, fallback
  35–65 °C; current temperature = water outlet, then inlet).
- Writes: a sparse TLV on page `0x2010` (from midea-local #898) is **not validated**. `plan_write`
  refuses every command (`KJRH120L2_WRITES_REFUSED`).
- No page field is mapped to a fault code, so `error_code` is `None` (unknown, #319).
- Not in `tests/corpus/`: the corpus decodes `0x01` frames, which cannot express page reads (same
  choice as KJR-86T3). The real frames are pinned in `tests/test_kjrh120l2.py`.

### AQUAPURA profile (`sn8 171000AU`, AQS Energie split HPWH, #12; discriminator collision under audit)
- The real water/tank temp is in `status.box_bottom_temp` (status byte[17], offset-decoded → e.g. 40 °C).
- The standard `sensors.twin_temp`/`twout_temp` (sensors bytes 25–26) are `0x23` null-fill → decode to 0
  (that was the "water temp = 0" bug). On the #12 unit all five bytes of sensors `body[23..27]`
  (T2, T2B, water inlet, water outlet, T1) hold `0x23`, while `body[21]`/`body[22]` are live.
  `AquapuraAdapter.decode_sensors` sets those five fields to `None` only when the full block is
  `0x23`. One or more `0x23` bytes next to a different value is a real 0 °C reading and stays. The
  shared STANDARD decode is unchanged.
- The corpus case `aquapura_issue12_tank_temp_in_box_bottom` and `_aquapura_status_body` /
  `_aquapura_sensors_body` are **representative fixtures**, not captures: every byte is `0x23` except
  the evidence bytes (status `body[17]`, sensors `body[22]`). The values `0x2323` (8995) for
  `total_kwh`, `comp_frq`, EXV, pressures and run hours in that case are fixture artefacts.
- The real #12 frames are in the diagnostics files attached to issue #12. The v0.6.0 pair is the
  corpus case `aquapura_issue12_real_capture_v060`. On the real status frame, `total_kwh` is unknown
  (raw `00,00`), run hours are 850, and `comp_frq` decodes to 512 from `body[42..43]` = `02,00`. 512
  is not a plausible frequency, and it sets `comp_running` to True. This is an open decode question
  for that unit. Do not change it without an app value from the reporter.
- A second hardware variant with the same `sn8` publishes live inlet/outlet values and no tank
  temperature (see the next item). Climate current temperature therefore keeps a nonzero `th_temp` when present and
  otherwise falls back to `twout_temp`, then `twin_temp`. Do not assume `sn8` alone distinguishes these
  AQUAPURA layouts.
- On that second variant, status `body[17]` is the `0x23` null-fill, and `box_bottom_temp` decodes to
  exactly 0.0. `AquapuraAdapter.decode_sensors` then sets `th_temp` to `None`, so "DHW Tank
  Temperature" is unknown and not 0.0 °C. Do not use the raw `0x02` `body[17]` byte as the tank
  temperature: no app value confirms it (corpus case `aquapura_null_fill_tank_live_inlet_outlet`).
- The 16-bit ITS counters in `decode_its_status` feed `TOTAL_INCREASING` sensors: energy (status
  `body[44..45]`) and compressor run hours (`body[46..47]`). A raw `0` or `0xFFFF` keeps the field
  `None` (`_valid_u16_counter`, #234, #252). Evidence (#234): the energy counter is 0 on all three
  real STANDARD/AQUAPURA frames (#11, #12 v0.6.0, the null-fill variant), so no unit is known to
  report energy here. Run hours are 22, 850 and 168. Fan run hours (`body[48..49]`, not exposed) are
  0 on all three. No frame has shown `0xFFFF` or a wrap, and no app value confirms the energy unit.
  Do not add wrap tracking without such a capture; HA's own reset handling covers a real wrap.
  The same filter applies to the ATW `0x0A` run hours (`apply_atw_hmi_params`): a raw `0` or
  `0xFFFF` keeps the previous value.

### Entity routing (important)
- Entities read **only domain-named `HeatPumpState` properties** (`protocols/base.py`), never
  `ITSStatus`/`ITSSensors` wire fields (#111). Model-specific routing lives in the property
  (data-driven) or in a `ProtocolAdapter` method (e.g. `dhw_target_temp`). Add a property before an
  entity needs a new value.
- **Climate entities map a dialect `ClimateView` (#192):** `ProtocolAdapter.climate_view(status, ctx)` /
  `zone2_climate_view` (read as `coordinator.climate_view` / `coordinator.zone2_climate_view`) return
  modes, mode, target, step, min/max, supported features, availability and the user-facing
  `read_only_reason` / `temperature_refusal` (`protocols/views.py`). The regimes live in the dialects:
  legacy status-mode view (`legacy_climate_view`, STANDARD/AQUAPURA and ATW without a C3 layout),
  KJRH-120L pure-DHW vs dual read-only Zone-1 card (`kjrh120l_climate_view`), ATW C3 read-only vs
  opt-in control (`atw_climate_view`, `atw_zone2_climate_view`). `climate.py` holds no model logic:
  it raises the view's refusal before sending (so the phone-app guard order is unchanged) and passes
  the requested value.
- **Clamping and range refusals are dialect-owned (#113/#192):** `plan_write` clamps
  `SetTargetTemperatureCommand` to the climate view's bounds (STANDARD/AQUAPURA by mode, KJRH-120L
  20–70 °C, ATW C3 range), ATW `SetZoneTargetCommand(2)` to the Zone-2 view, ATW
  `SetDhwTargetCommand` to the reported DHW range (`atw_dhw_target_range`, else HA's 110–140 °F
  water-heater default the entity shows), and KJRH-120L `SetDhwTargetCommand` to 35–60 °C;
  `kjrh120l_zone1_target` refuses a Zone-1 target that is not a whole degree or outside the reported
  range. Entities never clamp. Non-finite service values are refused when the command is built
  (`entity.target_command`).
- **Which optional entities exist is dialect-owned (#192):** `ProtocolAdapter.entity_capabilities(status,
  ViewContext)` returns an `EntityCapabilities` (`protocols/views.py`): one `EntitySupport(exists,
  possible, available, writable, read_only_reason)` each for Boost, Silent Mode (mute), Zone-2
  climate, DHW water heater, the opt-in C3 switches, Zone-2 curve, Fast DHW, the KJRH-120L Zone-1
  group and the KJRH-120L Zone 1 Target / Mode writes (`kjrh120l_zone1_target`, curve-gated). Read it as
  `coordinator.entity_capabilities` (`protocols.project_entity_capabilities(sn8, state, ctx)`); while
  `sn8` is unknown, `exists` comes from the STANDARD default and anything any dialect could expose stays
  `possible` (`profile_settled=False`). Platforms add entities with `entity.async_add_supported` and
  must not import `ModelProfile` or call `resolve_profile` / `get_adapter(...).profile`.
- **Phone app coexistence mode is read-only in the projections (#266):** `ViewContext.writes_allowed`
  (from `SessionPolicy.allows_writes`) is False in that mode. `protocols.project_*` then pass the
  dialect a context without the C3 opt-in (`views.dialect_context`), mark every `EntitySupport` not
  `writable` (`read_only_capabilities`), and turn every `ClimateView` into a state-only card with
  `read_only_reason = PHONE_APP_READ_ONLY` (`read_only_climate_view`). This is done once in
  `protocols/__init__.py` for all dialects; do not repeat it in a dialect. The session refusal in
  `coordinator.async_execute_command` stays as the final guard. Switches/selects/numbers that HA
  cannot show as read-only (Boost, Silent Mode, KJRH-120L Zone-1 group) keep their state and are refused
  by that guard. `REMOVABLE_CAPABILITIES` do not depend on the opt-in, so a mode change never
  removes registry entries.
- **Push-only entities (#129):** `ViewContext.receives_push` is True when push is requested and
  allowed: always in phone app mode, and in HA-primary mode with "Also receive MQTT push" on (and
  the kill switch on). It means "requested", not "running", so the entities stay possible while
  `sn8` settles. The ATW dialect sets `EntityCapabilities.push_operation` from it
  ("DHW Active" and "Heating Active" binary sensors, "Last Energy Update" sensor); other dialects leave it unsupported.
  It depends on the operation mode and the push option, so it is not in `REMOVABLE_CAPABILITIES`:
  after a change to a mode or option without push the entities are not created again and their
  registry entries stay (unavailable).
- **Availability, push health and merge state in combined mode (#315, #316, #345):** polling
  alone drives overall availability. Only the push-only data (DHW Active, Heating Active, Last Energy Update,
  ATW IBH Running) goes unavailable, after an MQTT outage longer than
  `PUSH_OUTAGE_GRACE_SECONDS` (60). After such an outage the `0x04` flags read unknown until the
  next live `0x04` frame. The energy counters and t4 keep their last value. The diagnostics
  `coordinator.push` and `coordinator.merge` blocks show the push health and the merge state. The
  details are in [`docs/COMBINED_MODE.md`](docs/COMBINED_MODE.md).
- **Boost and Silent Mode are hidden on the KJRH-120L (#192):** no Boost write was ever captured,
  and the legacy three-level Silent Mode select (`<code>_mute`) does not match the KJRH-120L Silent
  block (they sent DHW-OFF before #229 and refuse since). Silent on that controller is the Silent
  Mode switch and Silent Level select of the Zone-1 group (#69, see the KJRH-120L section). Because they used to be created for every model,
  `entity.async_remove_unsupported` removes exactly the `<code>_boost` / `<code>_mute` registry entries
  owned by the config entry when the dialect says they are not `possible`, at setup and, while `sn8`
  is unknown, on coordinator updates until the profile settles (so a late KJRH resolution also removes
  the live entities). Every other model keeps them with unchanged unique_ids. The helper only accepts
  names in `REMOVABLE_CAPABILITIES` (options-independent support); an option-dependent capability such
  as the C3 switches would delete entities and user customisations whenever the opt-in is turned off.
- **Climate/water-heater temperature names (#219):** HA 2026.11 replaces `temperature_unit`,
  `current_temperature`, `target_temperature` (and `_high`/`_low`, and the `_attr_` forms) with
  `native_*` names; the old names stop working in 2027.11. HA before 2026.11 reads only the old
  names, and the locked test HA is 2026.10.4. So each entity class defines the native name and an
  old-name alias that returns it, **in the same class** (HA 2026.11 warns about a class that has
  the old name without the native name). Add a new temperature property in the same way.
  `tests/test_native_temperature_api.py` checks this rule. Remove the aliases when the minimum HA
  is 2026.11 or later.
- `sensor.py`: **"Water Inlet Temperature"** ← `water_inlet_temp` (`twin_temp`); **"DHW Tank
  Temperature"** ← `dhw_tank_temp` (`th_temp`).
- **Unknown vs zero:** telemetry fields (`comp_frq`, `exv_drg`, `pressure_h/l`, `total_kwh`,
  `comp_total_run_hours`, sensor `tf/tp/th_temp`, `odu_*`, `water_flow`, `dc_*`) default to `None`
  and are set only by a decoder/overlay that actually carries them. Never default a telemetry field
  to `0`: TOTAL_INCREASING energy/run-hours reading 0 for unknown is a meter reset in HA statistics.
  `error_code` keeps the default `0` for the dialects that decode a fault byte (STANDARD, AQUAPURA,
  ATW). A dialect with no mapped fault field sets it to `None` (KJRH-120L, KJR-86T3, KJRH-120L2;
  #319). The ATW Auto-mode case stays `0` (known limit, see the ATW section).
- `climate.py` `current_temperature` (`climate_current_temperature`) is **profile-aware**: `th_temp`
  for AQUAPURA and validated ATW layouts, unavailable for the ATW sensor-template variant, and
  `twin_temp` for STANDARD.
- For ATW/AQUAPURA the tank temp is routed into **`th_temp`** (so the correctly-named "DHW Tank
  Temperature" entity shows it). Do **not** route a tank reading into `twin_temp` (that mislabels "Water
  Inlet"). This was corrected after a reporter flagged it.

### Vendor `0xC3` plugin control schema (write path) — from the vendor's own bundle

Fetched with `scripts/fetch_plugin.py` (dev tool; usage in `CONTRIBUTING.md`). Bundle availability on
the **US tenant** (`appId 8010`), checked 2026-09-08:

| `sn8` | model | bundle |
|---|---|---|
| `17100007` | KJRH-120L2 | ✅ `0xC3` v1.0.65, 13.7 MB — 30 Weex screens, all `Mthermal*` (M-thermal) |
| `171H120F` | KJRH-120F/K (ATW) | ❌ `2200004` — product exists, **no plugin registered** |
| `17100003` | KJRH-120L | ❌ `2200004` |
| `171000AU` | AQUAPURA | ❌ `2200007` — not in this region's catalogue |

`2200004` did **not** budge under sweeps of `sdkVersion` (0/1/2018–2099 variants), `clienttype` (0–4),
`type` case (`0xc3`/`0XC3`), `language`, `firmwareVersion`, or `version`. The EU host with a US token
answers `9999`, so confirming whether the **EU** tenant registers those two needs an **EU account**.

**Crucial: the bundle contains NO byte offsets.** The plugin is JSON-level: screens call
`luaControl({params: {control_type, <field>: <value>}})` (reads use `luaQuery`), and the JSON→byte
conversion happens in the app's **native Lua** for `0xC3`, not in the JS. So the bundle is the source of
truth for **field names, value domains and semantics** — the frame bytes still need the Lua or a capture.
Do not expect this route to hand over a byte map.

The Lua is not obtainable from the cloud on this tenant (this answers @dzerik's open question in #48 —
it fails for a C3 tenant too): `/v1/device/status/lua/get` → `9999` for every body shape tried;
`/v1/product/upgrade/lua/get/latest` and `/v1/product/lua/get/latest` → `1800` with a **valid** token;
`type=lua`/`0xC3.lua`/`luaFile` on the plugin endpoint → `2200007`.

The two `luaGet` routes that `midea-local` uses were also tested in #48:
- OEM SDK `POST /v2/open/sdk/product/encrptedLuaGet` (vendor spelling), signed with the native
  `clientId`/`clientSecret`: tested only on @dzerik's EU tenant (`appId 1020`). Every model returned
  `2202101` ("product not found"), also his own non-C3 appliance, and the decryption was correct (a
  wrong key gives a format error). That tenant therefore has no Lua profiles at all. The US tenant
  (`appId 8010`, which has C3 appliances) was **not** tested; it needs its own `clientId`/
  `clientSecret` from `libmidea_oem_core.so`.
- Public MSmartHome `POST /v2/luaEncryption/luaGet` (the `midea-local` `download_lua` route, through
  @dzerik's `holabrain-ha/scripts/fetch_lua_codecs.py`): `1318` ("no latest lua uploaded") for
  `0xC3` with `171H120F`, `17100003` and `17100007`. The same route returned codecs for other device
  types (`0xE1`, `0xAC`, …), so the route works but has no codec for these OEM model codes. Real
  (non-OEM) Midea model codes were suggested and not tried.

Not tested on any route: `17186T3A` (KJR-86T3, #126, found after #48) and any new controller model code.

**`control_type` — the command-group selector.** The bundle carries it in two encodings (decimal in one
constants block, `0x20X0` in another):

| group | dec | hex |
|---|---|---|
| `base` | 1 | `0x2010` |
| `day_time` | 2 | `0x2020` |
| `holiday_away` | 4 | `0x2040` |
| `silence` | 5 | `0x2050` |
| `holiday_home` | 6 | `0x2060` |
| `eco` | 7 | `0x2070` |
| `install` | 8 | `0x2080` |
| `disinfect` | 9 | `0x2090` |
| `weeks_dhw` / `weeks_zone1` / `weeks_zone2` | — | `0x20D0` / `0x20E0` / `0x20F0` |
| `weeks_schedule` / `weeks_all_schedule` | 131 / 132 | — |
| `dhw_schedule_1..4` | 33537–33540 | `0x8301`–`0x8304` |
| `zone1_schedule_1..4` | 33553–33556 | `0x8311`–`0x8314` |
| `zone2_schedule_1..4` | 33569–33572 | `0x8321`–`0x8324` |

Note our `build_c3_set` writes `0x02` at `frame[9]` while the vendor's *base* control group is `1`/
`0x2010`. **Do not assume those are the same field** — that equivalence is unproven.

**The four writes #54 asked about — all under `control_type = base`:**

| write | field(s) | domain |
|---|---|---|
| Zone-1 setpoint | `zone1_temp_set` | `stringNumber`, bounded by `zone1_heat_min/max_set_temp` and `zone1_cool_min/max_set_temp` |
| Zone-2 setpoint | `zone2_temp_set` | as above with `zone2_*` bounds |
| Room setpoint | `room_temp_set` | bounded by `room_min/max_set_temp` |
| DHW setpoint | `dhw_temp_set` | bounded by `dhw_min/max_set_temp` |
| power | `zone1_power_state`, `zone2_power_state`, `dhw_power_state` | `"on"` / `"off"` — **strings, per zone, separate from mode** |
| mode | `run_mode_set` | `"auto"` / `"cool"` / `"heat"`; when auto, `runmode_under_auto` = `"cool"` / `"heat"` |
| weather-curve enable | `zone1_curve_state`, `zone2_curve_state` | `"on"` / `"off"` |
| weather-curve select | `zone1_curve_type`, `zone2_curve_type` | `1`–`8` presets, `9` = custom |

There is **no weather-curve *offset* field**. The custom curve (`type 9`) is edited as temperature points
through the same `zone1_temp_set`/`room_temp_set`/`dhw_temp_set` keys on the CurveCustom screen — so the
"curve offset" #54 assumed exists is not a key in the vendor's model.

Capability/supporting fields worth knowing: `heat_enable`, `cool_enable`, `dhw_enable`,
`double_zone_enable`, `zone1_temp_type` (`water_temperature_type` | `room_temperature_type`),
`zone1_terminal_type` (`fan_coil` | `floor_heat` | `radiatior` — the vendor's own typo),
`boostertbh_en`, `forcetbh_state`, `fastdhw_state`, `silence_on_state`, `eco_on_state`,
`holiday_on_state`, `holiday_on_type` (`0` off / `1` away / `2` home), `auto_min/max_set_temp`.

**What this does and does not unblock (#42 / #43 / #49):** it gives the vendor's semantic model —
booleans are the strings `"on"`/`"off"`, modes are strings, per-zone power is independent of mode, and
setpoint bounds are device-reported rather than hardcoded. It does **not** give the frame bytes, and
`/appliance/control/hexadecimal` takes hex. The remaining paths are the Lua, or an **iOS** capture (the
iOS app uses the HTTP endpoint and therefore sends already-encoded hex; Android is MQTT-only — §2b, #42).

### Android MQTT write investigation (#78)

The official Android package is `com.mbt.iletcomfort`. Version 1.7.0 contains AWS IoT, Eclipse Paho,
the `/midea/dev/` topic fragment, and the Midea OEM native libraries. Its application code is wrapped
by **KwProtect**: static JADX analysis exposes only `com.kiwivm.security.StubApplication` and the
loader, while the real classes are decrypted at runtime. Do not repeat static decompilation expecting
to find the publish call unless an unprotected older build becomes available.

The push client debug-logs a syntactically valid `commandHex` only when it cannot decode the message
as status, and only on the already-scoped appliance topic. Use that probe with `phone_app` mode while
making one official-app change at a time. If no line appears, the next step is a runtime capture of the
app's exact publish topic. Never widen the integration subscription to a broker wildcard: the broker
does not enforce per-appliance topic ACLs.

The push client also debug-logs every frame that it applies, as `MQTT push frame kind=status|energy
retain=<flag> command_hex=…`. Before v0.33.0 the `0x04` frames were logged only as unhandled frames;
after #217 they were applied and not logged, so a debug log had no energy frames. The retain flag is
logged because on #129 both energy counters went back to a pair from about two hours earlier. The
integration keeps only the newest pushed values, so the older frame came from MQTT. A retained message
that the broker replays on subscribe, or a late duplicate from the cloud, is the cause; neither is
confirmed. Since #334 a retained frame cannot lower a counter in use (§3, "Retained `0x04` counter
guard"); that is the only counter guard. Do not add a guard for live frames until a log line shows a
live late duplicate.

---

## 5. Code map

| File | Responsibility |
|------|----------------|
| `api.py` | `ILetComfortClient` (login, `list_appliances`, `send_hex_command`, `query_status`/`query_sensors`); frame build/parse (`build_c3_query`, `build_c3_set`, `parse_hex_response`, `extract_c3_body`); decoders `decode_its_status`/`decode_its_sensors` + dataclasses `ITSStatus`/`ITSSensors`; `_temp_offset`; `AuthError`/`ApiError`. Dialect-specific status lives in typed sub-structs (#236): `ITSStatus.kjrh120l` (`Kjrh120lStatus`), `ITSStatus.atw` (`AtwFeatureStatus`, Silent/ECO), `ITSStatus.c3_basic` and `ITSStatus.kjrh120l2` (`Kjrh120l2Status`, KJRH-120L2 page fields, nested like `c3_basic`); diagnostics and the corpus flatten them back to `kjrh120l_*` / `atw_*` keys via `protocols.flatten_status`. |
| `error_codes.py` | Vendor C3 numeric `error_code` → panel code + description table; `sensor.py` exposes known entries as attributes while preserving the numeric sensor state. |
| `energy_cloud.py` | Signed client for the vendor energy-statistics service (#277). Imports no Home Assistant code (only stdlib, `requests`, `cloud`, `session`, `const`; `cloud` also needs `cryptography`), so dev scripts can load it. Pure core: `EnergyQuery` (the six calls, validated `datetime.date` / `EnergyPeriod` params), `build_request`, `build_headers` (v1 headers from `cloud.build_v1_headers`, signed with `cloud.sign_v1` and the app key, plus `accessToken`), `parse_envelope`. Blocking transport `EnergyCloudClient(session, region, token_provider)`: one pass over the region hosts, next host only on `3114016` or a connection error/timeout, keeps the host that worked; `allow_redirects=False`, streamed body capped at 5 MiB. Returns the raw `data`. `EnergyAuthError` is a `session.AuthError` (`14005`/`12001` or no token); other errors: `EnergySignatureError` (`3014`), `EnergyTokenMissingError` (`3010`), `EnergyRegionError`, `EnergyApiError`, `EnergyResponseError`, `EnergyTransportError`. Never logs the token, signature, serial or values. Used by `energy_sync.py` (#278). |
| `scripts/fetch_plugin.py` | **Dev tool, not shipped** — fetches the vendor per-model plugin bundle (`0xC3` = Weex JS) via the `version:"0.0.0"` downgrade on `/v1/product/upgrade/plugin/get/latest`. Source of truth for the control **schema** (not bytes) — see §4. |
| `scripts/energy_probe.py` | **Dev tool, not shipped, read-only** — asks the vendor energy-statistics service (`/api/apps-oem` on `us.ibuildinghvac.com` for `us`; for `eu` both `eu.ibuildinghvac.com` and `hbtapp-prod.mideaibp.com`, one summary block each, because the EU host is not known; `--host` asks one host only; v1 app-key signing + `accessToken` header, else `errorCode 3014`; `app=iLetComfort`) for each appliance on the account and prints a redacted shape-only summary for public issues (#265). `--checks` adds a `checks:` block (hour labels, time-zone offsets, hourly vs daily sums, thermal/category sums, daily range, other data keys; `--recheck-minutes N` ≤ 30 waits once and counts changed hourly points) that reads the values but prints only yes/no, counts, whole hours/minutes/percents, time-of-day labels and allowlisted units. Messages name the token and `--save-raw` files by file name only, never the folder. Request paths and bodies (`EnergyQuery`, `build_request`), signed headers (`build_headers`), region hosts (`ENERGY_HOSTS`/`energy_hosts`), `OK_ERROR_CODE`, the `CODE_*` constants and the 5 MiB cap come from `energy_cloud.py`; the probe keeps its own per-host loop (no `EnergyCloudClient` fallback) and its own raw response handling (not `parse_envelope`, which raises on non-2xx, non-envelope and error responses), because the summary shows HTTP status, byte counts, `errorMsg` and shapes. Loads `cloud.py` and `energy_cloud.py` through a stub package (so `energy_cloud` shares the probe's `cloud` module), so it runs without Home Assistant. Needs Python 3.11 (`StrEnum` in `energy_cloud.py`). |
| `scripts/c3_probe.py` | **Dev tool, not shipped, read-only** — sends C3 queries for `171H120F` units and decodes them (midea-local C3 layouts); reads only `ILET_EMAIL`/`ILET_PASSWORD`/`ILET_REGION` from `.env`. Cannot send SET frames. Masks the `0x10` unit serial before it prints or stores a reply. `pages` sends the KJRH-120L2 page queries (message type `0x03`; default `0x2010`, `0x2F10`, `0x2F12`, `0x2F17`) to find out if a `171H120F` unit answers them (#129). Each page gets one outcome: `reply`, `echo`, `rejected` (cloud code), `auth` or `transport`; the query is sent again one time after a stale connection. Every page reply has each run of 6 or more printable ASCII bytes set to zero before it is printed or stored (`mask_ascii_runs`), because an unknown page can hold the serial. The decode uses the KJRH-120L2 offsets, which are not validated on `171H120F`. |
| `protocols/__init__.py` / `protocols/profile.py` | Dialect selection: `ModelProfile` enum, `_SN8_PROFILES` table, `resolve_profile`, and the adapter registry `get_adapter(sn8)`. |
| `protocols/{standard,aquapura,atw,kjrh120l,kjr86t3,kjrh120l2}.py` | One `ProtocolAdapter` per dialect (`kjr86t3`: table reads/writes, #126; `kjrh120l2`: page reads + validated Zone 1 power/target writes, #272/#378): query encoding, status/sensors decode, optional probes and overlays, write planning, entity projections and capability flags. **Add new model support here** (see §4 "Adding a dialect"). |
| `probe_capture.py` | Remote HA-native read-only diagnostic probes (`iletcomfort.capture_probe` action + `probe_captures` diagnostics block, #377/#382): `snapshot` (slots `a`/`b`), `pages`, `subtypes`, and `energy_temp_profile` (outdoor temps only, via `energy_cloud.py`). Runs inside the coordinator's existing session and write lock; phone-app mode allows `snapshot` only; serial-redacted before storage. |
| `protocols/probes.py` | `OptionalProbe` (subtype, label, min length, `requires`, `sanitize`, `fetcher`, `capability`, `diagnostics_key`): what a dialect asks the coordinator to probe. `sanitize` maps the reply body to the stored form (ATW `0x10`: serial masked). `fetcher` names the `ILetComfortClient` method (#348), `capability` the key of the session `ProbeState` in `DeviceCapabilities`, and `diagnostics_key` its key in the diagnostics `probes` block (#360). |
| `protocols/push_energy.py` | **Pure** (#348): `PushEnergyRules` (what a dialect's push energy frame means: subtype, `min_len`, merge, retained guard; `ProtocolAdapter.push_energy`, ATW: `atw.AtwPushEnergy`) and `EnergyLedger` (the merged frame, the literal last frame and the retained guard record). The health machine owns one ledger. `protocols.is_push_energy_frame` asks the rules of every dialect, so `mqtt.py` routes an energy frame without naming a subtype (#358). See `docs/COMBINED_MODE.md`. |
| `counter_source.py` | **Pure** (#358): the session energy counter-source policy of combined mode, outside `protocols/` because it is session policy, not dialect logic: `Undecided`/`Latched`, `resolve_counter_source` / `observe_live_energy`, `UNDECIDED_POLLS_BEFORE_PUSH`, `CounterSourceTracker` (owned by the health machine, reset on a dialect change, restore once per dialect) and the `entry.data` record helpers `counter_source_record` / `stored_counter_source`. `protocols/` must not import it (`tests/test_architecture.py`). See `docs/COMBINED_MODE.md`. |
| `protocols/redact.py` | `redact_frame_for_log` / `redact_frame_hex_for_log`: mask the KJR-86T3 table 1000 serial and the ATW `0x10` serial in a frame for log text. Use it for every frame hex in a log line. |
| `protocols/snapshot.py` | `build_snapshot(adapter, status, sensors, raw_frames, *, retained_subtypes=False, energy_notify=None)` — the **one** pure step that applies the profile sensors decode and every ATW overlay (0x10 → 0x0A → 0x05/0x07 when C3 basic → 0x04 last). `_poll`, the health machine's push handlers (`on_push_status`, `on_push_energy`) and the corpus contract all use it (#225); never re-implement the overlay chain elsewhere. Pushes pass `retained_subtypes=True` (0x10 counters only, 0x05 reconciled with the 0x01 Silent bit) and the coordinator's sentinel-filtered 0x04 state as `energy_notify`; `raw_frames[0x04]` stays literal. The overlay chain itself is the dialect's `apply_overlays` (ATW: `atw.apply_atw_overlays`; KJRH-120L: the 0x05 Silent level; no-op elsewhere). What to probe is the dialect's `optional_probes`; `OptionalProbeRunner` runs the probes. It also re-exports the ATW `merge_atw_energy_notify` / `guard_retained_energy_counters` (now in `atw.py`, #348). |
| `c3_basic.py` | Standard Midea C3 basic status decode (`decode_c3_basic`, `C3BasicStatus`) and validated SET builders (`apply_basic_changes`, `build_basic_set`, `build_feature_set`) for `171H120F`; used by the ATW dialect's `plan_write`. |
| `c3_frame.py` | Low-level C3 framing (`build_c3_frame`, `build_c3_query`, `build_c3_set`, `parse_hex_response`, `extract_c3_body`, `_temp_offset`). |
| `energy_history.py` | **Pure, stdlib only** (#276): `parse_hourly(data, window, rule)` / `parse_daily(data, first_day, last_day, rule)` convert the `data` object of the vendor energy-statistics responses into sorted `EnergyPoint(start_utc, metric, category, kwh: Decimal)` plus typed `ParseIssue`s (never raises; no labels or values in issue text or `repr`). `RequestWindow` (the request day) is separate from `TimeRule` (the label zone/position); `TimeRule` has no default: `TimeRule.local_start/local_end(tz)`, `UTC_START`, `UTC_END` (`candidate_rules`) until #281 decides. `null`/`""` → no point; sentinels, non-kWh units and values above 100 kWh/h (2400 kWh/day) are dropped; unknown category types are dropped with an issue; the three thermal fields are three `Metric`s (only `allEnergyProduce`, the total, is imported). `merge_results` joins days. DST rules: `docs/ENERGY_HISTORY_DESIGN.md`. |
| `energy_statistics.py` | **Pure planner** (#276): `statistic_id` (`iletcomfort:<code>_<metric token>_<category token>` from the permanent `METRIC_ID_TOKENS`/`CATEGORY_ID_TOKENS` tables, same pattern as HA `VALID_STATISTIC_ID`; the thermal total `allEnergyProduce` has the token `thermal`; its two parts `energyProduce`/`energyReProduce` are PROVISIONAL, not imported, and refused without `allow_provisional=True`), `plan_rows` (hourly `RowPlan` with a continuous Decimal `sum` from a `Baseline`), `plan_reimport` (every row to write for a mid-history re-import; stored hours without a new point keep their state; `delta`/`adjust_from` for `Recorder.async_adjust_statistics`), `build_metadata`. HA is imported only in `detect_metadata_form` / `_version_dependent_fields` (the one place for `has_mean` vs `mean_type`/`unit_class`) and under `TYPE_CHECKING`. |
| `energy_sync.py` | **Energy-history import** (#278): orchestration of `energy_cloud` → `energy_history` → `energy_statistics` → recorder external statistics. `EnergyHistorySync` (one per entry, `coordinator.energy_sync`, None when the option `CONF_ENERGY_HISTORY` is off): backfill from `getStartDateForSn` (accepts a leading `YYYY-MM-DD` only), one `getHourInfoList` day per request, oldest first, at least `REQUEST_DELAY_SECONDS` (2 s) between two requests, progress in `entry.data[CONF_ENERGY_BACKFILL_DAY]` after the recorder commit; then each run (hourly in HA primary mode) reads today and the 2 days before (`LOOKBACK_DAYS = 3`) in date order and joins them with `merge_results`. Only `IMPORTED_STATISTICS` (electricity × 7 categories, thermal total `allEnergyProduce` × 4) and complete hours are written. Every write is `plan_reimport` over the range, then `Recorder.async_adjust_statistics` for the later rows when `adjust_from` is set (never also `rows_after`). `RecorderStatisticsStore` reads with `get_last_statistics` / `statistics_during_period` in the recorder executor (baseline = first stored row at or after the range start, `sum − state`) and waits for the commit. `LABEL_TIME_RULE` (no default, TODO #281) gates the option, the sync and the service `iletcomfort.import_energy_history` (`config_entry_id`, `start`, `end`; end before today, ≤ 366 days, not before the start date; refused in phone app mode; runs as an entry background task). Repair issues `energy_signature_rejected` / `energy_region_rejected`. The store reads the last written row back after the commit (and gives up after 300 s) before progress is saved. Only the first enabled entry of an appliance code imports (`is_import_owner`); turning the option off clears the progress keys. `async_stop` cancels and waits for the sync tasks before it closes the client, and `async_unload_entry` calls it before the coordinator leaves `hass.data`. `diagnostics_block` gives counts, codes, dates and the host only. Session rules: §3. `sync_state(status)` gives one of `SYNC_STATES` (`idle`, `running`, `backfilling`, `error`, `stopped`, `not_running`; in this order of precedence: stopped, backfilling/running, not_running for a reason that prevents a run, error, idle); `diagnostics_block["state"]` and the status sensor use it. Since #275 the diagnostics `state` values changed: a duplicate entry, `no_serial` and `recorder_not_loaded` give `not_running` (before: `idle`), a failed run gives `error` and a backfill gives `backfilling`. The sync pushes each status change to listeners (`async_add_listener`, removed on entity removal): run start and end, backfill start and end, a reason change, saved progress and a permanent stop. `async_build_entry_sync` builds the sync before the platforms (so `sensor.py` can add its sensors) and `__init__.async_setup_entry` starts it after them; if the platform setup fails or is cancelled, the sync is stopped and its client is closed. `EnergyHistorySync.started` is True only after `async_start` passed the recorder check; until then the service refuses with `energy_history_not_started`. |
| `water_heater.py` | DHW entity for ATW units whose status matches the C3 basic layout. |
| `coordinator.py` | `ILetComfortCoordinator` (`DataUpdateCoordinator[HeatPumpState]`): polling, re-auth, cache-fallback, offline Repair card. `coordinator.data` is the typed `HeatPumpState` returned by `build_snapshot` (`status`, `sensors`, `raw_frames`); there is no dict snapshot (#111). Caches `appliance_meta` (best-effort, never fatal) and exposes `sn8`; selects the adapter via `get_adapter(sn8)` (resetting caches and probes when the adapter changes after the metadata fetch) and runs its `optional_probes` through `probe_runner`. Handles push frames (`_on_push_status` / `_on_push_energy`, called by the push supervisor after its stopped-client check) and the phone-app status watchdog; the push client lifecycle is `push_supervisor` (#348). It implements `PushSupervisorHost` for the supervisor (#358). Never names a dialect subtype (`tests/test_architecture.py`). Tests drive push through `tests/push_helpers.py`, never through the frame handlers. |
| `probe_runner.py` | `OptionalProbeRunner` (#348): runs the dialect's optional subtype probes for one poll (session `ProbeState` in `DeviceCapabilities`, keyed by `OptionalProbe.capability`, session disable on a first `ApiError` or invalid reply, transient fallback, the last valid reply per subtype, the reuse step from `reusable_subtypes`) and returns `ProbeRound(raw_frames, outcomes, reused)`. No Home Assistant import (`run_blocking`). |
| `push_supervisor.py` | `PrimaryPushSupervisor` (#348): the MQTT push client in both operation modes: start/stop/sync, the hourly retry after a failed HA-primary start, the `push_start_failed` Repair, the outage grace timer, the link token (drops events and frames from a stopped client in `handle_status` / `handle_energy` / `on_link`), the renewal-failed hook and `diagnostics()` (`coordinator.push_diagnostics`). It sees its owner only as the typed `PushSupervisorHost` protocol and never imports the coordinator (#358, `tests/test_architecture.py`). See `docs/COMBINED_MODE.md`. |
| `diagnostics.py` | Redacted snapshot: raw frames, decoded status/sensors, `sensors_temperature_scan` (per-byte `_temp_offset` map — use it to find a model's misplaced temp byte), and the `appliance` metadata block. `APPLIANCE_TO_REDACT = {owner, sn, name}` (keeps `applianceType`/`modelNumber`/`sn8`). The `coordinator` block also includes `push` (MQTT push health, #316), `merge` (counter source and push merge state, #345, `merge_diagnostics`) and `energy_counter_guarded` (#334). The `energy_history` block (`energy_sync.diagnostics_block`) has no energy value, serial or token. |
| `climate.py` / `number.py` / `sensor.py` / `binary_sensor.py` / `switch.py` / `select.py` / `water_heater.py` | HA entities; they read domain-named `HeatPumpState` properties and the dialect projections (`coordinator.entity_capabilities`, `coordinator.climate_view`) only. `climate.py` is a thin `ClimateView` mapping. See §4 entity routing. `sensor.py` also has two diagnostic energy-history sensors (#275), created only when `coordinator.energy_sync` is not None and the entry is the import owner (label rule set, option on, region with energy hosts, `energy_sync.is_import_owner`; also in phone app mode). A duplicate-appliance entry gets no energy-history sensors: its unique IDs are the same as those of the owner, and Home Assistant sets up entries concurrently, so a duplicate could take the IDs and show "Not running" while the owner imports. The sensors: "Energy history status" (`<code>_energy_history_status`, ENUM of `energy_sync.SYNC_STATES`, attributes from `energy_sync.sensor_attributes`: `last_backfill_day`, `skipped_days`, `last_error_kind`, `last_error_code`, `reason`, `host`, `schedule` `hourly`/`setup_only`; never an energy value, the serial or the token; all these attributes are in `_unrecorded_attributes`, because the backfill saves progress once per day and each save updates them; the state is recorded) and "Energy history last success" (`<code>_energy_history_last_success`, TIMESTAMP, unknown until the first good run after each start, because the time is not stored). They are not `CoordinatorEntity`s: `should_poll` is False and the sync pushes the state. When the option is turned off, they are not created again and their registry entries stay (unavailable); do not remove them, because they are option-dependent (§4, `async_remove_unsupported`). Their unique IDs are pinned in `tests/test_hardware_corpus.py`. |
| `protocols/base.py` | `HeatPumpState` (`coordinator.data`, domain-named read properties, unknown = `None`) and the `ProtocolAdapter` contract. |
| `protocols/views.py` | Pure, dialect-owned entity projections (#192): `ViewContext` (C3 opt-in, latched KJRH Zone 1), `EntityCapabilities` / `EntitySupport` (which optional entities exist, may appear, are available and writable), and `ClimateView` (+ `legacy_climate_view`, `NO_ZONE2_VIEW`, the climate refusal messages). |
| `entity.py` | `build_device_info`; `CapabilityGatedEntity` (the `available` rule of sensors and binary sensors: coordinator and the description's `support_fn` capability, #348); `async_add_when_capable` / `async_add_supported` (add from the capability projection, keep listening while `possible`); `async_remove_unsupported` (remove stale registry entries the dialect never exposes); `target_command` (build a target command from an unclamped service value). |
| `config_flow.py` / `__init__.py` / `const.py` | Setup, entry, constants. |
| `strings.json` / `translations/en.json` | UI text for the config/options flows, selectors, entity names and states (`entity.sensor.*`) and Repair issues. Home Assistant loads only `translations/<language>.json` for a custom integration, never `strings.json`. Edit `strings.json`, then copy it to `translations/en.json`; `tests/test_translations.py` fails when they differ, or when the config flow uses an error, step, field, selector option, abort reason or placeholder (or the coordinator a Repair issue key) that has no text, or when `energy_sync.py` uses a Repair issue, a service refusal (`exceptions`) or `services.yaml` a service or field that has no text. The checks read the code with regular expressions, so keep keys as literals or `const.py` constants. Do not use `[%key:…%]` references (only HA core tooling resolves them). |
| `tests/` | pytest suite; real captured frames are pinned as fixtures (e.g. issue-#11 frames for STANDARD regression). Build a test `coordinator.data` with `tests/snapshot_helpers.py::make_state(status, sensors, raw_frames, sn8=...)`, which runs the production `build_snapshot`. |

---

## 6. Diagnosing a "wrong/empty sensor" report (playbook)

1. Ask for a **diagnostics file** (Settings → Devices & Services → iLetComfort → ⋮ → Download
   diagnostics) **and** the **real value from the iLetComfort/BTRI app** at the same moment.
2. From diagnostics, read the `appliance` block (`sn8`!) and `sensors_temperature_scan`.
3. Cross-reference the app's real value against the scan / raw bytes to find the correct byte.
4. If it's model-specific, add/extend an `sn8` dialect under `protocols/` (default-safe), TDD against
   the real frames, keep STANDARD unchanged.
5. If setup fails before diagnostics exist (`1214` / truncated): get **debug logs**; the fix needs the
   command the **iLetComfort app** sends (mitmproxy capture — see §2b, no rooting assumptions).

---

## 7. Dev & release workflow

- **`main` is protected:** required status checks `pytest` (which runs `ruff`, `mypy`, and `pytest`
  in one runner via `tests.yml`) + `Validate Conventional Commits title`, and `enforce_admins=true`.
  **No direct pushes** — they're rejected. Land changes via a PR (CI auto-runs, ~30s) and merge.
- **release-please** drives versioning from Conventional Commits on `main` (`feat:` → minor, `fix:`/
  `docs:` → patch/none). When using the default `GITHUB_TOKEN`, its release PRs are **bot-authored,
  so CI does not fire** on them and `enforce_admins` blocks override → **close+reopen the release PR
  as a real user** to trigger checks, then merge (or set the `RELEASE_PLEASE_TOKEN` repo secret so
  release PRs trigger CI automatically). Repo **auto-merge is disabled**.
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
