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
Live compressor, flow and water temperatures need **HA is the primary client**
mode. If
Home Assistant stays running until the certificate nears its X.509 expiry, it
rotates the certificate before expiry, up to seven days early. Rotation tries the existing token first;
only a rejected token causes one credential login, which may briefly sign the phone
app out once per certificate lifetime. If renewal fails, HA keeps the still-valid
MQTT connection and retries an hour later. If the MQTT connection drops, HA marks
the entities unavailable rather than starting periodic account polling. Select
**HA is the primary client** to restore polling and control.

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

In the read-only push mode, debug logging also records every status (`0x01`)
and energy (`0x04`) frame that the integration applies:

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

## 7. Energy history import

<!-- REMOVE when LABEL_TIME_RULE is set (#281) -->
> **Note:** The option **Import energy history** is not shown in this release.
> It appears in a later release, when the time zone of the vendor data is
> confirmed (#281).

This section is about the **Import energy history** option. For a description
of the import, refer to the
[README](../README.md#energy-history-import).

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
(refer to [See the state of the import](../README.md#see-the-state-of-the-import)).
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
