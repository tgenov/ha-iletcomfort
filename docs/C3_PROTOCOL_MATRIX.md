# 0xC3 Protocol Matrix (`midea-local` vs. Dollin Hardware Corpus)

> **Policy:** [`midea-lan/midea-local`](https://github.com/midea-lan/midea-local) (`midealocal/devices/c3/message.py`) is used strictly as a **candidate protocol reference** — never as a runtime dependency (avoids LAN/MSmartHome coupling and Home Assistant Core dependency clashes). Every field shipped in `ha-iletcomfort` must be confirmed against at least one real Dollin hardware capture (`tests/corpus/`).

Legend:
- **Hardware-Verified (Dollin)** — matched directly against official app / unit service menu on real Dollin captures.
- **Candidate (`midea-local`)** — mapped from `midea-local` / `scripts/c3_probe.py`; requires live Dollin confirmation before exposing in entities or writes.
- **Dollin-Divergent** — Dollin cloud firmware differs from `midea-local` (must use structural/firmware-gated handling).

---

## 1. Subtype Overview (`body[0]`)

| Subtype | Role (`midea-local`) | Status in `ha-iletcomfort` | Dollin Findings & Notes |
|---|---|---|---|
| `0x01` | Basic status (`C3BasicBody`) | **Hardware-Verified (Dollin)** | Splits by `sn8` and frame structure: STANDARD ITS (`+35` offset), AQUAPURA (`box_bottom_temp` / inlet-outlet), KJRH-120L (95-byte custom layout), and `171H120F` (`C3BasicStatus` variants: Italtherm 25B, Rotenso 25B `[2]=0x15`, Galmet/NØRDIS 27B `[3:6]=a0,03,03`, Airwell 27B `[2]=0x73 [3]=0x90`). |
| `0x02` | Sensors / ECO / schedule | **Hardware-Verified (Dollin)** | STANDARD carries live temps (`+35` offset) & ODU V/A. On `171H120F` ATW units (#38, #120, #123, #124, #128, #150), returns 38B/75B schedule placeholders (`atw_sensors_are_placeholder`) — **Dollin-Divergent**. KJRH-120L `0x02` is static/suppressed. |
| `0x04` | Energy notify1 (`C3EnergyBody`) | **Hardware-Verified (MQTT push, Hyundai #129 & Heiwa #190)** | HTTP polling returns a 9-byte stub on NØRDIS (#120) and Galmet (#118); over MQTT push, Hyundai `#129` emits unsolicited `notify1` `0x04` frames (`body[1]` flags: `0x01` heating, `0x04` DHW, `0x08` TBH — observed on one Heiwa #190 unit for one ~3-min cycle with 240→238 V sag on `body[156]`, though the controller home-screen icon did not appear and no independent power meter was logged — and `0x10` IBH; `body[2..5]` `total_kwh`, `body[6..9]` `total_thermal_kwh`, `body[10]` `t4_temp`, `body[156]` `voltage0`) handled in `mqtt.py` / `coordinator.py` to record push activity and overlay ATW energy/outdoor telemetry. These frames are change-driven, not periodic, so ATW push availability follows the MQTT link rather than a status heartbeat. |
| `0x05` | Silent / Super-Silent (+ `<= 6B` ECO fallback) | **Hardware-Verified (Rotenso & Airwell #139)** | Rotenso `0x05` Silent query/SET verified in opt-in C3Basic control; Airwell `#139` C8 verified 10B Silent (`bit 0` ON/OFF, `bit 1` Timer 1, `bit 3` Super Silent retained even when OFF; Timer 1/2 schedules in `[2..9]`). Some firmwares share `0x05` with ECO (`<= 6` bytes, `midea-local` #300); supported as fallback. |
| `0x07` | ECO mode + schedule | **Hardware-Verified (Rotenso & Airwell #139)** | Verified on Rotenso Aquami (`07 00 08 00 13 00` → 6-byte SET `07 <on> 08 00 13 00 00`) for opt-in C3Basic ECO control (`build_feature_set`), and Airwell `#139` C8 verified 7B ECO (`bit 0` ON/OFF, `bit 1` Timer enabled; schedules in `[2..6]`). Probed & decoded on `C3Basic` ATW units alongside `0x05`. |
| `0x09` | Disinfect query | **Dollin-Divergent / Rejected** | Returned `code=1214` on NØRDIS (#120). |
| `0x0A` | HMI parameters | **Hardware-Verified (`body[4..5]`)** | `body[4..5]` (`comp_total_run_hours`, uint16 BE) verified on NØRDIS #120 (`0x1c8f` = `7311 Hrs`). `body[2..3]` (`comp_run_minutes`, uint16 BE, controller "COMP. RUN TIME" in minutes) verified on Kanion #341 (`3620` / `3694 MIN`, two paired captures, #366). Polled only after `0x10` succeeds (`v0.23.0`). |
| `0x10` | Unit parameters | **Hardware-Verified (Selective)** | Live telemetry verified on NØRDIS (#120) and Airwell Wellea Split (#139); rejected (`code=1214`) on Rotenso (#143) & M-Thermal (#142 `@blahavl`). Gated on ATW `0x02` placeholder + single-probe `ApiError` session disable (`probe_runner.py`). |

---

## 2. Subtype `0x01` (`C3BasicStatus`, `171H120F`, `c3_basic.py`)

0-indexed into `body` (`body[0] == 0x01`):

| Index | Field / Bits | Status | Notes |
|---|---|---|---|
| `1` | `0x01` zone1 power/demand, `0x02` zone2, `0x04` DHW, `0x08` curve1, `0x10` curve2, `0x20` TBH, `0x40` fast DHW | **Hardware-Verified (Unified)** | `bit 0` is Zone-1 Power and `body[4]` is Cool/Heat mode uniformly across all valid `C3BasicStatus` frames (`#22`, `#38`, `#120`, `#123`, `#124`, `#125`, `#127`, `#129`, `#134`, `#135`, `#138`, `#139`, `#141`, `#150`, `#151`). `0x20` (`tbh`) confirmed on #190 (`0x0d → 0x2d → 0x0d` when toggling "Turn on TBH" in the official iLetComfort app). |
| `2` | Capabilities (`0x01` heat, `0x02` cool, `0x04` DHW, `0x08` double_zone, `0x10` zone1_water_temp, `0x20` zone2_water_temp) | **Hardware-Verified (Unified)** | `cap_dhw` gates `ILetComfortDhw`; `double_zone` gates `ILetComfortC3Zone2Climate` and `Zone 2 Weather Curve`; `zone1_water_temp` (`body[2] & 0x10`) selects `body[6]` water target vs `body[9]/2` room target (matching `midea-local`). |
| `3` | `0x02` Silent, `0x04` Holiday, `0x08` ECO | **Dollin-Divergent (ECO)** | Airwell #139 confirmed `body[3] & 0x02` toggles for both Silent L1 & L2 (`0x90 → 0x92`), while ECO left `body[3]=0x90` unchanged. |
| `4` | Operating mode (`2` Cool, `3` Heat; `1` Auto unverified) | **Hardware-Verified (`2`/`3`)** | Auto (`1`) intentionally ignored until hardware capture confirms semantics. |
| `6` | `zone1_target` (direct °C) | **Hardware-Verified (Unified water-mode)** | Selected whenever `body[2] & 0x10` (`zone1_water_temp`) is set (25B & 27B: Galmet #38, NØRDIS #120/#132, Kosner #134, Sinclair #150, Hyundai #129, Kaisai #123/#151, Rotenso #143). Single unconfirmed `#124` `merol77a` capture still exposes raw `room_target` in attributes. |
| `7` | `zone2_target` (direct °C) | **Hardware-Verified (Dual-Zone)** | Verified on Kaisai Arctic `#151` (`[2]=0x3f`, `25 °C`); exposed via dynamic `Zone 2` climate entity (`ILetComfortC3Zone2Climate`, gated on `double_zone`). |
| `8` | `dhw_target` (direct °C) | **Hardware-Verified (Dollin)** | Verified on Italtherm #22, Galmet #38, NØRDIS #132, Rotenso #124. |
| `9` | `room_target` (`raw / 2` °C) | **Hardware-Verified (Unified room-mode)** | Selected when `body[2] & 0x10` is clear (`0`: Italtherm #22, Inventor ATM16S #125, Heiwa #42 C14); 0.5 °C resolution. |
| `10..21` | Min/max limits (Zone-1/Zone-2/Room×2/DHW) | **Candidate (`midea-local`)** | Matches vendor schema bounds in `c3_basic.py`. |
| `22` | `dhw_tank_temp` (direct °C) | **Hardware-Verified (Dollin)** | Routed to `th_temp` ("DHW Tank Temperature") only when `cap_dhw`; no-DHW units fill it with a non-reading (`0xf1` #138; `0x19` #47 Dantex, #123, #124 "western", #139, #142), so the tank is unavailable. |
| `23` | `error_code` | **Hardware-Verified (`0`)** | The 25B/27B tail `[24..26]` is never an error code. See index `24`. |
| `24` | `0x80` `tbh_control`, `0x40` `hmi_energy_analysis` (`HMIEnergyAnaSetEN`), `0x20` `sys_energy_analysis` (`SysEnergyAnaEN`) | **Hardware-Verified (`0x80`) / Candidate (`0x40`/`0x20`)** | `0x80` (`tbh_control`, matching Weex `boostertbh_en`) stayed set before, during, and after toggling TBH on #190 and gates `switch.*_tbh`. The tail values `0x80` / `0xe0` / `0x60` / `0x40` (and `0x00` on #138 and #141) are these flags; `None` on a 24-byte frame. `0x40`/`0x20` stay raw diagnostics only (the earlier `0x10`-probe hypothesis was disproved by EcoSpar #141). |

---

## 3. Subtype `0x10` Unit Parameters (`protocols/atw/decode.py`, `apply_atw_unit_params`)

Signed 8-bit °C values use `0x7F` as disconnected sentinel (`_ATW_UNIT_SENSOR_DISCONNECTED`).

| Index | Field | Scale / Encoding | Status | Source / Notes |
|---|---|---|---|---|
| `1` | `comp_frq` | Hz (`comp_running = frq > 0`) | **Hardware-Verified** | NØRDIS #120, Airwell #139 (`31 Hz`) |
| `3` | `fan_speed_rpm` | `raw * 10`, RPM | **Hardware-Verified** | Galmet #118 (`0x35 → 530 RPM` vs. Sinum `530 RPM`); Kanion #341 (`530` vs. controller `530 R/MIN`; `520` 34 s after a second poll). Exposed disabled-by-default as "Fan Speed" (#366). **Dollin-Divergent:** `midea-local` reads `body[4] * 10` (`data_offset + 3`), which gives 20 on the same capture. Do not copy that offset. |
| `7` | `t3_temp` (Condenser / outdoor coil) | int8 °C | **Hardware-Verified** | NØRDIS #120, Airwell #139 |
| `8` | `t4_temp` (Outdoor ambient) | int8 °C | **Hardware-Verified** | NØRDIS #120, Airwell #139 (`7 °C`) |
| `9` | `tp_temp` (Plate HX / discharge) | int8 °C | **Hardware-Verified** | NØRDIS #120, Airwell #139 |
| `10` | `twin_temp` (Water inlet) | int8 °C | **Hardware-Verified** | NØRDIS #120, Airwell #139 (`44 °C`) |
| `11` | `twout_temp` (Water outlet) | int8 °C | **Hardware-Verified** | NØRDIS #120, Airwell #139 (`48 °C`) |
| `17` | `comp_current` | uint8, A | **Hardware-Verified** | midea-local `odu_comp_current` (commented out). Galmet #118 (4 of 4 pairs vs. Sinum: 2, 2, 3, 5 A); Kanion #341 (`3 A` in both paired captures). Exposed disabled-by-default as "Compressor Current" (#366); never feeds ODU Current. |
| `18..19` | `odu_voltage` | uint16 BE, V | **Hardware-Verified** | NØRDIS #120 (`237 V`), Airwell #139 (`221 V`) |
| `20..21` | `exv_drg` (`exv_steps`) | uint16 BE, steps | **Hardware-Verified** | NØRDIS #120 (`480`); exposed disabled-by-default (#169) |
| `34` | `t1_temp` (Total outlet water) | int8 °C | **Hardware-Verified (with a T1 sensor)** | NØRDIS #120 (`24 °C`). Without a T1 sensor the unit copies TW_O here (Kanion #341: 38/38 and 34/34 while the controller shows `--`). Diagnostics only; never an entity from this byte. |
| `36..37` | `t2_temp`, `t2b_temp` | int8 °C | **Hardware-Verified** | NØRDIS #120 (`24 °C`), Airwell #139 |
| `38` | `th_temp` fallback (`T5` tank) | int8 °C | **Hardware-Verified** | Used when status `th_temp` is `None` |
| `43..44` | `pressure_h` | uint16 BE (kPa) | **Hardware-Verified** | NØRDIS #120 (`1220`), Airwell #139 (`2950`); kept unitless for Recorder compat |
| `47` | `suction_temp` (Th, compressor suction) | int8 °C | **Hardware-Verified** | midea-local `temp_th`; Kanion #341 (`-3` / `-2 °C`, two paired captures). Not `th_temp` (DHW tank). Exposed disabled-by-default (#366). |
| `49` | `comp_target_frq` | uint8, Hz | **Hardware-Verified** | midea-local `odu_target_fre`; Galmet #118 (`40 Hz` vs. Sinum); Kanion #341 (`32` / `38 Hz` vs. controller "IDU TARGET FREQUENCY"). Exposed disabled-by-default (#366). |
| `50` | `dc_current` | uint8, A | **Hardware-Verified** | NØRDIS #120 (`0 A`); exposed disabled-by-default (#169) |
| `51` | `dc_voltage` | `raw * 10`, V | **Hardware-Verified** | NØRDIS #120 (`32 → 320 V`); exposed disabled-by-default (#169) |
| `52` | `tf_temp` (Module / refrigerant) | int8 °C | **Hardware-Verified** | NØRDIS #120, Airwell #139 |
| `55..56` | `water_flow` | uint16 BE ÷ 100, m³/h | **Hardware-Verified** | NØRDIS #120 (`61 → 0.61 m³/h`); exposed disabled-by-default (#169) |
| `58..59` | `unit_capacity_kw` | uint16 BE ÷ 100, kW | **Hardware-Verified** | Kanion #341 (`3.02` / `2.20 kW` vs. controller "HEAT PUMP CAPACITY", two paired captures). **Dollin-Divergent:** midea-local `current_unit_capacity` reads one byte (`body[58]`). Exposed disabled-by-default as "Heat Pump Capacity" (#366). |
| `67..70` | `total_kwh` | uint32 BE, kWh | **Hardware-Verified** | NØRDIS #120 (`6463`), Airwell #139 (`6549`), Galmet #118 (`1517` vs. Sinum `1517`), Kanion #341 (`729` / `730` vs. controller "POWER CONSUM") |
| `71..74` | `total_thermal_kwh` | uint32 BE, kWh | **Hardware-Verified** | Galmet #118 (`7759` vs. RS-485 Sinum `7760`); exposed disabled-by-default |
| `33` | `pump_outdoor` (`body[33] & 0x40`) | bool | **Hardware-Verified** | `fgPumpOOn` (Lua L4664); decoded in `apply_atw_unit_params` (#399). |
| `45..46` | `pressure_l` | uint16 BE (`0xFFFF` → `None`) | **Hardware-Verified** | Low-side pressure; decoded in `apply_atw_unit_params` (#399). |
| `83..84` | `instant_power_kw` | uint16 BE ÷ 100, kW (`0xFFFF` → `None`) | **Hardware-Verified** | Instantaneous electrical power (`T_0000_C3_171H120F.lua` L4732; corroborated on #120/#132 standby 0.05 kW and #118 running 0.78 kW; #408). |
| `85..86` | `instant_renew_power_kw` | uint16 BE ÷ 100, kW (`0xFFFF` → `None`) | **Hardware-Verified** | Instantaneous renewable/thermal power (`T_0000_C3_171H120F.lua` L4734; corroborated on #120/#132 standby 0.00 kW and #118 running 4.26 kW; #408). |

---

## 4. Subtype `0x0A` HMI Parameters & Subtypes `0x05` / `0x07` (Silent / ECO)

- **`0x0A` (`apply_atw_hmi_params`, `protocols/atw/decode.py`):**
  - `body[4..5]` (`comp_total_run_hours`, uint16 BE): **Hardware-Verified (Dollin)** on NØRDIS #120 (`0x1c8f` = `7311 Hrs`) and Airwell #139 (`0x0980` = `2432 Hrs`).
  - `body[2..3]` (`comp_run_minutes`, compressor run time in minutes, uint16 BE): **Hardware-Verified** on Kanion #341 (`0x0e24` = `3620 MIN`, `0x0e6e` = `3694 MIN`, two paired captures) and consistent with NØRDIS #120 (`0x0022` = 34 min). It rose 74 in 75 min while the compressor ran; when it resets is not known, so "Compressor Run Time" is `MEASUREMENT`, not `TOTAL_INCREASING`. Live only: a reused or retained `0x0A` gives only the run-hours counter (#366).
- **`0x05` / `0x07` (`apply_atw_silent`, `apply_atw_eco`, `protocols/atw/decode.py`, #139 / #188):**
  - **Silence (`0x05`, 10B, Hardware-Verified Airwell #139):** `body[1] & 0x01` = Silent ON/OFF, `& 0x02` = Timer 1, `& 0x08` = Super Silent level (retained even when OFF); `body[2..9]` = Timer 1/2 `HH:MM` schedules.
  - **ECO (`0x07`, 7B, Hardware-Verified Airwell #139; or `0x05 <= 6B` fallback per `midea-local` #300):** `body[1] & 0x01` = `eco_on`, `& 0x02` = `eco_timer_on`; `body[2..6]` = schedule bytes.

---

## 5. Write Dialect Matrix (`coordinator.async_execute_command`)

| Family / `sn8` | Command Builder / Dialect | Status | Notes |
|---|---|---|---|
| **STANDARD / AQUAPURA** | 62-byte `build_c3_set` (`c3_frame.py`) | **Hardware-Verified** | Echoes status bytes; rejects unmapped modes cleanly. |
| **KJRH-120L (`17100003`)** | Short `00 <field> 01 <val> ff` (`protocols/kjrh120l.py`) | **Hardware-Verified** | Fields `0x00` (Zone-1 power), `0x02` (DHW power), `0x03` (run mode heat/cool/auto paired with `0x04`), `0x04` (Zone-1 setpoint), `0x07` (DHW setpoint), `0x0a` (TBH), `0x0b` (Fast DHW), `0x36` (Zone-1 weather curve), and the group `02` Silent block `0x3a`..`0x45` built from a fresh `0x05` read (#69). Field `0x08` must **never** be used (forced 23 °C on hardware). |
| **ATW (`171H120F`)** | `build_basic_set`, `build_feature_set` (`c3_basic.py`) | **Hardware-Verified (Rotenso Aquami water-mode & Heiwa #42 room-mode, opt-in)** | Opt-in C3Basic SET (`#42`, `#124`, `#139`, `#151`, `#190`): DHW target/power/Fast DHW (`cap_dhw`-gated), TBH (`cap_dhw` + `tbh_control`-gated, byte 7 `0x04`; live v0.71.0 parity confirmed on Heiwa #190 — echoing the single `zone1_curve=1` bit on any `0x01` SET also enables `ZONE1 C-MODE` on that controller, matching the official app), Zone-1 water (`body[6]`) or room 0.5 °C (`body[9]`, verified on Heiwa #42) target/power/curve, Zone-2 water (`body[7]`) target/power/curve (`double_zone`-gated) in Heat mode, Silent (`0x05` Off / Level 1 clearing bit 3 / Level 2 Super Silent), and ECO (`0x07`) preserving schedules; refuses Auto operating-mode/zone writes and the legacy 62-byte ITS SET. |
