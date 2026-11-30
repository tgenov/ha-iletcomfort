# iLetComfort Heat Pump Integration for Home Assistant

A custom Home Assistant integration for iLetComfort (ITS) heat pumps using the Midea Dollin cloud API.

## What this integration is

This integration **emulates the iLetComfort app**: it talks to the iLetComfort (Midea **Dollin**) cloud using the same protocol the app does. If your heat pump works in the **iLetComfort / BTRI app**, it's the right target for this integration.

Some heat pumps can *also* be controlled by other vendor apps — for example **SMARTHOME** (the Midea **MSmartHome** cloud). Those apps use a **different cloud protocol**, even though the heat pump itself may speak the same protocol underneath. This integration does **not** emulate those other clouds. If your device works *only* in a Midea/MSmartHome-style app and not in iLetComfort, a Midea-focused integration such as [midea_ac_lan](https://github.com/georgezhao2010/midea_ac_lan) or [midea-local](https://github.com/midea-lan/midea-local) is the better fit.

## Installation

### HACS (Recommended)

1. Open Home Assistant and go to **HACS** > **Integrations**.
2. Click the three-dot menu in the top right and select **Custom repositories**.
3. Add `https://github.com/tgenov/ha-iletcomfort` with category **Integration**.
4. Click **Add**, then search for "iLetComfort Heat Pump" in HACS and install it.
5. Restart Home Assistant.

### Manual

1. Download or clone this repository.
2. Copy the `custom_components/iletcomfort` folder into your Home Assistant `config/custom_components/` directory.
3. Restart Home Assistant.

## Configuration

1. Go to **Settings** > **Devices & Services** > **Add Integration**.
2. Search for "iLetComfort Heat Pump".
3. Enter your iLetComfort account email and password.
4. The integration will automatically discover your heat pump appliance.

## Using alongside the official app

The vendor cloud allows only **one active login per account**, so Home Assistant and
the official iLetComfort / BTRI app signed in to the *same* account will keep logging
each other out — the heat pump appears to flap offline. Give Home Assistant its own
account and share the device to it; see
[Heat pump keeps dropping offline (the "login war")](docs/TROUBLESHOOTING.md#2-heat-pump-keeps-dropping-offline-the-login-war)
for the full walkthrough.

Alternatively, the integration options offer **Leave the phone app connected
(read-only push)**. In this mode Home Assistant receives real-time status over a
session-independent MQTT certificate, stops periodic account polling, and blocks
control commands. Setup and each Home Assistant restart still require one account
login to mint a fresh certificate; after HA has loaded, sign back into the phone app.
For a long-running HA process, the integration reads the certificate's X.509 expiry
and rotates it before expiry (up to seven days early). It first tries the existing token and logs in
only if the cloud rejects that token, which may briefly sign the phone app out once
per certificate lifetime. If MQTT disconnects, HA marks the entities unavailable
instead of taking over the account session. Valid C3 status pushes also refresh
an end-to-end device liveness watchdog; the observed idle cadence is about 15
minutes, with a 45-minute tolerance for missed cycles. Air-to-water units
(`sn8 171H120F`) publish status only on change, so for them availability follows
the MQTT connection alone. Use **HA is the primary
client** (the default) when Home Assistant must control the heat pump.

## Showing water temperatures on a dashboard

Home Assistant's built-in thermostat card shows the climate entity's current
and target temperature, but it does not render additional sensor readings in
the card itself. The integration exposes water inlet, water outlet, and outdoor
ambient as normal temperature sensors so they can be placed directly below the
thermostat with Home Assistant core cards — no custom card is required.

In a dashboard, add a **Manual card**, replace the entity IDs with the ones
shown on your device page, and paste:

```yaml
type: vertical-stack
cards:
  - type: thermostat
    entity: climate.your_heat_pump
  - type: grid
    columns: 3
    square: false
    cards:
      - type: tile
        entity: sensor.your_heat_pump_water_inlet_temperature
        name: Water inlet
      - type: tile
        entity: sensor.your_heat_pump_water_outlet_temperature
        name: Water outlet
      - type: tile
        entity: sensor.your_heat_pump_outdoor_ambient_temperature
        name: Outdoor ambient
```

This uses only core dashboard cards and therefore works in the web and mobile
apps. If a model does not provide a trustworthy reading, its sensor appears as
unavailable rather than displaying a guessed value.

## Energy history import

<!-- REMOVE when LABEL_TIME_RULE is set (#281) -->
> **Note:** The option **Import energy history** is not shown in this release.
> It appears in a later release, when the time zone of the vendor data is
> confirmed (#281). Until then, the `iletcomfort.import_energy_history` action
> refuses all requests.

The iLetComfort app shows an hourly energy history for each heat pump. The
integration can import this history from the iLetComfort cloud into the Home
Assistant long-term statistics. You can then use it in the Energy dashboard and
in statistics graphs.

**Requirements:**

- Home Assistant 2025.11.0 or later.
- The recorder integration (it is on by default).
- An account in the **United States** or **Europe** region.

### What the import creates

The import creates up to 11 statistics for each heat pump. All values are in
kWh. The integration creates a statistic only when the cloud sends data for
it.

| Energy | Categories |
|---|---|
| Electricity used | `all`, `heat`, `dhw`, `cool`, `ibh`, `tbh`, `others` |
| Thermal energy produced | `all`, `heat`, `dhw`, `cool` |

`ibh` is the backup heater, `tbh` is the tank heater, and `dhw` is hot water.
`all` is the total.

The statistic ID has this format:

```
iletcomfort:<appliance code>_<electricity|thermal>_<category>
```

The appliance code is in lower case. Each other character than `a-z` and
`0-9` becomes `_`. For example: `iletcomfort:<appliance code>_electricity_all`
and `iletcomfort:<appliance code>_thermal_heat`.

The statistic name has the format
`<entry title> <electricity|thermal energy> <category name>`. The category
names are total, heating, hot water, cooling, backup heater, tank heater and
other. For example: "iLetComfort (Heat pump) electricity heating". The
statistic name can change, but the statistic ID does not change. To find your IDs, go to **Developer tools → Statistics** and search for
`iletcomfort:`.

The import does not change the existing energy sensors of the integration.

### Turn on the import

1. Go to **Settings → Devices & Services → iLetComfort Heat Pump**.
2. Click **Configure**.
3. Turn on **Import energy history**. The option is off by default.
4. Click **Submit**. The integration loads again and starts the import.

### Add the statistics to the Energy dashboard

These steps are written for Home Assistant 2025.11.

1. Go to **Settings → Dashboards → Energy**.
2. In **Individual devices**, add a device.
3. Select the statistic that ends in `_electricity_all`.
4. Save.

Do not add `_electricity_all` together with the category statistics
(`_electricity_heat`, `_electricity_dhw`, …). The total already includes the
categories, so the device breakdown shows the energy two times. For the same
reason, do not add the imported total and an energy sensor of the same heat
pump.

The Energy dashboard has no place for thermal energy. To show the thermal
energy or the categories, use a **Statistics graph** card. Select the
statistics, set **Chart type** to bar and **Stat types** to change.

### How the import works

**First import (backfill).** The integration asks the cloud for the first day
of the history. Then it reads one day per request, oldest day first, with
2 seconds between two requests. One year of history takes at least about
12 minutes. The import starts at most 3660 days (about 10 years) before today.
After each day is in the database, the integration records the day. After a
restart, the import continues with the next day.

**Hourly update.** In the **HA is the primary client** mode, the integration
reads today and the 2 days before it again every hour. It writes only hours
that are complete. If the cloud changes a value in these 3 days, the
integration replaces the stored hour. For a change in an older day, use the
`iletcomfort.import_energy_history` action (see below).

An import of the same hours again replaces the stored hours. It does not make
duplicate hours, and the sum does not go down.

**Days and hours.** The cloud labels the hours in the vendor's time zone. The
days of the import and of the action are days in this time zone. Refer to
[Energy history: the hours look shifted](docs/TROUBLESHOOTING.md#energy-history-the-hours-look-shifted).

### Which heat pumps are supported

- **Regions:** United States (`us.ibuildinghvac.com`) and Europe
  (`eu.ibuildinghvac.com`, then `hbtapp-prod.mideaibp.com`). The option is
  not shown when the region has no energy service.
- **Units without statistics:** some units have no energy history in the
  cloud. For these units, the import creates no statistics and shows no
  error.
- **Two entries for one heat pump:** if two integration entries (for example
  two accounts) are for the same heat pump, only the first entry with the
  option on imports. The other entry does nothing, and diagnostics show
  `duplicate_appliance`.

### Phone app coexistence mode

In the **Leave the phone app connected (read-only push)** mode, the
integration uses the account only during the setup login. The import then
runs one time, in the background, after Home Assistant loads the integration.
There is no hourly update, and the `iletcomfort.import_energy_history` action
is refused. The statistics update only when Home Assistant starts again or
you reload the integration.

The import uses the token of that one login. If you sign in to the phone app
again before the import is complete, the cloud replaces the token. The energy
service then answers `14005`, and the import stops. The integration does not
log in again. The import continues at the next restart or reload, and each
restart or reload signs the phone app out one time.

To see that the import of this start is complete, download diagnostics. Look
for `state: idle`, `last_error: null` and a value in `last_success`.

> **Login war:** the cloud allows one login per account. A second login with
> the same account (the phone app, a script, or a second Home Assistant)
> replaces the token. The energy service then answers `14005`. In the **HA is
> the primary client** mode, the integration then logs in again, at most one
> time per run. This login signs the phone app out. Do not use the phone app
> with the same account during the first import. As an alternative, give Home
> Assistant its own account.
> Refer to [the "login war"](docs/TROUBLESHOOTING.md#2-heat-pump-keeps-dropping-offline-the-login-war).

### Import a date range again

The action `iletcomfort.import_energy_history` reads a date range from the
cloud again and replaces the stored hours. Use it if the cloud changed values
in a day that is older than 3 days.

| Field | Description |
|---|---|
| `config_entry_id` | The iLetComfort integration entry (Heat pump). |
| `start` | The first day to import. |
| `end` | The last day to import. |

Example (**Developer tools → Actions**, YAML mode):

```yaml
action: iletcomfort.import_energy_history
data:
  config_entry_id: <your entry ID>
  start: "2026-06-01"
  end: "2026-06-30"
```

The integration refuses the action when:

- the integration entry is not loaded;
- the integration entry did not start the import yet (try again when the entry is loaded);
- the start date is after the end date;
- the end date is today or later (the hourly update covers today and the
  2 days before it);
- the range has more than 366 days;
- the start date is before the first day of the history in the cloud;
- the option **Import energy history** is off;
- the integration is in the phone app coexistence mode;
- another entry for the same heat pump imports the history;
- the import stopped after an error of the energy service (refer to the repair
  issue).

The first call after a start can read the first day of the history from the
cloud. If this request fails, the action shows "Could not read the first day
of the energy history from the cloud". After code `3014` or `3114016`, this
also stops the import.

The action checks the dates, then starts the import in the background. The import
reads one day every 2 seconds. A range of 366 days takes at least about 12 minutes. If
an import is running, the new import starts after it. The action does
not show errors that occur later. To see them, look at the log and at the
`energy_history` block in the diagnostics.

### See the state of the import

When the import is on, the heat pump device has two diagnostic sensors.

**Energy history status** shows the state of the import:

| State | Meaning |
|---|---|
| Idle | The import waits for the next run. |
| Running | The import reads the last 3 days again. |
| Importing old days | The first import of the history (the backfill) is in progress. |
| Error | The last run failed. The next run tries again. |
| Stopped | The energy service refused the requests: code `3014` (signature), or `3114016` on all hosts (region). A repair issue tells you this. The import stops until you restart Home Assistant or reload the integration entry. |
| Not running | The import cannot run. The `reason` attribute tells you why: `recorder_not_loaded` (the recorder is not loaded) or `no_serial` (the cloud did not send the serial of the unit). |

The attributes of this sensor are:

| Attribute | Meaning |
|---|---|
| Last imported old day (`last_backfill_day`) | The last old day that the import completed. |
| Skipped days (`skipped_days`) | The number of old days that failed 3 times and were skipped. |
| Last error type, Last error code (`last_error_kind`, `last_error_code`) | The type and the code of the last error. |
| Reason (`reason`) | Why the import does not run, or why it skipped the old days (`no_start_date`, `start_date_unparsable`). |
| Host (`host`) | The energy server that answered. |
| Schedule (`schedule`) | Every hour (HA primary mode) or At setup only (phone app coexistence mode). |

The history keeps only the state of this sensor, not its attributes, because
the attributes change after each imported day. The sensor never shows energy
values, the serial number or the token.

**Energy history last success** shows the time of the last run without an
error. It is unknown after each restart until the first good run, because
Home Assistant does not keep this time.

If you added the same heat pump with two accounts, only the entry that does the
import (the first entry with the option on) gets these sensors.

### Turn off the import

1. Go to **Settings → Devices & Services → iLetComfort Heat Pump**.
2. Click **Configure**.
3. Turn off **Import energy history**.

The stored statistics stay. The integration forgets the import progress. The two
energy history sensors become unavailable. Home Assistant keeps them so that your
settings stay; you can delete them by hand. If you turn on the
option again, the integration imports the full history again and replaces the
stored hours.

For problems with the import, refer to
[Energy history import](docs/TROUBLESHOOTING.md#7-energy-history-import).

## `171H120F` units (KJRH-120F controller, e.g. Rotenso Aquami)

Units whose diagnostics show `sn8` **`171H120F`** report the standard Midea C3
status layout. They get a read-only **Hot Water** entity, and the **Heat Pump**
climate shows Zone-1 Heat/Off. The climate attributes `zone1_water_target` and
`room_target` show both setpoint fields the unit reports; please mention which
one matches the official app when you report an issue (#124).

**Control (experimental, opt-in).** Standard Midea C3 commands were validated
on a Rotenso Aquami (EU account) and extended for room-temperature control and
Silent Level 1/2. To use them, open the integration's **Configure** dialog and
enable *Enable standard Midea C3 control* — only if the displayed setpoint
(`zone1_water_target` in water mode, or `room_target` in room mode) matches the
official app. Then:

| Entity | What it does |
|---|---|
| **Heat Pump** (climate) | Zone-1 Heat/Off and water or room (0.5 °C) setpoint (limits come from the unit) |
| **Zone 2** (climate) | Zone-2 Heat/Off and water setpoint (added automatically on dual-zone units) |
| **Hot Water** (water heater) | DHW on/off and target temperature (when supported by the unit) |
| **Fast DHW** (switch) | Fast DHW boost on/off (when supported by the unit) |
| **Weather Curve** / **Zone 2 Weather Curve** (switches) | Zone-1 (and Zone-2 on dual-zone units) weather-compensation curve on/off |
| **Silent Mode** (select / switch) | Off, Level 1, or Level 2 (Super Silent) via `select.*_silent_mode`, or on/off via `switch.*_silent_mode`; the unit's own schedules are kept |
| **ECO Mode** (switch) | On/off (reads live `0x07` ECO state when supported); the unit's own schedules are kept |

> **Note:** Do not use `switch.*_boost` on `171H120F` units — it uses the
> legacy 62-byte ITS command format (use **Fast DHW** instead).

Every command re-reads the current status first and changes only the
requested field; commands are sent one at a time. Not supported: switching
the operating mode, and cooling writes (a unit in Cool mode is shown as Cool,
but Heat and setpoint changes are refused). Control requires the **HA is the
primary client** operation mode.

## Troubleshooting & reporting issues

If a sensor reads `0`/empty, the integration errors, or something else
misbehaves, please read the [Troubleshooting guide](docs/TROUBLESHOOTING.md)
first. It explains how to download a redacted **diagnostics** file and enable
**debug logging** — the data needed to act on most reports.

When you're ready, open an issue via the
[issue forms](https://github.com/tgenov/ha-iletcomfort/issues/new/choose); they
prompt for exactly what's required. Empty/wrong sensor values are almost always
a per-model data-layout difference, so reports must include your **exact device
model**, the **real values from the official app**, and the **diagnostics file**.

## Contributing

This project uses [Conventional Commits](https://www.conventionalcommits.org/) and `release-please` to drive versioning, changelogs, and HACS releases. PR titles must follow the format (e.g. `feat: ...`, `fix: ...`) — see [CONTRIBUTING.md](CONTRIBUTING.md).
