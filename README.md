# iLetComfort Heat Pump Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![Validate](https://github.com/tgenov/ha-iletcomfort/actions/workflows/validate.yml/badge.svg)](https://github.com/tgenov/ha-iletcomfort/actions/workflows/validate.yml)
[![Tests](https://github.com/tgenov/ha-iletcomfort/actions/workflows/tests.yml/badge.svg)](https://github.com/tgenov/ha-iletcomfort/actions/workflows/tests.yml)
[![GitHub Release](https://img.shields.io/github/v/release/tgenov/ha-iletcomfort)](https://github.com/tgenov/ha-iletcomfort/releases)

A custom Home Assistant integration for iLetComfort (ITS / BTRI) heat pumps using the Midea Dollin cloud API.

## What this integration is

This integration **emulates the iLetComfort app**: it talks to the iLetComfort (Midea **Dollin**) cloud using the same protocol the app does. If your heat pump works in the **iLetComfort / BTRI app**, it's the right target for this integration.

Some heat pumps can *also* be controlled by other vendor apps — for example **SMARTHOME** (the Midea **MSmartHome** cloud). Those apps use a **different cloud protocol**, even though the heat pump itself may speak the same protocol underneath. This integration does **not** emulate those other clouds. If your device works *only* in a Midea/MSmartHome-style app and not in iLetComfort, a Midea-focused integration such as [midea_ac_lan](https://github.com/georgezhao2010/midea_ac_lan) or [midea-local](https://github.com/midea-lan/midea-local) is the better fit.

## Supported models

The integration selects the right protocol dialect automatically from your unit's 8-character model code (`sn8`). See **[docs/MODELS.md](docs/MODELS.md)** for full entity tables, opt-in controls, push behavior, and per-model caveats.

| `sn8` | Controller / family | Read | Control | Details |
|---|---|---|---|---|
| `171H120F` | KJRH-120F (ATW — Rotenso, Hyundai, Galmet, Kanion, Kaisai, Airwell, Nordis, Kosner, Inventor, Italtherm) | Full telemetry + optional MQTT push | Opt-in C3 control (Zone 1/2, DHW, Fast DHW, curves, Silent, ECO) | [KJRH-120F guide](docs/MODELS.md#171h120f-kjrh-120f-air-to-water-units) |
| `17100003` | KJRH-120L (Solius, Keramys) | Status & sensors | Zone 1, DHW, Mode, Weather Curve, Fast DHW, TBH, Silent | [KJRH-120L guide](docs/MODELS.md#17100003-kjrh-120l-controller) |
| `17100007` | KJRH-120L2 (Kaisai KHC-12RY3-B) | Page telemetry (`0x2010`/`0x2F10`/`0x2F12`) | Zone 1 power & target temperature | [KJRH-120L2 guide](docs/MODELS.md#17100007-kjrh-120l2-controller) |
| `17186T3A` | KJR-86T3 (Aquapura DHW variant) | Table telemetry (`500`/`900`/`1000`) | DHW setpoint & Silent Mode | [KJR-86T3 guide](docs/MODELS.md#17186t3a-kjr-86t3-dhw-controller) |
| `171000AU` / other | Standard ITS / Aquapura | Standard `0xC3` status & sensors | Climate, Boost & Silent Mode | [Standard guide](docs/MODELS.md#standard-its--aquapura-units) |

## Installation

### HACS (Recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=tgenov&repository=ha-iletcomfort&category=integration)

1. Click the button above, or open Home Assistant and go to **HACS** > **Integrations** > three-dot menu > **Custom repositories** and add `https://github.com/tgenov/ha-iletcomfort` with category **Integration**.
2. Search for "iLetComfort Heat Pump" in HACS and install it.
3. Restart Home Assistant.

### Manual

1. Download `iletcomfort.zip` from the latest [release](https://github.com/tgenov/ha-iletcomfort/releases).
2. Unzip it into a new folder `config/custom_components/iletcomfort/` in your Home Assistant configuration.
3. Restart Home Assistant.

### Help us see which versions are in use

The integration sends no telemetry. To help us see how many installations use
each version, turn on analytics in Home Assistant: go to **Settings → System →
Analytics**, turn on **Basic analytics**, and then turn on **Usage analytics**.
Home Assistant then sends the names and versions of your custom integrations,
without personal data. Only aggregated totals are published, at
[Home Assistant analytics](https://analytics.home-assistant.io/).

## Configuration

1. Go to **Settings** > **Devices & Services** > **Add Integration**.
2. Search for **iLetComfort Heat Pump**.
3. Enter your iLetComfort account email, password, and **Region** (**United States** or **Europe**).
4. Select your discovered heat pump appliance.

## Using alongside the official app

The vendor cloud allows only **one active login per account**, so Home Assistant and
the official iLetComfort / BTRI app signed in to the *same* account will keep logging
each other out — the heat pump appears to flap offline.

You have two options:

* **Recommended (full polling & control):** Give Home Assistant its own account and share the device to it — see [the "login war" walkthrough](docs/TROUBLESHOOTING.md#2-heat-pump-keeps-dropping-offline-the-login-war).
* **Read-only push coexistence:** In the integration's **Configure** dialog, select **Leave the phone app connected (read-only push)**. Home Assistant logs in once during setup/restart to mint a session-independent MQTT certificate (and rotates it before X.509 expiry), then stops polling and disables controls so the mobile app stays signed in.

## Showing water temperatures on a dashboard

Home Assistant's built-in thermostat card shows the climate entity's current
and target temperature, but it does not render additional sensor readings in
the card itself. Place the water inlet, water outlet, and outdoor ambient
sensors directly below the thermostat using core cards (no custom card needed):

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

If a model does not provide a trustworthy reading, its sensor appears as
unknown/unavailable rather than displaying a guessed value.

## Energy history import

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
[Energy history import](docs/TROUBLESHOOTING.md#8-energy-history-import).

## Troubleshooting & reporting issues

If a sensor reads `0`/empty, the integration errors, or something else
misbehaves, please read the **[Troubleshooting guide](docs/TROUBLESHOOTING.md)**
first. It explains how to:

* Download a redacted **diagnostics** file (**Settings → Devices & Services → iLetComfort → ⋮ → Download diagnostics**),
* Run remote read-only diagnostic probes (`iletcomfort.capture_probe` under **Settings → Tools → Actions**) without installing CLI scripts, and
* Enable **debug logging**.

When you're ready, open an issue via the
[issue forms](https://github.com/tgenov/ha-iletcomfort/issues/new/choose). Empty
or wrong sensor values are almost always a per-model data-layout difference, so
reports must include your **exact device model**, the **real values from the
official app**, and the **diagnostics file**.

## Contributing

This project uses [Conventional Commits](https://www.conventionalcommits.org/) and `release-please` to drive versioning, changelogs, and HACS releases. PR titles must follow the format (e.g. `feat: ...`, `fix: ...`) — see [CONTRIBUTING.md](CONTRIBUTING.md).
