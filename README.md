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

**Push-only entities.** `171H120F` units send an energy frame (`0x04`) over
MQTT when the operation changes. The integration receives it in **Leave the
phone app connected** mode, and in **HA is the primary client** mode when
**Also receive MQTT push** is on (see below). It reads these flags from it:

| Entity | What it shows |
|---|---|
| **IBH Running** (binary sensor) | The backup heater is on. Unknown until the first energy frame arrives. In HA primary mode without push it stays unknown, because only the push frame carries it. |
| **DHW Active** (binary sensor) | The unit heats the hot water tank now (for example during disinfection). This is the operation, not the DHW on/off setting. Unknown until the first energy frame arrives. Exists only when push is on. |
| **Heating Active** (diagnostic binary sensor) | The unit is in heating operation now. On one unit (#129) it came on a few minutes after Zone-1 power, together with the rise in power use, and went off with Zone-1 power. It is not proven to be the compressor, so it does not change **Compressor Running** or the climate entity. Unknown until the first energy frame arrives. Exists only when push is on. |
| **Last Energy Update** (diagnostic) | When the last energy frame arrived. Exists only when push is on. |

After an MQTT outage of more than 60 seconds, in both modes, **IBH Running**,
**DHW Active** and **Heating Active** show unknown until the next live energy
frame. A flag can change while the link is down, and an old "on" would be wrong.

**Fault codes.** **Error Code** and **Error** show the fault code from the
status frame (for example `69` = panel `E8`, water flow fault). In phone app
mode the value changes only when a status frame arrives. On one unit (#129) a
status frame arrived when an E8 fault started and another when it cleared. This
was seen only once, and the official app was opened near that time, so it is
not known if every unit sends a frame for each fault. Some faults, such as E8,
clear without help after about 5 minutes, so the fault can show for a short
time only. Limit: when the unit is in **Auto** mode, the status frame does not
match the decoded layout, and the error code shows `0`.
On KJRH-120L, KJR-86T3 and KJRH-120L2 controllers, no fault field is known
yet, so **Error Code** and **Error** show unknown (#319).

**How old is a value?** The **Last Status Update** diagnostic sensor (all
models) shows when the last status frame arrived. Its `source` attribute is
`poll` or `push`. The DHW tank temperature, the setpoints and the fault code
come from this frame. In phone app mode a `171H120F` unit sends it only now
and then, so these values can be some hours old.

### Polling and push together (HA primary mode)

On `171H120F` units, **HA is the primary client** mode has the option **Also
receive MQTT push** (Settings → Devices & Services → iLetComfort → Configure).
It is off by default. When it is on, HA polls the unit every minute as before
and also listens for the MQTT frames that the unit sends when a value changes.
Control does not change.

| Source | What it gives |
|---|---|
| Poll, every minute (`0x01`) | DHW tank temperature, setpoints, fault code (**Error Code**, **Error**), Zone-1 power |
| Push, when a value changes (`0x04`) | **IBH Running**, **DHW Active**, **Heating Active**, **Last Energy Update**. On units that do not answer the `0x10` query ([#129](https://github.com/tgenov/ha-iletcomfort/issues/129)), also **Total Energy**, **Total Thermal Energy** and the outdoor temperature. The outdoor temperature also comes from push when the `0x10` frame has no outdoor value. |

- **One source for the energy counters.** For each session, HA uses one source
  for **Total Energy** and **Total Thermal Energy**: the polled `0x10` values if
  the unit answers that query, else the pushed values. The source does not
  change during a session, so the counters never jump between two sources. HA
  also remembers the source across a restart or a reload. A remembered push
  source is always used again. A remembered `0x10` source is used again while
  the unit answers `0x10`; if it does not (for example the query is now
  rejected), HA changes to push one time and then keeps push. After a restart
  the counter can drop a little one time if the broker replays an older frame;
  the next live frame corrects it. To make HA forget the source,
  turn **Also receive MQTT push** off and on again (each change reloads the
  integration). A change of the operation mode or of the unit model also
  clears it.
- **A replayed old frame cannot lower a counter.** The MQTT broker can send an
  old frame again (a retained message). If that frame has a lower counter, HA
  keeps the current value. A live frame always applies, so a real meter reset
  still shows.
- **Availability.** Polling decides if the device is available. If the MQTT
  link is down for more than 60 seconds, only **IBH Running**, **DHW Active**,
  **Heating Active** and **Last Energy Update** become unavailable. Short reconnects do not affect
  them. The energy counters and the outdoor temperature keep their last value.
- **After a long MQTT outage**, **IBH Running**, **DHW Active** and **Heating Active** show unknown
  until the next live frame. The unit sends a frame only when a flag changes,
  so this can take some hours. This is intentional: an old "on" can be wrong.
- **Login war.** If HA and the official app use the same account, the app
  still loses its session at the next HA poll. Give HA its own account (see
  [the login war](docs/TROUBLESHOOTING.md#2-heat-pump-keeps-dropping-offline-the-login-war)).
- **If push cannot start**, or an expired push certificate cannot be renewed,
  a Repair card **MQTT push is not running; polling continues** appears. HA
  tries again at most once an hour. The diagnostics file
  shows the push state under `coordinator.push`.
- **After an upgrade**: earlier versions did not show this option. If the
  entry already has it stored as on (for example from a test build), push
  starts after the upgrade without a new options save.

## `17100003` units (KJRH-120L controller)

Units whose diagnostics show `sn8` **`17100003`** with a Zone 1 (seen once in
a status frame, then remembered) get these controls. The **Heat Pump** climate
shows the Zone 1 target read-only. Writes use the command format the
iLetComfort app sends, and the state comes from the next status read.

| Entity | What it does |
|---|---|
| **Zone 1 Power** / **DHW Power** (switches) | Zone 1 and hot water on/off |
| **Zone 1 Target** / **DHW Setpoint** (numbers) | Zone 1 water target (limits come from the unit) and hot water target, 35 to 60 °C |
| **Mode** (select) | `heat`, `cool` or `auto`. Heat and cool move the Zone 1 target into that mode's range. Auto keeps the current target, and Zone 1 Target is unavailable in Auto because the unit reports no Auto range. While Zone 1 Weather Curve is on or its state is unknown, Mode shows the current mode but refuses a change: turn the curve off first |
| **Zone 1 Weather Curve** (switch) | Weather-compensation curve on/off. While it is on, the unit sets the Zone 1 target from the curve: **Zone 1 Target** is unavailable and the **Heat Pump** climate shows the curve's target. If the unit does not report the curve state clearly, the switch shows unknown, Zone 1 Target is unavailable and Mode refuses changes |
| **Fast DHW** / **TBH** (switches) | Fast hot water and the tank backup heater. The unit accepts them only while the tank is below the DHW setpoint; otherwise it ignores the request without an error and the switch stays off |
| **Silent Mode** (switch) | Silent on/off. Turning it off also turns off both Silent timers, as the iLetComfort app does: the unit keeps Silent on while a timer is on. The timer times are kept, so you can turn a timer on again in the app |
| **Silent Level** (select) | `Silent` or `Super silent`. Changing it does not turn Silent on or off. Unavailable until the unit answers the Silent query |

Silent writes first read the unit's Silent settings and send them back with
only the changed fields. If that read fails or looks wrong, nothing is sent.
The weather-curve type and the Silent timer times cannot be changed from Home
Assistant. Close the phone app or give Home Assistant its own account: while
the app is logged in, commands can be acknowledged without reaching the unit.

## `17100007` units (KJRH-120L2 controller, e.g. Kaisai KHC-12RY3-B)

Units whose diagnostics show `sn8` **`17100007`** do not answer the standard
status query. The integration reads three data pages from them instead (#272).
Support is **read-only**:

- The **Heat Pump** climate shows Zone-1 Heat/Off and the Zone-1 water target.
  Commands are refused; use the iLetComfort app to change settings.
- The sensors show the water inlet and outlet, outdoor and condenser (T3)
  temperatures, compressor frequency, run hours, high pressure, ODU current and
  voltage, total electrical energy, and (disabled by default) water flow, DC bus
  voltage and current, expansion valve opening and total thermal energy.
- Boost, Silent Mode, Zone 2 and Hot Water entities are not created.
- In **phone app coexistence** mode the values come from the setup read only.
  This controller sends no status push that the integration can use, so the
  values do not change until Home Assistant restarts or the entry reloads. The
  "Last Status Update" sensor shows their age.

The values were compared with controller photos from one unit. If a value does
not match your controller or the app, please report it with a diagnostics file.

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
