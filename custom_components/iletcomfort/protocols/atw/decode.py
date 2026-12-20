"""ATW (171H120F) status, sensor-template, and optional-subtype decoders (#110).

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
from typing import Any

from ..codecs import decode_signed_i8, mask_tail_bytes
from ..its import (
    MODE_HEAT,
    MODE_OFF,
    STATUS_MODE_COOL,
    STATUS_MODE_HEAT,
    STATUS_MODE_OFF,
    DialectStatus,
    ITSSensors,
    ITSStatus,
    valid_u16_counter,
)
from .c3_basic import C3BasicStatus, decode_c3_basic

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
_ENERGY_VOLTAGE_INDEX = 156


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
    # Confirmed on one 171H120F unit (#190): flips 0x04 -> 0x0c alongside
    # 0x01 body[1] & 0x20 and a 2 V mains sag when TBH is turned on.
    tbh_running: bool | None = None


@dataclasses.dataclass(frozen=True)
class AtwDialectStatus(DialectStatus):
    """Composed ATW dialect status carried on ``ITSStatus.dialect_status``.

    ATW units use both ``c3_basic`` (standard Midea C3 basic 0x01 layout) and
    ``features`` (0x05 Silent, 0x07 ECO, 0x04 MQTT operation flags). Composing
    them under one ``DialectStatus`` keeps ``ITSStatus`` dialect-agnostic while
    preserving the flat ``atw_*`` + nested ``c3_basic`` diagnostics layout.
    """

    features: AtwFeatureStatus | None = None
    c3_basic: C3BasicStatus | None = None

    def flatten_for_diagnostics(self) -> dict[str, Any]:
        flat: dict[str, Any] = {}
        feat_dict = dataclasses.asdict(self.features) if self.features is not None else None
        for f in dataclasses.fields(AtwFeatureStatus):
            flat[f"atw_{f.name}"] = feat_dict[f.name] if feat_dict is not None else None
        flat["c3_basic"] = (
            dataclasses.asdict(self.c3_basic) if self.c3_basic is not None else None
        )
        return flat


_NO_ATW_FEATURES = AtwFeatureStatus()
_NO_ATW_DIALECT = AtwDialectStatus()


def atw_dialect_status(status: ITSStatus | None) -> AtwDialectStatus:
    """Return the composed ATW dialect status of ``status`` (empty when absent)."""
    if status is None or not isinstance(status.dialect_status, AtwDialectStatus):
        return _NO_ATW_DIALECT
    return status.dialect_status


def atw_c3_basic(status: ITSStatus | None) -> C3BasicStatus | None:
    """Return the C3 basic status of an ATW ``status``, or None."""
    return atw_dialect_status(status).c3_basic


def atw_heating_active(features: AtwFeatureStatus) -> bool | None:
    """Return the 0x04 heating bit (None until a 0x04 frame or after stale flags)."""
    flags = features.operation_flags
    if flags is None:
        return None
    return bool(flags & ATW_ENERGY_FLAG_HEATING)


def atw_features(status: ITSStatus | None) -> AtwFeatureStatus:
    """Return the ATW Silent / ECO fields of ``status`` (all ``None`` when absent)."""
    features = atw_dialect_status(status).features
    return _NO_ATW_FEATURES if features is None else features


def _replace_atw_features(status: ITSStatus, **changes: Any) -> ITSStatus:
    """Return a copy of ``status`` with ``changes`` applied to its ATW fields."""
    current = atw_dialect_status(status)
    features = dataclasses.replace(atw_features(status), **changes)
    new_features = None if features == _NO_ATW_FEATURES else features
    updated = dataclasses.replace(current, features=new_features)
    return dataclasses.replace(
        status,
        dialect_status=None if updated == _NO_ATW_DIALECT else updated,
    )


def _atw_reports_no_dhw(status: ITSStatus | None) -> bool:
    """Return whether the decoded C3 basic status says the unit has no DHW (#138)."""
    basic = atw_c3_basic(status)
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
    # Error code is only known when the frame matches the C3 basic layout
    # (body[23], #129). Non-C3-basic or short ATW frames stay None (P2).
    status.error_code = None
    body_len = len(body)

    if body_len <= ATW_DHW_TANK_TEMP_INDEX:
        return status

    flags = body[ATW_FLAGS_INDEX]
    status.status_flags_raw = flags
    status.pump_system = bool(flags & ATW_SPACE_HEAT_DEMAND_BIT)

    status.set_temperature = body[ATW_DHW_SETPOINT_INDEX]

    basic = decode_c3_basic(body)
    if basic is not None:
        status.dialect_status = AtwDialectStatus(c3_basic=basic)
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
            status.box_bottom_temp = float(
                raw_tank - 256 if raw_tank > 127 else raw_tank
            )
    if basic is not None:
        if basic.zone1_power:
            cooling = basic.is_cooling_mode or (basic.mode == 1 and body[5] == 2)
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
        is_idle = (start_h, start_m, end_h, end_m) == (0, 0, 0, 0)
        if tag not in _ATW_ACTIVE_SCHEDULE_TAGS:
            return None
        if is_idle:
            # Empty unconfigured slots (e.g. Kanion Ecospar 171H120F) encode 03 00 00 00 00 00,
            # idle mode-0x05 slots (e.g. AIWA 171H120F #530) encode 05 18 00 00 00 00,
            # and disabled schedules can retain 3+ distinct per-slot temperatures (#508).
            if not (0 <= val <= 0x50):
                return None
        else:
            if not (0 < val <= 0x50):
                return None
            if not (
                start_h <= 23 and start_m <= 59 and end_h <= 23 and end_m <= 59
            ):
                return None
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
    val = decode_signed_i8(raw_byte, sentinel=_ATW_UNIT_SENSOR_DISCONNECTED)
    return float(val) if val is not None else None


def mask_atw_unit_params_serial(body: bytes | bytearray) -> bytes:
    """Return a 0x10 body with body[96:] set to zero, length kept.

    body[96:] holds string blocks with the unit serial. No decoded field is
    there. A body of 96 bytes or fewer is returned unchanged.
    """
    return mask_tail_bytes(body, ATW_UNIT_PARAMS_MASK_START)


def read_atw_unit_counters(
    unit_body: bytes | bytearray,
) -> tuple[int | None, int | None]:
    """Read valid ``(total_kwh, total_thermal_kwh)`` from an ATW subtype 0x10 frame (#232)."""
    if (
        len(unit_body) < ATW_UNIT_PARAMS_MIN_LEN
        or unit_body[0] != ATW_UNIT_PARAMS_SUBTYPE
    ):
        return None, None
    total_kwh: int | None = None
    if len(unit_body) >= ATW_UNIT_PARAMS_ENERGY_MIN_LEN:
        raw_kwh = int.from_bytes(unit_body[67:71], "big")
        if valid_energy_counter(raw_kwh):
            total_kwh = raw_kwh
    total_thermal: int | None = None
    if len(unit_body) >= ATW_UNIT_PARAMS_THERMAL_ENERGY_MIN_LEN:
        raw_thermal = int.from_bytes(unit_body[71:75], "big")
        if valid_energy_counter(raw_thermal):
            total_thermal = raw_thermal
    return total_kwh, total_thermal


def apply_atw_unit_params(
    unit_body: bytes | bytearray,
    status: ITSStatus,
    sensors: ITSSensors,
    *,
    apply_counters: bool = True,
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
    if apply_counters:
        total_kwh, total_thermal = read_atw_unit_counters(body)
        if total_kwh is not None:
            status_updates["total_kwh"] = total_kwh
        if total_thermal is not None:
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
