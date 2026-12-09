# iLetComfort Heat Pump Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![Validate](https://github.com/tgenov/ha-iletcomfort/actions/workflows/validate.yml/badge.svg)](https://github.com/tgenov/ha-iletcomfort/actions/workflows/validate.yml)
[![Tests](https://github.com/tgenov/ha-iletcomfort/actions/workflows/tests.yml/badge.svg)](https://github.com/tgenov/ha-iletcomfort/actions/workflows/tests.yml)
[![GitHub Release](https://img.shields.io/github/v/release/tgenov/ha-iletcomfort)](https://github.com/tgenov/ha-iletcomfort/releases)
[![Buy me a beer](https://img.shields.io/badge/Buy%20me%20a%20beer-Revolut-0075EB?logo=revolut&logoColor=white)](https://checkout.revolut.com/pay/d589f671-3191-407d-af5c-bdd38066490f)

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

The integration can import hourly electricity and thermal energy history from
the iLetComfort cloud into Home Assistant long-term statistics (`iletcomfort:*`)
for the Energy dashboard and statistics graphs (requires Home Assistant
2025.11.0+, US or Europe region). Enable **Import energy history** in the
integration's **Configure** dialog.

See **[docs/ENERGY_HISTORY.md](docs/ENERGY_HISTORY.md)** for full setup steps,
statistic IDs, backfill/hourly behavior, the `iletcomfort.import_energy_history`
action, and diagnostic sensors.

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

This project uses [Conventional Commits](https://www.conventionalcommits.org/) and `release-please` to drive versioning, changelogs, and HACS releases. PR titles must follow the format (e.g. `feat: ...`, `fix: ...`) — see [CONTRIBUTING.md](CONTRIBUTING.md) and the worked dialect guide in [docs/ADDING_A_DIALECT.md](docs/ADDING_A_DIALECT.md).

## Support

If this integration saves you time or keeps your heat pump humming nicely in Home Assistant, feel free to [buy me a beer via Revolut](https://checkout.revolut.com/pay/d589f671-3191-407d-af5c-bdd38066490f). Completely optional — bug reports, diagnostics captures, and PRs are just as appreciated!
