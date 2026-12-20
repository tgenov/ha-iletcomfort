# Supported Models & Controllers

Different heat-pump brands and wired controllers pack telemetry and commands at
different byte offsets inside the Midea `0xC3` protocol. This integration
selects a per-model dialect automatically from the unit's 8-character model code
(`sn8`, visible in **Download diagnostics** under `protocol.resolved_sn8`).
Unknown models default to the **Standard** layout so they can never be corrupted.

| `sn8` | Controller / family | Examples | Read | Control |
|---|---|---|---|---|
| `171H120F`, `000H120F` | [KJRH-120F (ATW)](#171h120f-kjrh-120f-air-to-water-units) | Rotenso Aquami, Hyundai HPSI-Split, Galmet, Kanion, Kaisai, Airwell, Nordis, Kosner, Inventor, Italtherm | Full (`0x01`/`0x10`/`0x0A`/`0x05`/`0x07` + optional `0x04` push) | Opt-in C3 control (Heat/Cool/Off, Zone 1/2, DHW, Fast DHW, TBH, curves, Silent, ECO) |
| `17100003` | [KJRH-120L](#17100003-kjrh-120l-controller) | Solius Aerobox, Keramys | Status & sensors | Zone 1 power/target/mode/curve, DHW power/target/Fast DHW/TBH, Silent & level |
| `17100007` | [KJRH-120L2](#17100007-kjrh-120l2-controller) | Kaisai KHC-12RY3-B | Page reads (`0x2010`/`0x2F10`/`0x2F12`) | Zone 1 power & target temperature (other settings app-only) |
| `17186T3A` | [KJR-86T3](#17186t3a-kjr-86t3-dhw-controller) | Aquapura DHW variant | Table reads (`500`/`900`/`1000`) | Power, DHW setpoint, Boost (Eco/Disparo) & Silent Mode (Level 1) |
| `171000AU` / other | [Standard ITS / Aquapura](#standard-its--aquapura-units) | ITS, Aquapura | Standard `0xC3` status & sensors | Legacy ITS climate, Boost & Silent Mode |

---

## `171H120F` (KJRH-120F air-to-water units)

Units whose diagnostics show `sn8` **`171H120F`** or **`000H120F`** (e.g. Kaisai
KHC-09RX1, #556) report the standard Midea C3 status layout. They get a
read-only **Hot Water** entity, and the **Heat Pump** climate shows Zone-1
Heat/Off. The climate attributes `zone1_water_target` and `room_target` show
both setpoint fields the unit reports; please mention which one matches the
official app when you report an issue (#124).

### Diagnostic sensors (`0x10` / `0x0A`)

On units that answer `0x10` and `0x0A` queries, the integration also exposes six
hardware-validated **diagnostic sensors** (disabled by default; enable the ones
you want on the device page):

* **Heat Pump Capacity** (kW)
* **Compressor Suction Temperature** (`Th`)
* **Compressor Target Frequency** (Hz)
* **Compressor Run Time** (min, per-cycle timer that resets to `0` when the compressor stops)
* **Fan Speed** (RPM)
* **Compressor Current** (A)

### Control (experimental, opt-in)

Standard Midea C3 commands were validated on a Rotenso Aquami (EU account) and
extended for room-temperature control and Silent Level 1/2. To use them, open
the integration's **Configure** dialog and enable *Enable standard Midea C3
control* — only if the displayed setpoint (`zone1_water_target` in water mode,
or `room_target` in room mode) matches the official app. Then:

| Entity | What it does |
|---|---|
| **Heat Pump** (climate) | Zone-1 Heat/Cool/Off (Cool when the unit reports Cool capability) and water or room (0.5 °C) setpoint (limits come from the unit) |
| **Zone 2** (climate) | Zone-2 Heat/Off and water setpoint (added automatically on dual-zone units) |
| **Hot Water** (water heater) | DHW on/off and target temperature (when supported by the unit) |
| **Fast DHW** (switch) | Fast DHW boost on/off (when supported by the unit) |
| **TBH** (switch) | Tank backup heater (TBH) on/off (when supported and enabled on the unit) |
| **Weather Curve** / **Zone 2 Weather Curve** (switches) | Zone-1 (and Zone-2 on dual-zone units) weather-compensation curve on/off. While a zone's weather curve is on in water-temperature mode, manual water setpoint writes for that zone are refused (matching the official app and wired controller) |
| **Silent Mode** (select / switch) | Off, Level 1, or Level 2 (Super Silent) via `select.*_silent_mode`, or on/off via `switch.*_silent_mode`; the unit's own schedules are kept |
| **ECO Mode** (switch) | On/off (reads live `0x07` ECO state when supported); the unit's own schedules are kept |

Every command re-reads the current status first and changes only the requested
field; commands are sent one at a time. The legacy Boost switch is not created
on `171H120F` units (use **Fast DHW** instead). Control requires the **HA is
the primary client** operation mode.

> **Note (weather-curve bit quirk on some wired controllers, #190 / #555):**
> The `0x01` basic write frame has only a single Zone-1 curve bit rather than
> separate heating-curve (`H-MODE`) and cooling-curve (`C-MODE`) bits. On at
> least one Heiwa Premium Hyōkō controller, whenever a Zone-1 heating curve is
> ON, sending any `0x01` write (such as toggling **TBH** — observed with both
> the official iLetComfort mobile app and Home Assistant) also switches the
> Zone-1 cooling curve line (`ZONE1 C-MODE`) ON in the controller's weather-curve
> menu. This is a controller firmware behavior shared with the official app.

### Push-only entities (`0x04`)

`171H120F` units send an energy frame (`0x04`) over MQTT when the operation
changes. The integration receives it in **Leave the phone app connected** mode,
and in **HA is the primary client** mode when **Also receive MQTT push** is on
(see below). It reads these flags from it:

| Entity | What it shows |
|---|---|
| **IBH Running** (binary sensor) | The backup heater is on. Unknown until the first energy frame arrives. In HA primary mode without push it stays unknown, because only the push frame carries it. |
| **DHW Active** (binary sensor) | The unit heats the hot water tank now (for example during disinfection). This is the operation, not the DHW on/off setting. Unknown until the first energy frame arrives. Exists only when push is on. |
| **Heating Active** (diagnostic binary sensor) | The unit is in heating operation now. On one unit (#129) it came on a few minutes after Zone-1 power, together with the rise in power use, and went off with Zone-1 power. It is not proven to be the compressor, so it does not change **Compressor Running** or the climate entity. Unknown until the first energy frame arrives. Exists only when push is on. |
| **TBH Running** (diagnostic binary sensor) | The tank backup heater is running now (#190, observed on one unit for one ~3-minute cycle alongside the TBH state bit and a 2 V mains drop; the controller's home-screen tank-heater icon did not appear during that window and no independent power meter was logged). Diagnostic only; does not change **Compressor Running** or the climate entity. Unknown until the first energy frame arrives. Exists only when push is on. |
| **Last Energy Update** (diagnostic) | When the last energy frame arrived. Exists only when push is on. |

After an MQTT outage of more than 60 seconds, in both modes, **IBH Running**,
**DHW Active**, **Heating Active** and **TBH Running** show unknown until the next live energy
frame. A flag can change while the link is down, and an old "on" would be wrong.

### Fault codes and freshness

* **Fault codes:** **Error Code** and **Error** show the fault code from the
  status frame (for example `69` = panel `E8`, water flow fault). In phone app
  mode the value changes only when a status frame arrives. Limit: when the unit
  is in **Auto** mode, the status frame does not match the decoded layout, and
  the error code shows `0`. On `KJR-86T3` controllers, no fault field is known
  yet, so **Error Code** and **Error** show unknown (#319). `KJRH-120L` (#401)
  and `KJRH-120L2` (#402) decode their fault code fields.
* **How old is a value?** The **Last Status Update** diagnostic sensor (all
  models) shows when the last status frame arrived (`source`: `poll` or `push`).
  In phone app mode a `171H120F` unit sends status frames only sporadically, so
  those values can be several hours old; live `0x10` telemetry (compressor
  frequency/running, pressures, EXV, water/refrigerant temperatures, flow,
  voltages, DC current) is only available from the setup poll and goes unknown
  after the first `0x01` or `0x04` push.

### Polling and push together (HA primary mode)

On `171H120F` units, **HA is the primary client** mode has the option **Also
receive MQTT push** (**Settings → Devices & Services → iLetComfort →
Configure**). It is off by default. When it is on, HA polls the unit every
minute as before and also listens for the MQTT frames that the unit sends when a
value changes. Control does not change. See [COMBINED_MODE.md](COMBINED_MODE.md)
for full merge and counter-source details.

| Source | What it gives |
|---|---|
| Poll, every minute (`0x01`) | DHW tank temperature, setpoints, fault code (**Error Code**, **Error**), Zone-1 power |
| Push, when a value changes (`0x04`) | **IBH Running**, **DHW Active**, **Heating Active**, **TBH Running**, **Last Energy Update**. On units that do not answer the `0x10` query ([#129](https://github.com/tgenov/ha-iletcomfort/issues/129)), also **Total Energy**, **Total Thermal Energy** and the outdoor temperature. The outdoor temperature also comes from push when the `0x10` frame has no outdoor value. |

* **One source for the energy counters:** For each session, HA latches one
  source for **Total Energy** and **Total Thermal Energy** (`0x10` if supported,
  else `0x04` push) and remembers it across restarts so counters never alternate
  between sources. Toggle **Also receive MQTT push** off and on again to clear
  the remembered source.
* **Retained replay guard:** If the MQTT broker replays an older retained `0x04`
  frame with a lower counter, HA keeps the current value; a live frame always
  applies so a real meter reset still shows.
* **Availability:** Polling decides device availability. If MQTT is down for
  more than 60 seconds, only **IBH Running**, **DHW Active**, **Heating Active**,
  **TBH Running** and **Last Energy Update** become unavailable; energy counters and outdoor
  temperature keep their last value.
* **Login war:** If HA and the official app share one account, the app still
  loses its session at the next HA poll. Give HA its own account (see
  [Troubleshooting](TROUBLESHOOTING.md#2-heat-pump-keeps-dropping-offline-the-login-war)).
* **Push start failures:** If push cannot start or renew its certificate, a
  Repair card **MQTT push is not running; polling continues** appears and HA
  retries hourly.

---

## `17100003` (KJRH-120L controller)

Units whose diagnostics show `sn8` **`17100003`** with a Zone 1 (seen once in a
status frame, then remembered) get these controls. Writes use the command format the iLetComfort
app sends, and the state comes from the next status read.

| Entity | What it does |
|---|---|
| **Zone 1 Power** / **DHW Power** (switches) | Zone 1 and hot water on/off |
| **Zone 1 Target** / **DHW Setpoint** (numbers) | Zone 1 water target (limits come from the unit) and hot water target, 35 to 60 °C |
| **Zone 1 Active Target** (sensor) | Read-only active Zone 1 water target in °C (`body[12]`). Stays available while **Zone 1 Weather Curve** is on, in Auto mode, and in read-only phone-app mode |
| **Mode** (select) | `heat`, `cool` or `auto`. Heat and cool move the Zone 1 target into that mode's range. Auto keeps the current target, and Zone 1 Target is unavailable in Auto because the unit reports no Auto range. While Zone 1 Weather Curve is on or its state is unknown, Mode shows the current mode but refuses a change: turn the curve off first |
| **Zone 1 Weather Curve** (switch) | Weather-compensation curve on/off. While it is on, the unit sets the Zone 1 target from the curve: **Zone 1 Target** is unavailable and **Zone 1 Active Target** shows the curve's active target. If the unit does not report the curve state clearly, the switch shows unknown, Zone 1 Target is unavailable and Mode refuses changes |
| **Fast DHW** / **TBH** (switches) | Fast hot water and the tank backup heater. The unit accepts them only while the tank is below the DHW setpoint; otherwise it ignores the request without an error and the switch stays off |
| **Silent Mode** (switch) | Silent on/off. Turning it off also turns off both Silent timers, as the iLetComfort app does: the unit keeps Silent on while a timer is on. The timer times are kept, so you can turn a timer on again in the app |
| **Silent Level** (select) | `Silent` or `Super silent`. Changing it does not turn Silent on or off. Unavailable until the unit answers the Silent query |

Silent writes first read the unit's Silent settings and send them back with only
the changed fields. If that read fails or looks wrong, nothing is sent. The
weather-curve type and the Silent timer times cannot be changed from Home
Assistant. Close the phone app or give Home Assistant its own account: while the
app is logged in, commands can be acknowledged without reaching the unit.

---

## `17100007` (KJRH-120L2 controller)

Units whose diagnostics show `sn8` **`17100007`** (e.g. Kaisai KHC-12RY3-B) do
not answer the standard C3 subtype queries. The integration reads three data
pages (`0x2010`, `0x2F10`, `0x2F12`) instead (#272):

* **Heat Pump** climate: Zone 1 power (on/off) and Zone 1 water target
  temperature (clamped to the controller's reported limits) are writable and
  verified against the returned page `0x2010` reply (#378). Switching between
  Heat and Cool run modes and all other settings remain refused — use the
  iLetComfort app for those.
* **Sensors:** Water inlet and outlet, outdoor, condenser (T3), evaporator (T2),
  discharge (Tp), and refrigerant (Tf) temperatures; compressor frequency, run
  hours, high and low pressure, ODU current and voltage, error code, IBH running
  status, total electrical energy, and (disabled by default) suction (Th) and
  buffer tank temperatures, compressor target frequency, fan speed, heat pump
  capacity, water flow, DC bus voltage and current, expansion valve opening, and
  total thermal energy. Additional `0x2F10` fields (T1, T2b, pump outputs, and
  component run hours) are recorded in diagnostics.
* **Not created:** Boost, Silent Mode, Zone 2, and Hot Water entities.
* **Phone app coexistence mode:** This controller sends no usable status push,
  so values reflect the setup read until HA restarts or the entry reloads. The
  **Last Status Update** sensor shows their age.

---

## `17186T3A` (KJR-86T3 DHW controller)

Units whose diagnostics show `sn8` **`17186T3A`** (table-based DHW Aquapura
variant, #126) do not answer the standard C3 subtype queries. The integration
reads tables `500` (settings), `900` (icons), and `1000` (parameters):

* **Heat Pump** climate: shows DHW tank temperature and supports **Heat/Off**
  power (table `500` TLV field `0x0b`) and **DHW target setpoint** (38–70 °C).
* **Boost** (switch): switches between **Eco** (`0x40`) and **Disparo / Boost**
  (`0x80`) via table `500` TLV field `0x0c`.
* **Silent Mode** (select): supports Off / Level 1 writes through table `500`
  (Level 2 is not supported). Smart-Grid-ready stays app-only.
* **Sensors:** DHW tank temperature, T3/T4/Tp temperatures, ODU voltage, and
  total electrical energy. No fault code field is mapped yet, so **Error Code**
  and **Error** show unknown.

---

## Standard ITS / Aquapura units

Legacy `0xC3` units (including `sn8` **`171000AU`** and unknown `sn8` values)
use the standard ITS status/sensor polling and control path (climate, Boost, and
Silent Mode). In **Leave the phone app connected** mode, valid C3 status pushes
arrive roughly every 15 minutes while idle and refresh a 45-minute end-to-end
liveness watchdog.
