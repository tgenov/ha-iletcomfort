"""ATW protocol dialect (sn8 171H120F multi-OEM air-to-water family, #110).

All hardware-captured 171H120F status frames (25B & 27B) follow Midea's
C3BasicBody layout (see ``c3_basic.py``):
  byte[1]  flags: bit 0 (0x01) is Zone-1 power (Heat/Cool when set, Off when clear).
  byte[2]  capabilities: bit 4 (0x10) = zone1_water_temp, selecting byte[6]
           (direct water °C) vs byte[9]/2 (0.5 °C room setpoint).
  byte[4]  mode: 2 = Cool, 3 = Heat (1 = Auto fallback).
  byte[8]  DHW setpoint in °C (direct value).
  byte[22] DHW tank current temp in °C (direct value, routed to th_temp);
           unavailable when byte[2] lacks the 0x04 DHW capability (#138).
  byte[23] error_code, decoded only when the frame matches the C3 basic
           layout (#129: 0x45 = 69 = panel E8 on a Hyundai HPSI-Split, then
           0x00 five minutes later). byte[24] is a flags byte, see c3_basic.py;
           byte[24..] are not an error code.

``comp_running`` / ``comp_frq`` / cumulative counters / pressures are None in
0x01 and overlaid from subtype 0x10 / 0x0A / MQTT 0x04 when supported.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from ..api import (
    MODE_HEAT,
    MODE_OFF,
    STATUS_MODE_COOL,
    STATUS_MODE_HEAT,
    STATUS_MODE_OFF,
    ITSSensors,
    ITSStatus,
    valid_u16_counter,
)
from ..c3_basic import (
    BODY_BASIC,
    BODY_ECO,
    BODY_SILENCE,
    C3BasicStatus,
    apply_basic_changes,
    build_basic_set,
    build_feature_set,
    decode_c3_basic,
)
from ..c3_frame import build_c3_query
from ..cloud import ApiError
from ..commands import (
    HeatPumpCommand,
    SetBoostCommand,
    SetDhwPowerCommand,
    SetDhwTargetCommand,
    SetEcoModeCommand,
    SetFastDhwCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetSilentModeCommand,
    SetTargetTemperatureCommand,
    SetZoneCurveCommand,
    SetZonePowerCommand,
    SetZoneRunModeCommand,
    SetZoneTargetCommand,
)
from .kjrh120l import zone1_run_mode_setpoint
from .probes import CounterSource, OptionalProbe, OverlayContext, ProbeOutcome
from .profile import ModelProfile
from .push_energy import PushEnergyRules
from .read import ReadPlan, c3_sensors_read_plan, c3_status_read_plan
from .standard import default_climate_temp_bounds
from .views import (
    ATW_CONTROL_DISABLED,
    C3_FALLBACK_RANGE,
    HEAT_OFF_MODES,
    HVAC_COOL,
    HVAC_HEAT,
    HVAC_OFF,
    NO_ZONE2_VIEW,
    ClimateView,
    EntityCapabilities,
    EntitySupport,
    ViewContext,
    legacy_climate_view,
    read_only_c3_hvac_modes,
)
from .write import (
    C3_CONTROL_DISABLED,
    KJRH120L_ONLY_ZONE1,
    FreshRead,
    WriteContext,
    WritePlan,
    WriteRefused,
)

ATW_LEGACY_WRITE_REFUSED = (
    "Legacy ITS commands are not supported on ATW (171H120F) units; "
    "use the C3 basic entities (with C3 basic control enabled in options)"
)

ATW_DHW_SETPOINT_INDEX = 8
ATW_ZONE1_SETPOINT_X2_INDEX = 9
ATW_DHW_TANK_TEMP_INDEX = 22
ATW_FLAGS_INDEX = 1
ATW_SPACE_HEAT_DEMAND_BIT = 0x01
ATW_GALMET_ZONE1_SETPOINT_INDEX = 6

# Galmet Prima 8GT (issue #38) returned this exact 75-byte subtype-0x02
# template while the official app displayed live Zone-1 water and outdoor
# values. It has no telemetry: after the subtype, it consists solely of 50
# zeroes and twelve ``03,1e`` pairs.
_ATW_PLACEHOLDER_SENSORS_BODY = (
    b"\x02\x00"
    + b"\x03\x1e\x00\x00\x00\x00" * 6
    + b"\x00"
    + b"\x03\x1e\x00\x00\x00\x00" * 6
)
_ATW_TEMPLATE_GROUP_LEN = 6
_ATW_TEMPLATE_MIN_GROUPS = 6
_ATW_ACTIVE_SCHEDULE_LEN = 2 + _ATW_TEMPLATE_MIN_GROUPS * _ATW_TEMPLATE_GROUP_LEN
# Two schedule blocks joined by a 00 separator (#120 NØRDIS, 75 bytes).
_ATW_ACTIVE_SCHEDULE_TWO_BLOCK_LEN = (
    _ATW_ACTIVE_SCHEDULE_LEN + 1 + _ATW_TEMPLATE_MIN_GROUPS * _ATW_TEMPLATE_GROUP_LEN
)
_ATW_TEMPLATE_MODE_TAGS = (0x02, 0x03)
_ATW_ACTIVE_SCHEDULE_TAGS = (0x02, 0x03, 0x05)

# ATW subtype 0x10 ("unit parameters") live telemetry (issues #120, #139, #118)
ATW_UNIT_PARAMS_SUBTYPE = 0x10
ATW_UNIT_PARAMS_MIN_LEN = 65
ATW_UNIT_PARAMS_ENERGY_MIN_LEN = 71
ATW_UNIT_PARAMS_THERMAL_ENERGY_MIN_LEN = 75
_ATW_UNIT_SENSOR_DISCONNECTED = 0x7F
# The 0x10 reply (about 200 bytes) has string blocks from body[96]: '-'
# padding at 96..159 on #118 and the unit serial in ASCII at 160..191 (the
# sn8 at 169..176). No decoded field is at or after body[96] (the last one is
# the thermal counter at 71..74). mask_atw_unit_params_serial sets body[96:]
# to zero before the frame is stored, and the log text and errors show only
# the masked form, so the serial never reaches diagnostics or logs.
ATW_UNIT_PARAMS_MASK_START = 96

# ATW subtype 0x0A ("HMI parameters") compressor run hours (issues #120 / #139)
ATW_HMI_PARAMS_SUBTYPE = 0x0A
ATW_HMI_PARAMS_MIN_LEN = 6

# ATW subtypes 0x05 (Silent/Super-Silent) & 0x07 (ECO) (issues #139 / #188)
ATW_SILENT_SUBTYPE = 0x05
ATW_ECO_SUBTYPE = 0x07
ATW_SILENT_MIN_LEN = 2
ATW_ECO_MIN_LEN = 2
ATW_SILENT_FULL_LEN = 7

# ATW MQTT unsolicited subtype 0x04 ("C3EnergyBody", issue #129)
ATW_ENERGY_NOTIFY_SUBTYPE = 0x04
ATW_ENERGY_NOTIFY_MIN_LEN = 11
ATW_ENERGY_NOTIFY_FLAGS_INDEX = 1
ATW_ENERGY_FLAG_HEATING = 0x01
ATW_ENERGY_FLAG_DHW = 0x04
ATW_ENERGY_FLAG_TBH = 0x08
ATW_ENERGY_FLAG_IBH = 0x10


@dataclasses.dataclass(frozen=True)
class AtwFeatureStatus:
    """ATW feature state (``ITSStatus.atw``).

    Silent / ECO come from subtypes 0x05 and 0x07 (#139/#188). The operation
    flags come from the MQTT 0x04 push ``body[1]`` (``C3EnergyBody``, #129).
    ``None`` means no frame reported the field. ``ITSStatus.atw`` is ``None``
    while every field is ``None``.
    """

    silent_mode: bool | None = None
    silent_level: int | None = None  # 0=Off, 1=Level 1, 2=Level 2 (Super Silent)
    silent_super_selected: bool | None = None  # raw bit 3 (retained even when OFF)
    eco_mode: bool | None = None
    eco_timer: bool | None = None
    # MQTT 0x04 body[1] (midea-local C3EnergyBody status byte): 0x01 heating,
    # 0x02 cooling, 0x04 DHW, 0x08 TBH, 0x10 IBH. The raw byte is kept for
    # diagnostics. 0x01 is read as "heating active" (``atw_heating_active``):
    # on #129 it comes on minutes after Zone-1 power, with the power draw, but
    # nothing separates the compressor from the heating mode, so it never sets
    # ``comp_running``. 0x02 is not decoded (never seen set). IBH (0x10) goes
    # to ``ITSStatus.ibh_running``.
    operation_flags: int | None = None
    dhw_active: bool | None = None
    tbh_running: bool | None = None  # never observed set on hardware


_NO_ATW_FEATURES = AtwFeatureStatus()


def atw_heating_active(features: AtwFeatureStatus) -> bool | None:
    """Return the 0x04 heating bit (None until a 0x04 frame or after stale flags)."""
    flags = features.operation_flags
    if flags is None:
        return None
    return bool(flags & ATW_ENERGY_FLAG_HEATING)


def atw_features(status: ITSStatus | None) -> AtwFeatureStatus:
    """Return the ATW Silent / ECO fields of ``status`` (all ``None`` when absent)."""
    if status is None or status.atw is None:
        return _NO_ATW_FEATURES
    return status.atw


def _replace_atw_features(status: ITSStatus, **changes: Any) -> ITSStatus:
    """Return a copy of ``status`` with ``changes`` applied to its ATW fields."""
    features = dataclasses.replace(atw_features(status), **changes)
    return dataclasses.replace(
        status, atw=None if features == _NO_ATW_FEATURES else features
    )


def _atw_reports_no_dhw(status: ITSStatus | None) -> bool:
    """Return whether the decoded C3 basic status says the unit has no DHW (#138)."""
    basic = status.c3_basic if status is not None else None
    return isinstance(basic, C3BasicStatus) and not basic.cap_dhw


def _is_27_byte_atw_status(body: bytearray | bytes) -> bool:
    """Return whether ``body`` has the hardware-validated 27-byte ATW layout."""
    return len(body) == 27 and body[0] == 0x01 and body[3:6] == b"\xa0\x03\x03"


def _is_rotenso_atw_status(body: bytearray | bytes) -> bool:
    """Return whether ``body`` has the 25-byte Rotenso [2]=0x15 signature (#124)."""
    return len(body) == 25 and body[0] == 0x01 and body[2] == 0x15


def decode_atw_status(body: bytearray | bytes) -> ITSStatus:
    """Decode an ATW (sn8 171H120F) status frame into an ITSStatus."""
    status = ITSStatus()
    status.raw_body = bytes(body)
    # No 0x01 layout carries a confirmed compressor running signal; 0x10
    # overlays it when supported. Unknown (None), never False.
    status.comp_running = None
    # ATW subtype 0x01 never carries cumulative energy, compressor run hours,
    # compressor frequency, EXV or refrigerant pressures: they keep the
    # ITSStatus default None until 0x10 / 0x0A / MQTT 0x04 overlay them.
    # Only the MQTT 0x04 push carries an IBH signal on ATW (#129): unknown
    # until one arrives, never False.
    status.ibh_running = None
    body_len = len(body)

    if body_len <= ATW_DHW_TANK_TEMP_INDEX:
        return status

    flags = body[ATW_FLAGS_INDEX]
    status.status_flags_raw = flags
    status.pump_system = bool(flags & ATW_SPACE_HEAT_DEMAND_BIT)

    status.set_temperature = body[ATW_DHW_SETPOINT_INDEX]
    status.error_code = 0

    basic = decode_c3_basic(body)
    status.c3_basic = basic
    if basic is not None:
        # body[23] is the C3 basic error code (midea-local C3BasicBody). It
        # is 0 in every corpus capture; #129 shows 69 (E8) set, then cleared.
        # Without a C3 basic match there is no evidence for body[23].
        status.error_code = basic.error_code
    # A C3 basic unit without DHW (cap_dhw False) still fills body[22] with a
    # non-reading (#138: 0xf1 = -15 °C; #47/#123/#139: constant 0x19), so the
    # tank is unavailable. Without a C3 match there is no capability evidence.
    # body[22] is signed int8 with 0xFF as sensor fault sentinel (Lua L273).
    if basic is not None:
        if basic.cap_dhw and basic.dhw_tank_temp is not None:
            status.box_bottom_temp = float(basic.dhw_tank_temp)
    else:
        raw_tank = body[ATW_DHW_TANK_TEMP_INDEX]
        if raw_tank != 0xFF:
            status.box_bottom_temp = float(raw_tank - 256 if raw_tank > 127 else raw_tank)
    if basic is not None:
        if basic.zone1_power:
            cooling = basic.is_cooling_mode or (
                basic.mode == 1 and body[5] == 2
            )
            status.mode = STATUS_MODE_COOL if cooling else STATUS_MODE_HEAT
            status.mode_name = "Cool" if cooling else "Heat"
        else:
            status.mode = STATUS_MODE_OFF
            status.mode_name = "Off"
        status.t5s_def = (
            float(basic.zone1_target)
            if basic.zone1_water_temp
            else basic.room_target
        )
        status.comp_running = None
        status.comp_frq = None
        return status

    is_27_byte = _is_27_byte_atw_status(body)
    if is_27_byte:
        status.mode = MODE_HEAT if status.pump_system else MODE_OFF
        status.mode_name = "Heat" if status.pump_system else "Off"
        status.t5s_def = float(body[ATW_GALMET_ZONE1_SETPOINT_INDEX])
        status.comp_running = None
        status.comp_frq = None
    else:
        status.t5s_def = body[ATW_ZONE1_SETPOINT_X2_INDEX] / 2
        # No confirmed running signal in this layout: unknown, never False.
        status.comp_running = None

    return status


def _atw_sensors_match_template_shape(raw_body: bytes) -> bool:
    if len(raw_body) < 4 or raw_body[:2] != b"\x02\x00":
        return False
    mode_tag = raw_body[2]
    if mode_tag not in _ATW_TEMPLATE_MODE_TAGS:
        return False
    constant = raw_body[3]
    groups = 0
    after_separator = False
    i = 2
    while i < len(raw_body):
        if raw_body[i] == 0x00 and groups and not after_separator:
            after_separator = True
            i += 1
            continue
        group = raw_body[i : i + _ATW_TEMPLATE_GROUP_LEN]
        if (
            len(group) != _ATW_TEMPLATE_GROUP_LEN
            or group[0] != mode_tag
            or group[1] != constant
        ):
            return False
        groups += 1
        after_separator = False
        i += _ATW_TEMPLATE_GROUP_LEN
    return groups >= _ATW_TEMPLATE_MIN_GROUPS and not after_separator


def _atw_active_schedule_block_offsets(raw_body: bytes) -> tuple[int, ...] | None:
    """Return the mask offset of each block in a 38- or 75-byte schedule frame.

    A block is a 6-bit enable mask followed by six slots. 38 bytes (#128,
    #150): ``02`` + one block at offset 1. 75 bytes (#120): ``02`` + two
    blocks at offsets 1 and 38. ``body[38]`` is most likely the second
    block's enable mask (``00`` on #120 because no block-2 slot is enabled),
    not a fixed separator.
    """
    if len(raw_body) == _ATW_ACTIVE_SCHEDULE_LEN:
        return (1,)
    if len(raw_body) == _ATW_ACTIVE_SCHEDULE_TWO_BLOCK_LEN:
        return (1, _ATW_ACTIVE_SCHEDULE_LEN)
    return None


def _atw_schedule_block_is_valid(raw_body: bytes, mask_offset: int) -> bool | None:
    """Validate one schedule block; return whether it has an active slot.

    Returns ``None`` when the block does not match the schedule shape.
    """
    if raw_body[mask_offset] > 0x3F:
        return None
    idle_headers: set[tuple[int, int]] = set()
    has_active_slot = False
    first_slot = mask_offset + 1
    for offset in range(
        first_slot,
        first_slot + _ATW_TEMPLATE_MIN_GROUPS * _ATW_TEMPLATE_GROUP_LEN,
        _ATW_TEMPLATE_GROUP_LEN,
    ):
        tag, val, start_h, start_m, end_h, end_m = raw_body[
            offset : offset + _ATW_TEMPLATE_GROUP_LEN
        ]
        if tag not in _ATW_ACTIVE_SCHEDULE_TAGS or not (0 < val <= 0x50):
            return None
        if not (
            start_h <= 23 and start_m <= 59 and end_h <= 23 and end_m <= 59
        ):
            return None
        if (start_h, start_m, end_h, end_m) == (0, 0, 0, 0):
            if tag not in _ATW_TEMPLATE_MODE_TAGS:
                return None
            idle_headers.add((tag, val))
            if len(idle_headers) > 2:
                return None
        else:
            has_active_slot = True
    return has_active_slot


def _atw_sensors_match_active_schedule_shape(raw_body: bytes) -> bool:
    """Match ATW 0x02 schedule frames (active 02/03/05 slots or all-idle with mask 0x00)."""
    blocks = _atw_active_schedule_block_offsets(raw_body)
    if blocks is None or raw_body[0] != 0x02:
        return False
    has_active_slot = False
    for mask_offset in blocks:
        block_active = _atw_schedule_block_is_valid(raw_body, mask_offset)
        if block_active is None:
            return False
        has_active_slot = has_active_slot or block_active
    # All-idle blocks with mask 0x00 (e.g. #419: slot 1 at 0x18, slots 2-6 at
    # 0x1e, all times 00:00-00:00) are valid disabled schedules; a non-zero
    # enable mask with no active slot remains rejected.
    return has_active_slot or all(raw_body[m] == 0x00 for m in blocks)


def atw_sensors_are_placeholder(raw_body: bytes) -> bool:
    """Return whether an ATW sensor frame is a known non-telemetry template."""
    raw = bytes(raw_body)
    return (
        raw == _ATW_PLACEHOLDER_SENSORS_BODY
        or _atw_sensors_match_template_shape(raw)
        or _atw_sensors_match_active_schedule_shape(raw)
    )


_ENERGY_COUNTER_SENTINEL = 0xFFFFFFFF


def valid_energy_counter(value: int) -> bool:
    """Return whether a 32-bit cumulative energy counter is a real reading.

    Shared by ATW 0x10 and MQTT 0x04 (#129, #232): ``0`` (uninitialised) and
    ``0xFFFFFFFF`` (absent) are sentinels. Publishing either to a
    TOTAL_INCREASING sensor would record a meter reset or a ~4.29e9 kWh spike,
    so callers skip the field: it keeps whatever the base status carries
    (``None``/unknown after a fresh poll or 0x01 push decode, the last valid
    value when overlaying an existing snapshot). Unknown is safe: HA
    statistics ignore it and the next valid reading is not a reset.
    """
    return 0 < value < _ENERGY_COUNTER_SENTINEL


def _atw_unit_s8(raw_byte: int) -> float | None:
    """Decode a signed 8-bit °C byte from ATW subtype 0x10/0x04 (0x7F = absent)."""
    if raw_byte == _ATW_UNIT_SENSOR_DISCONNECTED:
        return None
    return float(raw_byte - 256 if raw_byte > 127 else raw_byte)


def mask_atw_unit_params_serial(body: bytes | bytearray) -> bytes:
    """Return a 0x10 body with body[96:] set to zero, length kept.

    body[96:] holds string blocks with the unit serial. No decoded field is
    there. A body of 96 bytes or fewer is returned unchanged.
    """
    masked = bytearray(body)
    start = ATW_UNIT_PARAMS_MASK_START
    if len(masked) > start:
        masked[start:] = bytes(len(masked) - start)
    return bytes(masked)


def apply_atw_unit_params(
    unit_body: bytes | bytearray,
    status: ITSStatus,
    sensors: ITSSensors,
) -> tuple[ITSStatus, ITSSensors]:
    """Overlay hardware-validated ATW subtype 0x10 telemetry onto status/sensors."""
    # raw_body reaches diagnostics: never keep the serial area.
    body = mask_atw_unit_params_serial(unit_body)
    if len(body) < ATW_UNIT_PARAMS_MIN_LEN or body[0] != ATW_UNIT_PARAMS_SUBTYPE:
        return status, sensors

    comp_frq = body[1]
    raw_pressure_l = (body[45] << 8) | body[46]
    status_updates: dict[str, Any] = {
        "comp_frq": comp_frq,
        "comp_running": comp_frq > 0,
        "pump_outdoor": bool(body[33] & 0x40),  # fgPumpOOn (Lua L4664)
        "exv_drg": (body[20] << 8) | body[21],
        "pressure_h": (body[43] << 8) | body[44],
        "pressure_l": None if raw_pressure_l == 0xFFFF else raw_pressure_l,
        # Matched to the wired controller in two paired captures (#341, #366)
        # and, for [3], [17] and [49], to a Sinum RS-485 reference (#118).
        # midea-local reads the fan at [4] and the capacity as one byte at
        # [58]; the hardware shows [3] x 10 and a u16 at [58..59] / 100 kW.
        "fan_speed_rpm": body[3] * 10,
        "comp_current": body[17],
        "comp_target_frq": body[49],
    }
    capacity = (body[58] << 8) | body[59]
    status_updates["unit_capacity_kw"] = capacity / 100 if capacity != 0xFFFF else None
    # Instantaneous electrical & renewable power (T_0000_C3_171H120F.lua L4732-4734,
    # 0.01 kW; corroborated on #120/#132 standby 0.05/0.00 kW and #118 running 0.78/4.26 kW).
    if len(body) > 84:
        raw_power = (body[83] << 8) | body[84]
        status_updates["instant_power_kw"] = (
            raw_power / 100 if raw_power != 0xFFFF else None
        )
    if len(body) > 86:
        raw_renew = (body[85] << 8) | body[86]
        status_updates["instant_renew_power_kw"] = (
            raw_renew / 100 if raw_renew != 0xFFFF else None
        )
    # Sentinel counters (0 / 0xFFFFFFFF) keep the previous value (#232).
    if len(body) >= ATW_UNIT_PARAMS_ENERGY_MIN_LEN:
        total_kwh = int.from_bytes(body[67:71], "big")
        if valid_energy_counter(total_kwh):
            status_updates["total_kwh"] = total_kwh
    if len(body) >= ATW_UNIT_PARAMS_THERMAL_ENERGY_MIN_LEN:
        total_thermal = int.from_bytes(body[71:75], "big")
        if valid_energy_counter(total_thermal):
            status_updates["total_thermal_kwh"] = total_thermal

    sensor_updates: dict[str, Any] = {
        "t3_temp": _atw_unit_s8(body[7]),
        "t4_temp": _atw_unit_s8(body[8]),
        "tp_temp": _atw_unit_s8(body[9]),
        "twin_temp": _atw_unit_s8(body[10]),
        "twout_temp": _atw_unit_s8(body[11]),
        "odu_voltage": (body[18] << 8) | body[19],
        "t1_temp": _atw_unit_s8(body[34]),
        "t2_temp": _atw_unit_s8(body[36]),
        "t2b_temp": _atw_unit_s8(body[37]),
        "suction_temp": _atw_unit_s8(body[47]),
        "dc_current": body[50],
        "dc_voltage": body[51] * 10,
        "tf_temp": _atw_unit_s8(body[52]),
        "water_flow": (body[55] << 8) | body[56],
        "raw_body": body,
    }
    if sensors.th_temp is None and not _atw_reports_no_dhw(status):
        tank = _atw_unit_s8(body[38])
        if tank is not None:
            sensor_updates["th_temp"] = tank

    return (
        dataclasses.replace(status, **status_updates),
        dataclasses.replace(sensors, **sensor_updates),
    )


def apply_atw_hmi_params(
    hmi_body: bytes | bytearray,
    status: ITSStatus,
    *,
    live: bool = True,
) -> ITSStatus:
    """Overlay verified ATW subtype 0x0A compressor run hours onto status.

    ``live`` False (a reused or retained frame) applies only the cumulative
    run-hours counter and clears the compressor run time in minutes.
    """
    body = bytes(hmi_body)
    if len(body) < ATW_HMI_PARAMS_MIN_LEN or body[0] != ATW_HMI_PARAMS_SUBTYPE:
        return status
    updates: dict[str, Any] = {}
    comp_total_run_hours = (body[4] << 8) | body[5]
    # TOTAL_INCREASING sensor: 0 and 0xFFFF are not readings (#234). Keep the
    # previous value, as the 0x10 energy counters do.
    if valid_u16_counter(comp_total_run_hours):
        updates["comp_total_run_hours"] = comp_total_run_hours
    # COMP. RUN TIME in minutes (#341, #366: 3620 and 3694 MIN on the
    # controller). A run timer, not a lifetime counter: 0 is a reading, and
    # when it resets is not known. Unknown on a reused or retained frame (a
    # push rebuild starts from the cached snapshot) and on 0xFFFF.
    comp_run_minutes = (body[2] << 8) | body[3]
    updates["comp_run_minutes"] = (
        comp_run_minutes if live and comp_run_minutes != 0xFFFF else None
    )
    # fanRunTotalTime0 (T_0000_C3_171H120F_2023062601.lua L4507; 3-unit corpus
    # verified: NØRDIS 7239h, Airwell 2515h, Galmet 1392h).
    if len(body) >= 8:
        fan_total_run_hours = (body[6] << 8) | body[7]
        if valid_u16_counter(fan_total_run_hours):
            updates["fan_total_run_hours"] = fan_total_run_hours
    return dataclasses.replace(status, **updates)


def apply_atw_hmi_sensor_run_hours(
    hmi_body: bytes | bytearray,
    sensors: ITSSensors,
) -> ITSSensors:
    """Overlay ATW subtype 0x0A heater lifetime run hours onto ``sensors``.

    Offsets from ``T_0000_C3_171H120F_2023062601.lua`` L4509-4512, corroborated
    across NØRDIS (#120), Airwell (#139) and Galmet (#118): ``[10..11]`` IBH1,
    ``[12..13]`` IBH2, ``[14..15]`` TBH, ``[16..17]`` AHS (u16 BE, 0xFFFF sentinel).
    """
    body = bytes(hmi_body)
    if len(body) < ATW_HMI_PARAMS_MIN_LEN or body[0] != ATW_HMI_PARAMS_SUBTYPE:
        return sensors
    updates: dict[str, Any] = {}
    for field, offset in (
        ("ibh1_total_run_hours", 10),
        ("ibh2_total_run_hours", 12),
        ("tbh_total_run_hours", 14),
        ("ahs_total_run_hours", 16),
    ):
        if len(body) > offset + 1:
            raw = (body[offset] << 8) | body[offset + 1]
            if raw != 0xFFFF:
                updates[field] = raw
    if not updates:
        return sensors
    return dataclasses.replace(sensors, **updates)


def apply_atw_silent(
    silent_body: bytes | bytearray,
    status: ITSStatus,
) -> ITSStatus:
    """Overlay ATW subtype 0x05 Silent/Super-Silent (or short ECO fallback) onto status."""
    body = bytes(silent_body)
    if len(body) < ATW_SILENT_MIN_LEN or body[0] != ATW_SILENT_SUBTYPE:
        return status
    flags = body[1]
    if len(body) < ATW_SILENT_FULL_LEN:
        return _replace_atw_features(
            status,
            eco_mode=bool(flags & 0x01),
            eco_timer=bool(flags & 0x02),
        )
    silent_on = bool(flags & 0x01)
    super_selected = bool(flags & 0x08)
    silent_level = 0 if not silent_on else (2 if super_selected else 1)
    return _replace_atw_features(
        status,
        silent_mode=silent_on,
        silent_level=silent_level,
        silent_super_selected=super_selected,
    )


def apply_atw_eco(
    eco_body: bytes | bytearray,
    status: ITSStatus,
) -> ITSStatus:
    """Overlay ATW subtype 0x07 (or <=6-byte 0x05) ECO state onto status."""
    body = bytes(eco_body)
    if len(body) < ATW_ECO_MIN_LEN or body[0] not in (
        ATW_ECO_SUBTYPE,
        ATW_SILENT_SUBTYPE,
    ):
        return status
    if body[0] == ATW_SILENT_SUBTYPE and len(body) >= ATW_SILENT_FULL_LEN:
        return status
    flags = body[1]
    return _replace_atw_features(
        status,
        eco_mode=bool(flags & 0x01),
        eco_timer=bool(flags & 0x02),
    )


def apply_atw_energy_notify(
    energy_body: bytes | bytearray,
    status: ITSStatus,
    sensors: ITSSensors | None,
    *,
    apply_counters: bool = True,
    apply_outdoor: bool = True,
) -> tuple[ITSStatus, ITSSensors | None]:
    """Overlay verified ATW MQTT 0x04 (C3EnergyBody) fields onto status/sensors.

    The ``body[1]`` status flags always apply. ``apply_counters=False`` keeps
    the energy counters from another source (#314, ``OverlayContext.counter_source``).
    ``apply_outdoor=False`` keeps t4 from the polled 0x10 frame, which is
    fresher than a 0x04 frame that comes only on a change.
    """
    body = bytes(energy_body)
    if len(body) < ATW_ENERGY_NOTIFY_MIN_LEN or body[0] != ATW_ENERGY_NOTIFY_SUBTYPE:
        return status, sensors

    status_updates: dict[str, Any] = {}
    if apply_counters:
        total_kwh = (body[2] << 24) | (body[3] << 16) | (body[4] << 8) | body[5]
        if valid_energy_counter(total_kwh):
            status_updates["total_kwh"] = total_kwh
        total_thermal = (body[6] << 24) | (body[7] << 16) | (body[8] << 8) | body[9]
        if valid_energy_counter(total_thermal):
            status_updates["total_thermal_kwh"] = total_thermal
    flags = body[ATW_ENERGY_NOTIFY_FLAGS_INDEX]
    status_updates["ibh_running"] = bool(flags & ATW_ENERGY_FLAG_IBH)
    status = dataclasses.replace(status, **status_updates)
    status = _replace_atw_features(
        status,
        operation_flags=flags,
        dhw_active=bool(flags & ATW_ENERGY_FLAG_DHW),
        tbh_running=bool(flags & ATW_ENERGY_FLAG_TBH),
    )

    outdoor = _atw_unit_s8(body[10])
    sensor_updates: dict[str, Any] = {}
    if apply_outdoor and sensors is not None:
        if outdoor is not None:
            sensor_updates["t4_temp"] = outdoor
        # body[156] = voltage0 (T_0000_C3_171H120F_2023062601.lua L4363;
        # observed 232-240 V on #129 Hyundai HPSI-Split).
        if len(body) > _ENERGY_VOLTAGE_INDEX:
            voltage = body[_ENERGY_VOLTAGE_INDEX]
            if 0 < voltage < 0xFF:
                sensor_updates["odu_voltage"] = voltage
    if sensor_updates and sensors is not None:
        sensors = dataclasses.replace(sensors, **sensor_updates)

    return status, sensors


_ENERGY_COUNTER_SLICES = (slice(2, 6), slice(6, 10))
_ENERGY_OUTDOOR_INDEX = 10
_ENERGY_VOLTAGE_INDEX = 156


def merge_atw_energy_notify(previous: bytes | None, new: bytes) -> bytes:
    """Return ``new`` with invalid fields carried over from ``previous`` (#129, #225).

    A 0x04 push can carry sentinels (0xFFFFFFFF / 0 counters, 0x7F outdoor)
    for individual fields. ``apply_atw_energy_notify`` skips those, so keeping
    only the latest literal frame would lose the last valid value once the
    snapshot is re-derived. The energy ledger (``push_energy.EnergyLedger``,
    through ``AtwPushEnergy``) keeps this merged frame (the
    latest valid value of each field; a counter that
    ``guard_retained_energy_counters`` blocked keeps the earlier value, or
    stays the invalid sentinel when there was none) separately and passes it to
    ``build_snapshot(energy_notify=...)``; ``raw_frames[0x04]`` stays the
    literal last frame for diagnostics.
    """
    if (
        previous is None
        or len(previous) < ATW_ENERGY_NOTIFY_MIN_LEN
        or previous[0] != ATW_ENERGY_NOTIFY_SUBTYPE
        or len(new) < ATW_ENERGY_NOTIFY_MIN_LEN
        or new[0] != ATW_ENERGY_NOTIFY_SUBTYPE
    ):
        return bytes(new)
    merged = bytearray(new)
    for counter in _ENERGY_COUNTER_SLICES:
        if not valid_energy_counter(int.from_bytes(new[counter], "big")):
            merged[counter] = previous[counter]
    if _atw_unit_s8(new[_ENERGY_OUTDOOR_INDEX]) is None:
        merged[_ENERGY_OUTDOOR_INDEX] = previous[_ENERGY_OUTDOOR_INDEX]
    if (
        len(new) > _ENERGY_VOLTAGE_INDEX
        and len(previous) > _ENERGY_VOLTAGE_INDEX
        and new[_ENERGY_VOLTAGE_INDEX] in (0, 0xFF)
    ):
        merged[_ENERGY_VOLTAGE_INDEX] = previous[_ENERGY_VOLTAGE_INDEX]
    return bytes(merged)


# The ATW 0x04 counters, by ITSStatus field (#334).
_ENERGY_COUNTERS = (("total_kwh", slice(2, 6)), ("total_thermal_kwh", slice(6, 10)))
_INVALID_COUNTER = b"\xff\xff\xff\xff"


def guard_retained_energy_counters(
    frame: bytes,
    *,
    total_kwh: float | None,
    total_thermal_kwh: float | None,
    merged: bytes | None = None,
) -> tuple[bytes, tuple[tuple[str, int, float], ...]]:
    """Keep the counters in use when a retained 0x04 frame is lower (#334).

    Call this only for a *retained* frame (an MQTT broker replay). Each
    counter that is valid but lower than the counter in use is replaced by
    the invalid sentinel ``0xFFFFFFFF``. ``merge_atw_energy_notify`` then
    keeps the previous valid value, and ``apply_atw_energy_notify`` skips it,
    so the counter in use stays through every later snapshot rebuild. The
    status flags and t4 are not changed.

    A live frame is never guarded, so a real meter reset (a replaced or reset
    controller) shows on its first live frame. If a reconnect replays the
    retained post-reset frame first, the old higher value stays until that
    next live frame.

    ``merged`` is the merged 0x04 state (``merge_atw_energy_notify``). The
    counter in use is the higher of the published counter and its valid
    merged value (#344): while the counter source is not latched, the 0x04
    counters are not published, but a replay must still not lower the
    latest live value that a later "push" latch publishes.

    Returns the guarded frame and ``(field, ignored value, value in use)``
    for each ignored counter.
    """
    if len(frame) < ATW_ENERGY_NOTIFY_MIN_LEN or frame[0] != ATW_ENERGY_NOTIFY_SUBTYPE:
        return bytes(frame), ()
    in_use: dict[str, float | None] = {
        "total_kwh": total_kwh,
        "total_thermal_kwh": total_thermal_kwh,
    }
    if (
        merged is not None
        and len(merged) >= ATW_ENERGY_NOTIFY_MIN_LEN
        and merged[0] == ATW_ENERGY_NOTIFY_SUBTYPE
    ):
        for name, part in _ENERGY_COUNTERS:
            kept = int.from_bytes(merged[part], "big")
            current = in_use[name]
            if valid_energy_counter(kept) and (current is None or kept > current):
                in_use[name] = kept
    guarded = bytearray(frame)
    ignored: list[tuple[str, int, float]] = []
    for name, part in _ENERGY_COUNTERS:
        value = int.from_bytes(frame[part], "big")
        current = in_use[name]
        if current is not None and valid_energy_counter(value) and value < current:
            guarded[part] = _INVALID_COUNTER
            ignored.append((name, value, current))
    return bytes(guarded), tuple(ignored)


class AtwPushEnergy:
    """ATW semantics of the MQTT 0x04 energy frame (``PushEnergyRules``, #348)."""

    subtype = ATW_ENERGY_NOTIFY_SUBTYPE
    min_len = ATW_ENERGY_NOTIFY_MIN_LEN

    def merge(self, previous: bytes | None, frame: bytes) -> bytes:
        return merge_atw_energy_notify(previous, frame)

    def guard_retained(
        self, frame: bytes, status: ITSStatus, merged: bytes | None
    ) -> tuple[bytes, tuple[tuple[str, int, float], ...]]:
        return guard_retained_energy_counters(
            frame,
            total_kwh=status.total_kwh,
            total_thermal_kwh=status.total_thermal_kwh,
            merged=merged,
        )

    def flags_contradict_status(self, merged: bytes, status: ITSStatus) -> bool:
        """Return True when 0x04 reports Heating Active while all heating zones are OFF (#385).

        Evidence (#129, Hyundai HPSI All-in-One 171H120F):
        - Physical controller observation (2026-12-03): Heating Active (0x04
          body[1] & 0x01) switches OFF with the compressor, before the
          circulation pump overrun ends.
        - 9 of 9 normal shutdowns (2026-12-03..05): 0x04 flags=0x00 arrived
          before the polled 0x01 reported zone1_power=False.
        - Dropped shutdown notifications (2026-12-02 and 2026-12-05): fresh
          0x01 polls showed zone1_power=False for 15m 22s and 19m 49s while
          0x04 stayed 0x01, until the next periodic top-of-hour 0x04 resynced.

        Does NOT cross-check:
        - heating zones ON + heating_active OFF: normal during startup (~3-4 min)
          and internal compressor pauses (12-16 min observed on 2026-12-05).
        - dhw_power OFF + dhw_active / ibh_running ON: scheduled DHW disinfection
          runs with normal dhw_power OFF (#129).
        """
        if len(merged) < self.min_len or merged[0] != self.subtype:
            return False
        if not (merged[ATW_ENERGY_NOTIFY_FLAGS_INDEX] & ATW_ENERGY_FLAG_HEATING):
            return False
        basic = status.c3_basic
        if not isinstance(basic, C3BasicStatus):
            return False
        return not basic.zone1_power and not basic.zone2_power


ATW_PUSH_ENERGY = AtwPushEnergy()


_ATW_UNIT_COUNTER_FIELDS = ("total_kwh", "total_thermal_kwh")
# Live 0x10 values (#366) that a counters-only overlay clears: a push rebuild
# starts from the cached snapshot, and these must not show the setup poll's
# value as a current reading (P2).
# Live 0x10 fields that must be cleared on the counters-only path (reused 0x10
# or phone-app push rebuild) so a stale setup-poll value is never republished
# as a current reading (P2, #372).
_ATW_UNIT_LIVE_STATUS_FIELDS = (
    "comp_frq",
    "comp_running",
    "exv_drg",
    "pressure_h",
    "pressure_l",
    "fan_speed_rpm",
    "comp_current",
    "comp_target_frq",
    "unit_capacity_kw",
    "instant_power_kw",
    "instant_renew_power_kw",
)
_ATW_UNIT_LIVE_SENSOR_FIELDS = (
    "t3_temp",
    "t4_temp",
    "tp_temp",
    "twin_temp",
    "twout_temp",
    "odu_voltage",
    "t1_temp",
    "t2_temp",
    "t2b_temp",
    "suction_temp",
    "dc_current",
    "dc_voltage",
    "tf_temp",
    "water_flow",
)

# Optional subtypes the coordinator probes on ATW units (#120, #139, #188).
_ATW_UNIT_PARAMS_PROBE = OptionalProbe(
    subtype=ATW_UNIT_PARAMS_SUBTYPE,
    label="unit parameters",
    min_len=ATW_UNIT_PARAMS_MIN_LEN,
    sanitize=mask_atw_unit_params_serial,
    fetcher="query_atw_unit_params",
    capability="atw_unit_params",
    diagnostics_key="0x10_unit_params",
)
_ATW_HMI_PARAMS_PROBE = OptionalProbe(
    subtype=ATW_HMI_PARAMS_SUBTYPE,
    label="HMI parameters",
    min_len=ATW_HMI_PARAMS_MIN_LEN,
    requires=ATW_UNIT_PARAMS_SUBTYPE,
    fetcher="query_atw_hmi_params",
    capability="atw_hmi_params",
    diagnostics_key="0x0a_hmi_params",
)
_ATW_SILENT_PROBE = OptionalProbe(
    subtype=ATW_SILENT_SUBTYPE,
    label="silent",
    min_len=ATW_SILENT_MIN_LEN,
    fetcher="query_atw_silent",
    capability="atw_silent",
    diagnostics_key="0x05_silent",
)
_ATW_ECO_PROBE = OptionalProbe(
    subtype=ATW_ECO_SUBTYPE,
    label="eco",
    min_len=ATW_ECO_MIN_LEN,
    fetcher="query_atw_eco",
    capability="atw_eco",
    diagnostics_key="0x07_eco",
)
# Every optional subtype the ATW dialect can ask for (#348): the coordinator
# reports a session probe outcome for each one after every poll.
ATW_PROBE_CATALOGUE: tuple[OptionalProbe, ...] = (
    _ATW_UNIT_PARAMS_PROBE,
    _ATW_HMI_PARAMS_PROBE,
    _ATW_SILENT_PROBE,
    _ATW_ECO_PROBE,
)
# A confirmed 0x10 (and its 0x0A run hours) that a poll did not ask for is
# reused from the last poll in HA-primary mode (#314); the overlay then
# applies only its cumulative counters (``OverlayContext.reused_subtypes``).
_ATW_REUSABLE_SUBTYPES = (ATW_UNIT_PARAMS_SUBTYPE, ATW_HMI_PARAMS_SUBTYPE)


def atw_reusable_subtypes(*, regular_polling: bool) -> tuple[int, ...]:
    """Return the ATW subtypes a poll may reuse without asking again (#314, #348).

    Only in HA-primary mode (``regular_polling``): there the reused frame is
    at most one poll interval old and gives only its counters. Phone app
    mode keeps the rule before #314 (no reuse).
    """
    return _ATW_REUSABLE_SUBTYPES if regular_polling else ()


def atw_optional_probes(
    status: ITSStatus, raw_frames: Mapping[int, bytes]
) -> tuple[OptionalProbe, ...]:
    """Return the optional ATW subtypes to query this poll, in order.

    - 0x10 unit parameters only when the 0x02 frame is a non-telemetry
      schedule template (#120), then 0x0A HMI parameters only once this
      poll has a 0x10 frame (fresh or transient fallback).
    - 0x05 Silent and 0x07 ECO only when the status matches the C3 basic
      layout (#139/#188).
    """
    probes: list[OptionalProbe] = []
    if atw_sensors_are_placeholder(raw_frames.get(0x02, b"")):
        probes += (_ATW_UNIT_PARAMS_PROBE, _ATW_HMI_PARAMS_PROBE)
    if status.c3_basic is not None:
        probes += (_ATW_SILENT_PROBE, _ATW_ECO_PROBE)
    return tuple(probes)


def apply_atw_overlays(
    status: ITSStatus,
    sensors: ITSSensors | None,
    raw_frames: Mapping[int, bytes],
    *,
    retained_subtypes: bool,
    energy_notify: bytes | None,
    context: OverlayContext | None = None,
) -> tuple[ITSStatus, ITSSensors | None]:
    """Apply the ATW optional subtype overlay chain (order documented in build_snapshot).

    ``context`` (#314, HA-primary mode; None keeps the rule before #314):

    - ``regular_polling``: a retained 0x10 frame is at most one poll
      interval old, so a push re-applies all of it (compressor, pressures,
      EXV), not only the counters.
    - ``reused_subtypes``: a 0x10 frame that the poll reused without asking
      again gives only its counters, never live telemetry (that would hide
      the fresh 0x02 values). A reused 0x0A gives only its run-hours
      counter, not the run time in minutes.
    - ``counter_source`` (the latched session source): "poll" means the 0x10
      counters, and the 0x04 frame sets only its flags (and t4 only when the
      0x10 t4 is absent). "push" means the 0x04 counters, and 0x10 sets no
      counters. "undecided" means no counters from 0x04. One source per unit
      and session, so a TOTAL_INCREASING counter never alternates between
      two sources (a false meter reset in HA statistics).
    """
    ctx = context or OverlayContext()
    source = ctx.counter_source
    unit_body = raw_frames.get(ATW_UNIT_PARAMS_SUBTYPE)
    if unit_body is not None:
        counters_only = ATW_UNIT_PARAMS_SUBTYPE in ctx.reused_subtypes or (
            retained_subtypes and not ctx.regular_polling
        )
        before = {field: getattr(status, field) for field in _ATW_UNIT_COUNTER_FIELDS}
        if counters_only:
            status = _apply_atw_unit_counters(unit_body, status)
            cleared: dict[str, Any] = dict.fromkeys(_ATW_UNIT_LIVE_STATUS_FIELDS)
            status = dataclasses.replace(status, **cleared)
            if sensors is not None:
                if sensors.raw_body[:1] == bytes((ATW_UNIT_PARAMS_SUBTYPE,)):
                    cleared_sensors: dict[str, Any] = dict.fromkeys(
                        _ATW_UNIT_LIVE_SENSOR_FIELDS
                    )
                    sensors = dataclasses.replace(sensors, **cleared_sensors)
                elif sensors.suction_temp is not None:
                    sensors = dataclasses.replace(sensors, suction_temp=None)
        elif sensors is not None:
            status, sensors = apply_atw_unit_params(unit_body, status, sensors)
        else:
            status, _ = apply_atw_unit_params(unit_body, status, ITSSensors())
        if source == "push":
            status = dataclasses.replace(status, **before)
    hmi_body = raw_frames.get(ATW_HMI_PARAMS_SUBTYPE)
    if hmi_body is not None:
        hmi_live = ATW_HMI_PARAMS_SUBTYPE not in ctx.reused_subtypes and not (
            retained_subtypes and not ctx.regular_polling
        )
        status = apply_atw_hmi_params(hmi_body, status, live=hmi_live)
        if sensors is not None:
            sensors = apply_atw_hmi_sensor_run_hours(hmi_body, sensors)
    if status.c3_basic is not None:
        silent_body = raw_frames.get(ATW_SILENT_SUBTYPE)
        if silent_body is not None:
            status = (
                _reconcile_retained_silent(silent_body, status)
                if retained_subtypes
                else apply_atw_silent(silent_body, status)
            )
        eco_body = raw_frames.get(ATW_ECO_SUBTYPE)
        if eco_body is not None:
            status = apply_atw_eco(eco_body, status)
    energy_body = (
        energy_notify
        if energy_notify is not None
        else raw_frames.get(ATW_ENERGY_NOTIFY_SUBTYPE)
    )
    if energy_body is not None:
        status, sensors = apply_atw_energy_notify(
            energy_body,
            status,
            sensors,
            apply_counters=source in (None, "push"),
            # On the "poll" source the 0x10 t4 wins; when that frame has no
            # t4 (0x7F), each live 0x04 frame updates t4 between polls.
            apply_outdoor=source != "poll"
            or unit_body is None
            or _atw_unit_s8(unit_body[8]) is None,
        )
    if ctx.energy_flags_stale:
        # After a long MQTT outage the flags may have changed unseen (#315):
        # unknown until the next *live* 0x04 frame (the unit sends one only
        # when a flag changes, so this can take hours, by design). Counters
        # and t4 keep their value.
        status = dataclasses.replace(status, ibh_running=None)
        status = _replace_atw_features(
            status, operation_flags=None, dhw_active=None, tbh_running=None
        )
    return status, sensors


def atw_counter_source_candidate(
    probe_outcomes: Mapping[int, ProbeOutcome],
) -> CounterSource:
    """Propose the ATW energy counter source after a poll (#314). Pure.

    From the 0x10 probe outcome of this poll:

    - confirmed (``supported`` True): "poll" (the 0x10 counters);
    - rejected (``supported`` False): "push" (the 0x04 counters);
    - asked in this poll but still undecided (``supported`` None, e.g. the
      first probe failed without an ApiError): "undecided";
    - not asked in this poll while undecided (the 0x02 frame is not a
      schedule template): "push".

    The health machine latches the result for the session, so it never
    switches. In combined mode the coordinator keeps the latched source in
    entry.data, so a restart does not decide again (#347).
    """
    unit = probe_outcomes.get(ATW_UNIT_PARAMS_SUBTYPE)
    if unit is None or unit.supported is False:
        return "push"
    if unit.supported is True:
        return "poll"
    return "undecided" if unit.requested else "push"


def atw_counter_source_final(probe_outcomes: Mapping[int, ProbeOutcome]) -> bool:
    """Return True when the ATW counter source candidate is final (#344). Pure.

    The 0x10 probe outcome is session-sticky once decided: a confirmed probe
    gives "poll", and a rejected one (``supported`` False: an ApiError or an
    invalid first reply disables the probe for the session) gives "push",
    because 0x10 can never be confirmed later. A not-asked or undecided probe
    could still be asked and confirmed, so that candidate is not final.
    """
    unit = probe_outcomes.get(ATW_UNIT_PARAMS_SUBTYPE)
    return unit is not None and unit.supported is not None


def _apply_atw_unit_counters(unit_body: bytes, status: ITSStatus) -> ITSStatus:
    """Re-apply only the cumulative (TOTAL_INCREASING) counters from a 0x10 frame."""
    full, _ = apply_atw_unit_params(unit_body, status, ITSSensors())
    return dataclasses.replace(
        status,
        **{field: getattr(full, field) for field in _ATW_UNIT_COUNTER_FIELDS},
    )


def _reconcile_retained_silent(silent_body: bytes, status: ITSStatus) -> ITSStatus:
    """Overlay a retained 0x05 frame, letting the current 0x01 Silent bit win.

    0x01 ``body[3] & 0x02`` carries only binary Silent on/off; the level lives
    in 0x05 (#139). With a 0x05 frame from an earlier poll:

    - 0x01 off: Silent off, level 0; keep ``silent_super_selected`` from
      0x05 (bit 3 is retained by the unit even when Silent is off).
    - 0x01 on and 0x05 on: keep the 0x05 level.
    - 0x01 on but 0x05 off: the level is unknown, so the silent fields are
      cleared and entities fall back to ``c3_basic.silent_mode``.
    """
    overlaid = apply_atw_silent(silent_body, status)
    basic = status.c3_basic
    silent_mode = atw_features(overlaid).silent_mode
    if basic is None or silent_mode is None:
        # Short (<= 6-byte) 0x05 ECO fallback or an invalid frame.
        return overlaid
    if not basic.silent_mode:
        return _replace_atw_features(overlaid, silent_mode=False, silent_level=0)
    if silent_mode:
        return overlaid
    return _replace_atw_features(
        overlaid,
        silent_mode=None,
        silent_level=None,
        silent_super_selected=None,
    )


def atw_climate_temp_bounds(
    status: ITSStatus | None, set_mode: int | None
) -> tuple[float, float]:
    """Zone-1 bounds of a read-only/legacy ATW climate (C3 range, else mode defaults)."""
    basic = status.c3_basic if status is not None else None
    if isinstance(basic, C3BasicStatus):
        low, high = (
            basic.zone1_water_range
            if basic.zone1_water_temp
            else (basic.room_min, basic.room_max)
        )
        if 0 < low < high:
            return float(low), float(high)
    return default_climate_temp_bounds(set_mode)


# The water heater's displayed range when the unit reports no valid DHW
# limits: Home Assistant's WaterHeaterEntity default of 110-140 °F in °C.
ATW_DHW_FALLBACK_RANGE = ((110 - 32) / 1.8, (140 - 32) / 1.8)


def atw_dhw_target_range(basic: C3BasicStatus | None) -> tuple[float, float] | None:
    """Device-reported DHW ``(min, max)``, ignoring zeroed or inverted limits."""
    if basic is None or not 0 < basic.dhw_min < basic.dhw_max:
        return None
    return float(basic.dhw_min), float(basic.dhw_max)


def _c3_zone_range(low: float, high: float) -> tuple[float, float]:
    """A C3 basic zone's reported range, or the fallback when zeroed/inverted."""
    if not 0 < low < high:
        return C3_FALLBACK_RANGE
    return low, high


def _c3_controlled_modes(basic: C3BasicStatus) -> tuple[str, ...]:
    # Only Heat/Off can be selected; Cool is listed only to report a unit that
    # is already cooling (mode switching is not validated).
    return (HVAC_OFF, HVAC_HEAT, HVAC_COOL) if basic.is_cooling_mode else HEAT_OFF_MODES


def atw_climate_view(status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
    """Zone-1 climate view for the three ATW regimes.

    * No C3 basic layout: the legacy status-mode view (writes refuse in
      ``plan_atw_write``).
    * C3 basic, control not enabled: modes from the capability bits, read-only
      with the opt-in hint.
    * C3 basic with the opt-in: Heat/Off control of the field the unit writes
      (water target, or the 0.5 °C room target), clamped to its range.
    """
    basic = status.c3_basic if status is not None else None

    def _bounds(set_mode: int | None) -> tuple[float, float]:
        return atw_climate_temp_bounds(status, set_mode)

    if not isinstance(basic, C3BasicStatus):
        return legacy_climate_view(status, _bounds)
    step = 1.0 if basic.zone1_water_temp else 0.5
    if not ctx.c3_basic_control:
        return legacy_climate_view(
            status,
            _bounds,
            hvac_modes=read_only_c3_hvac_modes(
                cap_heat=basic.cap_heat,
                cap_cool=basic.cap_cool,
                zone_power=basic.zone1_power,
                cooling=basic.is_cooling_mode,
            ),
            step=step,
            read_only_reason=ATW_CONTROL_DISABLED,
        )
    # With control enabled the climate shows the field it writes. The option
    # text asks the owner to confirm it matches the app (#124).
    if basic.zone1_water_temp:
        target: float = float(basic.zone1_target)
        low, high = _c3_zone_range(*basic.zone1_water_range)
    else:
        target = basic.room_target
        low, high = _c3_zone_range(basic.room_min, basic.room_max)
    if not basic.zone1_power:
        mode = HVAC_OFF
    else:
        mode = HVAC_COOL if basic.is_cooling_mode else HVAC_HEAT
    return ClimateView(
        hvac_modes=_c3_controlled_modes(basic),
        hvac_mode=mode,
        target_temperature=target,
        target_temperature_step=step,
        min_temp=low,
        max_temp=high,
        supports_target_temperature=True,
        supports_turn_on_off=True,
    )


def atw_zone2_climate_view(status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
    """Zone-2 climate view for dual-zone ATW units (#151).

    Unavailable unless the C3 basic status reports ``double_zone``; read-only
    without the opt-in; with it, Heat/Off and (water-mode) target control.
    """
    basic = status.c3_basic if status is not None else None
    if not isinstance(basic, C3BasicStatus):
        return NO_ZONE2_VIEW
    control = ctx.c3_basic_control
    if control:
        modes = _c3_controlled_modes(basic)
    else:
        modes = read_only_c3_hvac_modes(
            cap_heat=basic.cap_heat,
            cap_cool=basic.cap_cool,
            zone_power=basic.zone2_power,
            cooling=basic.is_cooling_mode,
        )
    if not basic.zone2_power:
        mode = HVAC_OFF
    else:
        mode = HVAC_COOL if basic.is_cooling_mode else HVAC_HEAT
    low, high = _c3_zone_range(*basic.zone2_water_range)
    writable = control and basic.double_zone
    return ClimateView(
        hvac_modes=modes,
        hvac_mode=mode,
        target_temperature=float(basic.zone2_target) if basic.zone2_water_temp else None,
        target_temperature_step=1.0,
        min_temp=low,
        max_temp=high,
        supports_target_temperature=writable and basic.zone2_water_temp,
        supports_turn_on_off=writable,
        available=basic.double_zone,
        read_only_reason=None if control else ATW_CONTROL_DISABLED,
        settable_hvac_modes=HEAT_OFF_MODES,
    )


def _c3_basic_plan(**changes: Any) -> WritePlan:
    """Plan a C3 basic SET: fresh 0x01 read → validated changes → full write-back."""

    def _encode(body: bytes) -> str:
        current = decode_c3_basic(body)
        if current is None:
            raise ApiError(
                "Status frame is not a recognised C3 basic layout; refusing "
                "to send a control command"
            )
        return build_basic_set(apply_basic_changes(current, **changes))

    return WritePlan.read_modify_write(
        FreshRead(BODY_BASIC, build_c3_query(BODY_BASIC)),
        _encode,
        description=f"c3_basic {changes}",
    )


def _c3_feature_plan(
    body_type: int, on: bool, silent_level: int | None = None
) -> WritePlan:
    """Plan a Silent (0x05) / ECO (0x07) SET that copies the fresh timer schedule.

    ``build_feature_set`` refuses a reply too short to carry the schedule, so
    a short reply aborts the write before any SET is sent.
    """

    def _encode(body: bytes) -> str:
        return build_feature_set(body, on, silent_level=silent_level)

    return WritePlan.read_modify_write(
        FreshRead(body_type, build_c3_query(body_type)),
        _encode,
        description=f"c3_feature 0x{body_type:02x} on={on} level={silent_level}",
    )


def plan_atw_write(command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
    """Plan an ATW (171H120F) write via the standard Midea C3 SET.

    Control is opt-in (``CONF_C3_BASIC_CONTROL``) and needs a status frame that
    matched the C3 basic layout; otherwise C3 intents are refused. ATW units
    never receive the legacy 62-byte ITS frame. Field-level envelope checks
    (Heat-only zone writes, water vs room control, ``cap_dhw``, ranges) run in
    ``apply_basic_changes`` against the fresh status read inside the write
    transaction.
    """
    decoded = ctx.status.c3_basic if ctx.status is not None else None
    basic = (
        decoded
        if ctx.c3_basic_control and isinstance(decoded, C3BasicStatus)
        else None
    )

    def _require_control() -> C3BasicStatus:
        if basic is None:
            raise WriteRefused(C3_CONTROL_DISABLED)
        return basic

    if isinstance(command, SetPowerCommand):
        if basic is None:
            raise ApiError(ATW_LEGACY_WRITE_REFUSED)
        return _c3_basic_plan(zone1_power=command.on)
    if isinstance(command, SetHvacModeCommand):
        if basic is None:
            raise ApiError(ATW_LEGACY_WRITE_REFUSED)
        if command.mode not in ("off", "heat"):
            raise WriteRefused(
                f"{command.mode} is not supported; only Heat and Off can be set"
            )
        return _c3_basic_plan(zone1_power=command.mode == "heat")
    if isinstance(command, SetTargetTemperatureCommand):
        if basic is None:
            raise ApiError(ATW_LEGACY_WRITE_REFUSED)
        # Clamp to the range the controlled climate view shows.
        temp = atw_climate_view(ctx.status, ctx.view_context).clamp(command.temperature)
        if basic.zone1_water_temp:
            return _c3_basic_plan(zone1_water_target=temp)
        return _c3_basic_plan(room_target=temp)
    if isinstance(command, SetBoostCommand):
        raise ApiError(ATW_LEGACY_WRITE_REFUSED)
    if isinstance(command, SetSilentModeCommand):
        if basic is None and command.enabled is None:
            raise ApiError(ATW_LEGACY_WRITE_REFUSED)
        _require_control()
        if command.level is not None:
            return _c3_feature_plan(
                BODY_SILENCE, command.level > 0, silent_level=command.level
            )
        return _c3_feature_plan(BODY_SILENCE, bool(command.enabled))
    if isinstance(command, SetEcoModeCommand):
        _require_control()
        return _c3_feature_plan(BODY_ECO, command.enabled)
    if isinstance(command, SetZoneRunModeCommand):
        zone1_run_mode_setpoint(ctx, command.mode)
        raise ApiError(KJRH120L_ONLY_ZONE1)

    _require_control()
    if isinstance(command, SetDhwPowerCommand):
        return _c3_basic_plan(dhw_power=command.on)
    if isinstance(command, SetDhwTargetCommand):
        # Clamp to the range the water heater shows; apply_basic_changes
        # still refuses a value outside the fresh read's limits.
        low, high = atw_dhw_target_range(basic) or ATW_DHW_FALLBACK_RANGE
        return _c3_basic_plan(dhw_target=max(low, min(command.temperature, high)))
    if isinstance(command, SetFastDhwCommand):
        return _c3_basic_plan(fast_dhw=command.enabled)
    if isinstance(command, SetZonePowerCommand):
        if command.zone == 2:
            return _c3_basic_plan(zone2_power=command.on)
        return _c3_basic_plan(zone1_power=command.on)
    if isinstance(command, SetZoneTargetCommand):
        if command.zone == 2:
            temp = atw_zone2_climate_view(ctx.status, ctx.view_context).clamp(
                command.temperature
            )
            return _c3_basic_plan(zone2_water_target=temp)
        return _c3_basic_plan(zone1_water_target=command.temperature)
    if isinstance(command, SetZoneCurveCommand):
        if command.zone == 2:
            return _c3_basic_plan(zone2_curve=command.enabled)
        return _c3_basic_plan(zone1_curve=command.enabled)
    raise WriteRefused(f"Unsupported command intent: {command!r}")


class AtwAdapter:
    """Dialect adapter for 171H120F air-to-water heat pumps."""

    profile = ModelProfile.ATW
    # 171H120F sends no periodic 0x01 status, only sporadic 0x04 change
    # notifications (#129), so availability follows the MQTT link alone.
    periodic_status_push = False
    accepts_status_push = True
    push_energy: PushEnergyRules | None = ATW_PUSH_ENERGY
    # C3 basic writes are opt-in: validated on one 171H120F variant only.
    offers_c3_basic_control = True
    supports_primary_push = True
    probe_catalogue: tuple[OptionalProbe, ...] = ATW_PROBE_CATALOGUE
    dhw_default_target_range: tuple[float, float] | None = ATW_DHW_FALLBACK_RANGE
    latches_zone1_capability = False
    legacy_silent_flag = True
    polls_extended_telemetry = False

    def build_query(self, subtype: int) -> str:
        return build_c3_query(subtype)

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        return c3_status_read_plan(self)

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        return c3_sensors_read_plan(self)

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        return decode_atw_status(status.raw_body)

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        if atw_sensors_are_placeholder(sensors.raw_body):
            # The template has no telemetry: keep only the frame for
            # diagnostics. Before #341 the firmware versions (device
            # sw_version), water flow and DC values came from it.
            sensors = ITSSensors(raw_body=sensors.raw_body)
        if status is not None and status.box_bottom_temp is not None:
            return dataclasses.replace(sensors, th_temp=status.box_bottom_temp)
        if _atw_reports_no_dhw(status):
            # No DHW tank: never surface a 0x02 byte as one (#138).
            return dataclasses.replace(sensors, th_temp=None)
        return sensors

    def sensors_placeholder(self, raw_0x02: bytes) -> bool | None:
        return atw_sensors_are_placeholder(raw_0x02)

    def observed_zone1(self, status: ITSStatus) -> bool:
        return False

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        return atw_optional_probes(status, raw_frames)

    def reusable_subtypes(self, *, regular_polling: bool) -> tuple[int, ...]:
        return atw_reusable_subtypes(regular_polling=regular_polling)

    def apply_overlays(
        self,
        status: ITSStatus,
        sensors: ITSSensors | None,
        raw_frames: Mapping[int, bytes],
        *,
        retained_subtypes: bool,
        energy_notify: bytes | None,
        context: OverlayContext | None = None,
    ) -> tuple[ITSStatus, ITSSensors | None]:
        return apply_atw_overlays(
            status,
            sensors,
            raw_frames,
            retained_subtypes=retained_subtypes,
            energy_notify=energy_notify,
            context=context,
        )

    def counter_source_candidate(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSource | None:
        return atw_counter_source_candidate(probe_outcomes)

    def counter_source_final(self, probe_outcomes: Mapping[int, ProbeOutcome]) -> bool:
        return atw_counter_source_final(probe_outcomes)

    def describe_variant(self, status: ITSStatus | None) -> str:
        body = bytes(status.raw_body) if status is not None and status.raw_body else b""
        if not body:
            return "atw_unclassified"
        if _is_27_byte_atw_status(body):
            return "atw_27_byte"
        if _is_rotenso_atw_status(body):
            return "atw_rotenso_25_byte"
        return f"atw_{len(body)}_byte"

    def climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        if sensors is None:
            return None
        if sensors.raw_body[:1] == b"\x10" and sensors.twout_temp is not None:
            return sensors.twout_temp
        if atw_sensors_are_placeholder(sensors.raw_body):
            return None
        return sensors.th_temp

    def climate_temp_bounds(
        self, status: ITSStatus | None, set_mode: int | None
    ) -> tuple[float, float]:
        return atw_climate_temp_bounds(status, set_mode)

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return atw_climate_view(status, ctx)

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return atw_zone2_climate_view(status, ctx)

    def is_kjrh120l_dual(
        self, status: ITSStatus | None, zone1_latched: bool
    ) -> bool:
        return False

    def c3_basic(self, status: ITSStatus | None) -> C3BasicStatus | None:
        return status.c3_basic if status is not None else None

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        basic = status.c3_basic
        return float(basic.dhw_target) if isinstance(basic, C3BasicStatus) else None

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        basic = self.c3_basic(status)
        controllable = basic if ctx.c3_basic_control else None
        control = controllable is not None
        double_zone = basic is not None and basic.double_zone
        c3_possible = ctx.c3_basic_control
        zone2_curve = control and double_zone
        fast_dhw = controllable is not None and controllable.cap_dhw
        return EntityCapabilities(
            # Boost has no C3 write; Silent writes need the C3 opt-in.
            boost=EntitySupport(exists=True, possible=True, available=True),
            mute=EntitySupport(
                exists=True, possible=True, available=True, writable=control
            ),
            zone2_climate=EntitySupport(
                exists=double_zone,
                possible=True,
                available=double_zone,
                writable=control and double_zone,
            ),
            dhw_water_heater=EntitySupport(
                exists=basic is not None and basic.cap_dhw,
                possible=True,
                available=basic is not None,
                writable=control,
            ),
            c3_controls=EntitySupport(
                exists=control, possible=c3_possible, available=control, writable=control
            ),
            zone2_curve=EntitySupport(
                exists=zone2_curve,
                possible=c3_possible,
                available=zone2_curve,
                writable=zone2_curve,
            ),
            fast_dhw=EntitySupport(
                exists=fast_dhw, possible=c3_possible, available=control, writable=fast_dhw
            ),
            # The 0x04 push is the only source; it arrives only while the
            # session listens for MQTT push frames (#129). In HA-primary mode
            # an MQTT outage makes only this data unavailable (#315).
            push_operation=EntitySupport(
                exists=ctx.receives_push,
                possible=ctx.receives_push,
                available=ctx.receives_push and ctx.push_live,
            ),
            # On ATW only the 0x04 push carries the IBH bit (#129, #315).
            ibh_running=EntitySupport(
                exists=True, possible=True, available=ctx.push_live
            ),
        )

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_atw_write(command, ctx)
