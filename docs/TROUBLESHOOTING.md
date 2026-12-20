# Troubleshooting & reporting issues

This integration talks to your heat pump over a binary protocol (the "C3"
protocol) whose byte layout was reverse-engineered from a small number of real
devices. **Different brands and models pack the same readings at different
positions in the data.** That's the most common reason a sensor on your model
shows up as `0`, `Unknown`, or empty while it works fine on someone else's unit.

To add support for your model, the maintainer needs to line up two things:

1. The **raw data frames** your device sends, and
2. The **real values** for those same readings, read from the official app.

This guide shows how to collect both. Doing this once usually turns a "sensor X
is empty" report into a one-line fix.

---

## 1. Before you file

- **Check the device in the official app** (iLetComfort / BTRI). If a reading is
  also wrong or missing *there*, the problem is on the device or vendor-cloud
  side, not in this integration.
- **Look for a Repair card.** If Home Assistant shows a *"Heat pump appears
  offline"* Repair under **Settings → Devices & Services**, the integration has
  been getting empty responses and is showing the last known values. Wait for it
  to clear (it does so automatically when the device starts responding), or fix
  the device's connectivity, before reporting wrong values.
- **Rule out the "login war"** (next section) if the device only drops offline
  while Home Assistant is running, or if HA and the app seem to take turns
  working.

## 2. Heat pump keeps dropping offline (the "login war")

If the heat pump **drops offline the moment Home Assistant starts polling** — and
comes back when you stop the integration — or Home Assistant and the official app
seem to take turns working, you're hitting the vendor cloud's single-session
limit, not a bug in this integration.

**Why it happens.** The Midea Dollin cloud allows only **one active login per
account**. Each login issues a fresh token and immediately revokes the previous
one, so two clients can never be signed in at the same time. This integration
stores your credentials and **re-authenticates automatically** whenever its token
is rejected — which logs the other client (your phone) out. Open the app, and it
logs Home Assistant out. The two keep evicting each other, the device appears to
flap offline, and polls come back as empty `01` / `02` echo frames.

Home Assistant *on its own* is fine: it keeps its token and only re-authenticates
when the token is rejected. The conflict only appears when the **same account** is
signed in to both Home Assistant and the official app.

**Read-only alternative — leave the phone app connected.** In the integration's
options, select **Leave the phone app connected (read-only push)**. Home Assistant
logs in once during setup or restart to mint a session-independent MQTT
certificate, then stops account polling and blocks control commands. In this mode
the climate cards show the state only (no mode buttons or setpoint control), the hot
water entity has no controls, and the opt-in C3 control entities are not offered
(if you switch from HA primary mode with that option on, they stay in the entity
list as unavailable, as when you turn the option off).
Switches and selects that HA cannot show as read-only (for example Boost and Silent
Mode) keep their state, and a change is refused with "Control is disabled in phone
app coexistence mode". After HA has loaded, sign back into the official app;
real-time status continues over MQTT.
Valid C3 status pushes refresh an end-to-end liveness watchdog (observed roughly
every 15 minutes while idle, with a 45-minute missed-cycle tolerance).
Air-to-water units (`sn8 171H120F`) don't publish status on a schedule, only
when something changes, so for them availability follows the MQTT connection
alone, and values may go a long time between updates while the unit is idle.
Use the **Last Status Update** diagnostic sensor to see the age of the DHW tank
temperature, the setpoints and the fault code. Use **Last Energy Update** for
the energy counters, **IBH Running**, **DHW Active**, **Heating Active** and **TBH Running**. These
binary sensors come only from the push frames, so they are unknown until the first
push frame arrives. After an MQTT outage of more than 60 seconds they are unknown
again until the next live push frame, because a flag can change while the link is
down.
Live compressor, flow and water temperatures need **HA is the primary client**
mode. If
Home Assistant stays running until the certificate nears its X.509 expiry, it
rotates the certificate before expiry, up to seven days early. Rotation tries the existing token first;
only a rejected token causes one credential login, which may briefly sign the phone
app out once per certificate lifetime. If renewal fails, HA keeps the still-valid
MQTT connection and retries an hour later. If the MQTT connection drops, HA marks
the entities unavailable rather than starting periodic account polling. Select
**HA is the primary client** to restore polling and control.

**Polling and push together (`sn8 171H120F` only).** In **HA is the primary
client** mode, the option **Also receive MQTT push** adds the push-only values to
the normal polling: see [section 7](#7-ha-primary-mode-with-mqtt-push-171h120f)
and the canonical reference in [COMBINED_MODE.md](COMBINED_MODE.md).
It does not stop the login war: with one shared account, the app still loses its
session at the next HA poll.

**Workaround — give Home Assistant its own account.** Use a second cloud account
for Home Assistant and share the heat pump to it, so each client gets its own
session:

1. On a **different phone or device**, create a second iLetComfort / BTRI cloud
   account with a separate email.
2. From your **primary** account (the one the heat pump is paired to), use the
   app's **share device** feature to share the heat pump with the new account.
3. Configure this integration with the **dedicated** account's credentials, and
   keep using your primary account on your own phone.

> **Important:** create the second account, and accept the share, on a *different*
> device than your primary account. Sharing to an account created on the same
> phone has been reported to fail.

## 3. Download diagnostics (preferred)

This is the easiest way to capture everything in one file.

1. Go to **Settings → Devices & Services**.
2. Click **iLetComfort Heat Pump**, then your device.
3. Open the **⋮** (three-dot) menu and choose **Download diagnostics**.
4. Attach the downloaded `.json` file to your GitHub issue.

The file is **pre-redacted** — your email and password are removed. It contains
the raw frames (as hex), the fully decoded values, your region, and version
info.

## 4. Enable debug logging (fallback / live frames)

Use this if the diagnostics download isn't available, or if a maintainer asks
for live frames over time.

**Option A — from the UI (no restart):**

1. **Settings → Devices & Services → iLetComfort Heat Pump**.
2. Click **Enable debug logging**.
3. Let it run for a couple of minutes (or reproduce the problem).
4. Click **Disable debug logging** — Home Assistant downloads a log file
   automatically. Attach it to your issue.

**Option B — via `configuration.yaml` (needs a restart):**

```yaml
logger:
  logs:
    custom_components.iletcomfort: debug
```

Restart Home Assistant, then find the relevant lines in **Settings → System →
Logs** (or in the `home-assistant.log` file). Look for lines like:

```
STATUS RAW: aa,01,...
SENSORS RAW: bb,02,...
```

Copy a few of each into your issue.

### Capturing a phone-app MQTT command

Only do this when a maintainer asks for an MQTT command capture. Select the
**Leave the phone app connected (read-only push)** operation mode, enable debug
logging with Option A above, and then make exactly one change in the official
phone app. Wait for the heat pump state to update before disabling debug
logging.

The useful line has this form:

```
MQTT unhandled scoped frame message_type='control' command_hex=aa...
```

If no such line appears, say so when attaching the log. That result is useful:
it means the phone app probably publishes commands on a different topic. The
probe listens only to your appliance's existing status topic; it never uses an
MQTT wildcard.

### Capturing push frames that the integration applies

In the read-only push mode, and in HA primary mode with **Also receive MQTT
push** on, debug logging also records every status (`0x01`) and energy (`0x04`)
frame that the integration applies:

```
MQTT push frame kind=energy retain=False command_hex=aab9c3...
```

`retain=True` means that the broker sent a stored (retained) message because
the integration subscribed, for example at start-up or after a reconnect. It is
then possibly an older message, and not a new message from the heat pump.
`retain=False` means a message that the broker forwarded when it arrived. When a maintainer
asks for push frames, attach the log lines together with the time and what the
app or the unit controller showed at that moment.

## 5. Read the ground-truth values from the app

Open the official **iLetComfort / BTRI** app and note what it shows for the
readings that are wrong in Home Assistant — water temperature, energy,
compressor on/off, and so on. **Screenshots taken at the same time as your
diagnostics/logs are ideal**, because they let the maintainer match a specific
raw frame to a specific real value.

## 6. What a good report contains

The [issue forms](https://github.com/tgenov/ha-iletcomfort/issues/new/choose)
ask for all of this — it's collected here so you know *why*:

- **Exact device brand & model** — tells us which layout you have.
- **Which entities are wrong/empty** — tells us which fields to look at.
- **Real values from the app** (screenshots) — the ground truth to map against.
- **Diagnostics file** (or `STATUS RAW:` / `SENSORS RAW:` log lines) — the raw
  bytes to map *from*.
- **Region, integration version, Home Assistant version** — context.

With the raw frames *and* the real values for your model, re-mapping a field is
usually straightforward. Without them, a report like "the water temperature is
always 0" can't be acted on. Thanks for taking the time to gather it!

## 7. HA primary mode with MQTT push (`171H120F`)

Air-to-water units with the model code `171H120F` send MQTT frames when a value
changes. In **HA is the primary client** mode you can turn on **Also receive MQTT
push** (Settings → Devices & Services → iLetComfort → Configure). HA then polls
every minute and also receives these frames. Other models do not show the
option.

**What comes from where.**

| Source | Values |
|---|---|
| Poll every minute (`0x01` status) | DHW tank temperature, setpoints, fault code, Zone-1 power |
| Push when a value changes (`0x04` energy frame) | IBH Running, DHW Active, Heating Active, TBH Running, Last Energy Update. On units that reject the `0x10` query, also the Total Energy and Total Thermal Energy counters and the outdoor temperature. The outdoor temperature also comes from push when the `0x10` frame has no outdoor value. |

**Energy counters.** HA uses one source for the energy counters in each session:
the polled `0x10` values when the unit answers that query, else the pushed
values. The source does not change during a session, so the counters never
change between two sources. HA remembers the source across a restart or a reload
and the source changes at most once, from `poll` to `push`. A remembered `push`
source is always used again, also when `0x10` answers; the replayed frame on
subscribe shows the counters at once. If the broker replays a frame older than
the last value before the restart, the total can drop a little one time (HA
statistics do not count it as a meter reset); the next live frame corrects it. If
push cannot run in a session with a remembered `push` source (push does not
start, or the MQTT broker cannot be reached), Total Energy and Total Thermal
Energy show unknown until push runs, also when the unit answers `0x10`. The
Repair card **MQTT push is not running; polling continues** shows this. HA does
not change to `0x10` then, because the source must never change from `push` to
`poll`. A remembered `poll` source waits for the `0x10` answer; if `0x10` is now rejected,
or is not asked for three polls while live frames arrive, HA uses `push` (and
keeps it on later restarts) and logs one INFO line ("The stored counter source
poll cannot deliver this session; using push"). The `0x10` and `0x04` counters
are two meters, so at this one change the total can step up or down one time. To make HA forget the source, turn **Also receive MQTT push** off and on
again. A change of the operation mode or of the unit model also clears it. A retained (replayed) MQTT frame with a lower
counter does not change the counter; a live frame always applies, so a real meter
reset still shows. A debug log shows each ignored value with `retain=True`.

**Availability.**

- Polling decides if the device is available, as without push.
- If the MQTT link is down for more than 60 seconds, only IBH Running, DHW Active,
  Heating Active, TBH Running and Last Energy Update become unavailable. Reconnects of a few seconds do not
  affect them. The energy counters and the outdoor temperature keep their last
  value.
- After an outage of more than 60 seconds, IBH Running, DHW Active, Heating Active and TBH Running show
  unknown until the next live frame. The unit sends one only when a flag changes,
  so this can take some hours. This is intentional: an old "on" value can be
  wrong.

**If push does not start.** When push cannot start, or an expired push
certificate cannot be renewed, a Repair card **MQTT push is not running; polling
continues** appears. HA tries again at most once an hour, and the card clears
when push runs or when you turn the option off. In the diagnostics file, the
`coordinator.push` block includes `requested`, `wanted`, `running`, the MQTT
link state (`mqtt_transport_connected`, `mqtt_status_fresh`),
`seconds_since_last_push`, `certificate_expires_at`, `last_start_error` (error
type and code only), `next_start_retry_at`, `retry_due`, `last_renewal_error`
and `last_renewal_failed_at`. `coordinator.energy_counter_guarded` shows the last
ignored replayed counter.

The `coordinator.merge` block shows how HA merges the poll and the push data.
It includes:

- `counter_source`: where the energy counters come from. `poll` is the polled
  `0x10` frame, `push` is the pushed `0x04` frame, and `undecided` means that
  HA has not decided yet. It is `null` before the first decision, always in
  phone app mode, and in HA primary mode without push (then only the polled
  `0x10` values can give counters).
- `counter_source_latched`: the source is fixed for this session. Only a
  latched source shows counters. HA remembers it across restarts as a
  preference (see above) until the push option, the operation mode or the unit
  model changes.
- `counter_source_final`: the `0x10` result is known (it answered, so `poll`,
  or it was rejected, so `push`), so the source cannot change.
- `undecided_polls`: the number of undecided polls in a row. After three, with
  live `0x04` frames, HA uses `push`.
- `live_energy_seen`: a live (not replayed) `0x04` frame arrived.
- `reused_subtypes`: the frames that the last poll did not ask again, for
  example `0x10`.
- `energy_flags_stale`: IBH Running, DHW Active, Heating Active and TBH Running are unknown after an outage
  of more than 60 seconds (also in phone app mode, #368). During the outage these
  push-only entities are unavailable and this value is `false`. It becomes `true` only after the
  reconnect, and stays `true` until the next live `0x04` frame.
- `push_live`: `false` only while requested push data cannot arrive (an outage
  of more than 60 seconds, or push not running). It is `true` when push is not
  requested and in phone app mode. It means "push data is not turned off", not
  "the MQTT link is up"; see `coordinator.push` for the link.
- `push_outage_exceeded`: the current outage is longer than 60 seconds.

It has no serial, token or appliance code.

**After an upgrade.** Earlier versions did not show this option. If an entry
already has it stored as on (for example from a test build), push starts after
the upgrade.

## 8. Energy history import

This section is about the **Import energy history** option. For a full user
guide, refer to [ENERGY_HISTORY.md](ENERGY_HISTORY.md).

### Repair issue: "Energy service refused the request signature"

The energy service refused the signed requests (code `3014`). Possible causes:

- The system clock of Home Assistant is wrong.
- The vendor changed the request signature.

Do these steps:

1. Make sure that the date, time and time zone of the Home Assistant host are
   correct.
2. Reload the integration entry, or restart Home Assistant.
3. If the repair issue comes back, update the integration when a new version
   is available. Open an issue and attach the diagnostics.

The import stops until Home Assistant starts again or you reload the entry.
The other entities are not affected.

### Repair issue: "Energy service refused the account region"

No energy-service host of your account region accepted the account token
(code `3114016`). A possible cause is that the region of the integration
entry is not the region of your iLetComfort account.

Do these steps:

1. Find the region of your iLetComfort account (United States or Europe).
2. If the region of the entry is wrong, remove the entry. Add the integration
   again with the correct region.
3. Open **Configure** and turn on **Import energy history** again. The new
   entry does not keep the options of the old entry.

If the region is correct, open an issue and attach the diagnostics.

The import stops until Home Assistant starts again or you reload the entry.
The other entities are not affected.

### The import stops with `14005`

Code `14005` means that the cloud replaced the account token. A second login
with the same account (the phone app, a script, or a second Home Assistant)
causes this. In the **HA is the primary client** mode, the integration logs in
again at most one time per run, and the next hourly run continues. In the
phone app coexistence mode, the integration does not log in again: the import
continues at the next restart or reload. Refer to
[the "login war"](#2-heat-pump-keeps-dropping-offline-the-login-war).

### Check the energy history sensors

First look at the **Energy history status** sensor on the heat pump device
(refer to [See the state of the import](ENERGY_HISTORY.md#see-the-state-of-the-import)).
Its state and its `last_error_kind`, `last_error_code` and `reason` attributes
answer most questions. **Energy history last success** shows when the last good
run ended. For more detail, read the diagnostics.

### Read the `energy_history` diagnostics

Download diagnostics (see [section 3](#3-download-diagnostics-preferred)).
The `energy_history` block contains no energy values, no serial and no token.

| Field | Meaning |
|---|---|
| `enabled` | The option **Import energy history** is on. |
| `available` | The import can run for the region of the entry. |
| `time_rule` | The rule that the integration uses for the vendor's hour labels. `null` means that the import is not available yet. |
| `time_zone` | The vendor's time zone that the integration uses for the hour labels. |
| `lookback_days` | The number of days that each hourly run reads again (3). |
| `state` | `not_running`: the option is off or not available. `running`: a run is active. `idle`: no run is active. `stopped`: a repair issue stopped the import. |
| `stopped` | `true` after code `3014` or `3114016`. Reload the entry after you correct the cause. |
| `reason` | The last reason why a run did not import. See the next table. The value can stay from an earlier run. Read it together with `last_error` and `last_success`. |
| `host` | The energy-service host that answered last. |
| `last_sync` / `last_success` | The end of the last run, and of the last run without an error. |
| `last_backfill_day` | The last day that the first import completed. In the **HA is the primary client** mode, a day about 3 days before today means that the first import is complete. In the phone app coexistence mode, the day does not move after the run at the start. |
| `failed_backfill_day` | A day that failed, and the number of runs in which it failed. |
| `last_error` | `kind` and `code` of the last error. `null` after a run without an error. |
| `counts.skipped_days` | Days that failed in 3 runs one after the other. The import skipped them. This count stays after a restart. |
| `counts.requests`, `days`, `rows_written`, `statistics` | Counts since the integration entry was loaded. |
| `counts.parse_issues` | Data that the integration did not use, by type. `no_data` means that the cloud sent no data for a day. |

Values of `reason`:

| Value | Meaning and action |
|---|---|
| `duplicate_appliance` | Another entry for the same heat pump imports the history. Use that entry. |
| `recorder_not_loaded` | The recorder integration is not loaded. The import needs it. |
| `no_serial` | The cloud did not send the serial of the unit. In the **HA is the primary client** mode, the integration tries again at the next run. In the phone app coexistence mode, there is no next run: reload the entry. |
| `no_start_date` | The cloud has no energy history for this unit. This is not an error. |
| `start_date_unparsable` | The first day of the history has an unknown format. Open an issue and attach the diagnostics. |

Values of `last_error.kind`:

| Value | Meaning |
|---|---|
| `signature`, `region` | Code `3014` or `3114016`. The import stopped. See the repair issues above. |
| `auth` | The cloud refused the token (for example `14005`), or the login failed. |
| `token_missing` | The request had no token (code `3010`). |
| `api`, `response`, `transport` | An error of the energy service or of the network. The next run tries again. |
| `recorder`, `recorder_timeout` | The recorder did not store the rows. The next run tries again. |
| `plan`, `unexpected` | An error in the integration. Open an issue and attach the diagnostics and the log. |

A request is tried again two times (after 5 and 15 seconds) after a network
error or a server error. If the energy service gives an error for a day, the
first import stops for that run. The hourly update still runs. The next run
tries the day again. If the energy service gives an error for the same day in
3 runs one after the other, the import skips the day and adds it to
`skipped_days`. Login errors and recorder errors do not count toward these
3 runs. A recorder error stops the full run, also the hourly update. To import a skipped day later, use the
`iletcomfort.import_energy_history` action.

### Energy history: the hours look shifted

The cloud labels each hour in the vendor's time zone, and the integration
converts the labels with this time zone (`time_zone` in the diagnostics). Home
Assistant shows the hours in the time zone of your Home Assistant. If the two
time zones are different, the same energy shows at a different hour in Home
Assistant than in the app. The daily totals can then also be different,
because the two time zones start the day at a different time. The total energy
is the same.

The days of the first import and of the `iletcomfort.import_energy_history`
action are days in the vendor's time zone. "Today" is also today in that time
zone.

### Late changes

Each hourly run reads today and the 2 days before it again, and replaces the
stored hours that changed. The cloud can change a value in an older day. To
import such a day again, use the `iletcomfort.import_energy_history` action.

An import can undo a sum adjustment (**Developer tools → Statistics**) that
starts in the imported days or at the first hour after them. The hourly update
imports the last 3 days.

## Unrecognized status mode when controlling a device

If a control action reports `Unrecognized status mode`, the integration could
not interpret the device's current mode and did not send a control command.
An unfamiliar model layout can otherwise cause an unrelated setting, such as
Boost, to change power or temperature. Readings may also be incorrect until
the model's layout is supported.

Download diagnostics and include the `appliance` metadata, raw frames, and the
corresponding values from the official app in your issue. Missing appliance
metadata is retried during polling; after a temporary cloud failure, wait for
another update and download diagnostics again. Do not change controls solely
to collect these diagnostics.

If the message says `Cannot preserve Auto mode`, a setpoint or feature change
could not preserve Auto with the known command encoding. An explicit change
to a supported operating mode remains possible.

---

## Remote diagnostic probes (`iletcomfort.capture_probe`)

If a maintainer asks for a page probe, a subtype sweep, an energy outdoor-temperature
profile, or paired running/idle snapshots, you do **not** need to install Python or
disable Home Assistant. You can run everything remotely from **Settings → Tools → Actions**
(called **Developer Tools → Actions** on older Home Assistant versions) using
**`iletcomfort.capture_probe`**:

1. Open **Settings → Tools → Actions** and select **`iletcomfort.capture_probe`**.
2. Pick your **Heat pump** entry (`config_entry_id`) and the requested **Probe mode**:
   - `snapshot` — captures the current state and raw frames into slot `a` or `b`
     (with an optional `label`, e.g. `compressor running` and `compressor idle`),
     so you can pair two states remotely (for example with an HA power meter or an
     iLetComfort app screenshot) in a single diagnostics download.
   - `pages` — sends read-only page queries (`0x2010`, `0x2F10`, `0x2F12`, `0x2F17`)
     using the active cloud session.
   - `subtypes` — sends read-only C3 subtype queries (`0x01`, `0x02`, `0x05`, `0x07`,
     `0x0A`, `0x10`).
   - `energy_temp_profile` — fetches 1–14 consecutive days of hourly outdoor
     temperatures starting at `day` (outdoor temperatures only, never energy values)
     to help settle vendor time-zone / DST questions.
   - `energy_schema` — probes all configured energy-service hosts for your region
     (e.g. both EU hosts) for `day` (defaults to yesterday) and returns only a
     privacy-safe structural summary (keys, list lengths, types, units, and masked
     date formats — never energy values, serials, or tokens). Use this to diagnose
     missing or changed cloud energy history without running CLI scripts.
3. Click **Perform Action**. All captures are serial-redacted automatically and kept
   in memory until restart/reload.
4. Go to **Settings → Devices & Services → iLetComfort → ⋮ → Download diagnostics**
   and attach the downloaded JSON (your captures appear under `probe_captures`).

> **Note for phone app coexistence mode:** Only `snapshot` is allowed in phone app
> mode; cloud-query modes (`pages`, `subtypes`, `energy_temp_profile`, `energy_schema`) are blocked so
> Home Assistant never disturbs the mobile app session.

---

## Local Modbus option when `171H120F` cloud queries reject `0x10`

Some 25-byte `171H120F` air-to-water controllers return a placeholder `0x02` frame
and reject optional `0x10` / `0x0A` cloud queries with `code=1214`. On those units:

- Enabling **Also receive MQTT push** in **HA is the primary client** mode still
  gives live outdoor temperature (`T4`), ODU voltage, heating/DHW/IBH active flags,
  and cumulative electrical/thermal energy counters via unsolicited `0x04` push frames.
- If you also want local water inlet/outlet, compressor frequency, pressure, or flow
  registers that the Dollin cloud does not expose for your controller, many Midea
  M-Thermal split wired controllers (`171H120F` family) provide a local **RS-485
  Modbus RTU** bus on the wired controller's `H1`/`H2` terminals (typically 9600 8N1)
  that can be read with Home Assistant's built-in Modbus integration or ESPHome.
  Always check your exact wired-controller manual and isolate mains power before
  connecting any RS-485 adapter (do not guess from terminal labels on the main PCB).
