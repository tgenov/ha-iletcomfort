"""KJRH-120L status, sensor, and optional-subtype decoding (sn8 17100003)."""

from __future__ import annotations

import dataclasses
from typing import Any

from ..codecs import decode_signed_i8, mask_tail_bytes
from ..its import DialectStatus, ITSSensors, ITSStatus, valid_u16_counter

KJRH120L_POWER_INDEX = 10
KJRH120L_MODE_OFF = 0
KJRH120L_MODE_ON = 1
KJRH120L_DHW_SETPOINT_INDEX = 15
KJRH120L_ZONE1_CAP_INDEX_A = 8
KJRH120L_ZONE1_CAP_INDEX_B = 9
KJRH120L_ZONE1_SETPOINT_INDEX = 12
KJRH120L_DHW_TEMP_MIN = 35
KJRH120L_DHW_TEMP_MAX = 60

# Zone 1 fields in the subtype 0x01 body (write field N lands at body[8 + N]).
KJRH120L_ZONE1_POWER_INDEX = 8  # field 0x00, 1 = on, 0 = off
KJRH120L_RUN_MODE_INDEX = 11  # field 0x03
KJRH120L_RUN_MODE_HEAT = 3
KJRH120L_RUN_MODE_COOL = 2
KJRH120L_RUN_MODE_AUTO = 5
KJRH120L_ZONE1_HEAT_MAX_INDEX = 37
KJRH120L_ZONE1_HEAT_MIN_INDEX = 38
KJRH120L_ZONE1_COOL_MAX_INDEX = 39
KJRH120L_ZONE1_COOL_MIN_INDEX = 40
# Live DHW setpoint bounds (T_0000_C3_17100003.lua L988-1004, int8_t):
# idx 39 -> body[47] (dhw_max_set_temp), idx 40 -> body[48] (dhw_min_set_temp).
KJRH120L_DHW_MAX_INDEX = 47
KJRH120L_DHW_MIN_INDEX = 48
# Fault code (T_0000_C3_17100003_2024011601.lua L1015-1022: idx 42 -> body[50], uint8_t).
KJRH120L_ERROR_CODE_INDEX = 50
KJRH120L_TBH_INDEX = 18  # field 0x0a
KJRH120L_FAST_DHW_INDEX = 19  # field 0x0b
# Zone 1 weather curve (T_0000_C3_17100003.lua L693, L1116-1134):
# body[16] = zone1_curve_state (active), body[79] = zone1_cool_curve_state
# (field 0x35), body[80] = zone1_heat_curve_state (field 0x36).
KJRH120L_ZONE1_CURVE_INDEX = 16
KJRH120L_ZONE1_COOL_CURVE_INDEX = 79
KJRH120L_ZONE1_CURVE_INDEX_B = 80
# Vendor silence_set_state, set while Silent is enabled. body[31] is
# silence_on_state, whether the unit runs quiet right now; a timer window can
# clear it while Silent stays enabled, so it is not used.
KJRH120L_SILENT_SET_INDEX = 21

# Silent: status subtype 0x05 holds the group 02 Silent block, field N at
# body[N - 0x32], so fields 0x3a..0x45 read at body[8..19]. The 2026-12-01
# reply is 21 bytes: the header 05 fe 02 3a 02 45 00 0c (subtype, fe, group
# 02, first field 0x3a, group 02, last field 0x45, count 12 as a big-endian
# u16), the twelve values, then ff. A reply whose header differs is not this
# block: the probe disables itself and a Silent write is refused.
KJRH120L_SILENT_SUBTYPE = 0x05
KJRH120L_SILENT_HEADER = bytes.fromhex("05fe023a0245000c")
KJRH120L_SILENT_ENABLE = 0x3A
KJRH120L_SILENT_LEVEL = 0x3B  # 0 = Silent, 1 = Super silent
KJRH120L_SILENT_TIMER1_ENABLE = 0x3C
KJRH120L_SILENT_TIMER2_ENABLE = 0x41
KJRH120L_SILENT_FIELDS = tuple(range(0x3A, 0x46))
KJRH120L_SILENT_FIELD_OFFSET = 0x32
KJRH120L_SILENT_MIN_LEN = KJRH120L_SILENT_FIELDS[-1] - KJRH120L_SILENT_FIELD_OFFSET + 1
# Timer start/end bytes, read as hour then minute (12,0,15,0 and 22,0,7,0 in
# the capture). Only used to refuse a 0x05 reply that is not a Silent block.
_SILENT_HOUR_FIELDS = (0x3D, 0x3F, 0x42, 0x44)
_SILENT_MINUTE_FIELDS = (0x3E, 0x40, 0x43, 0x45)
_SILENT_HOUR_MAX = 23
_SILENT_MINUTE_MAX = 59

# Outdoor ambient temperature (T4, body[57]) and DHW tank temperature (T5,
# body[49], gated on body[24] dhw_enable) use Lua ``temp`` encoding
# (T_0000_C3_17100003_2024011601.lua L1006, L17097-17108): signed int8
# ``(raw + 60) mod 256`` with ``0x7F`` as the disconnected/fault sentinel.
KJRH120L_DHW_ENABLE_INDEX = 24
KJRH120L_DHW_TANK_TEMP_INDEX = 49
KJRH120L_OUTDOOR_TEMP_INDEX = 57
KJRH120L_TEMP_SENTINEL = 0x7F
KJRH120L_OUTDOOR_TEMP_MIN = -50
KJRH120L_OUTDOOR_TEMP_MAX = 58
KJRH120L_TANK_TEMP_MIN = -20
KJRH120L_TANK_TEMP_MAX = 100

# Subtype 0x10 (unit telemetry, 8-byte header ``10 fe 04 38 <end:u16> <len:u16>``):
# Both captured dual KJRH-120L units anchor at start register 0x0438 (body[8]):
#   - SOLIUS AEROBOX R290 (#413, 247 B): 10 fe 04 38 05 08 00 ee (Tw_out 48 °C)
#   - Inventor MX290-10S (#131, 248 B): 10 fe 04 38 05 09 00 ef (full controller
#     readout matching every offset decoded below).
# Three 32-byte ASCII serial blocks (iduSNCode, oduSNCode, hmiSNCode) start at
# body[140] (T_0000_C3_17100003_2024011601.lua idx 1187..1282, #413).
# Verified across two paired Inventor MX290-10S captures (#131, Dec 08 + Dec 16):
#   - EXV opening: body[26..27] (u16 BE) * 8 (80P, 128P exact)
#   - Cumulative electrical energy: body[114..117] (u32 BE) / 100 (1040.80 vs 1040.76 kWh)
#   - Cumulative thermal energy: body[118..121] (u32 BE) // 100 (2993 vs 2993.01 kWh)
# Fields lacking unambiguous paired confirmation (dc_current body[97],
# instant-vs-hourly power body[130..133]) stay unmapped (P4).
KJRH120L_UNIT_PARAMS_SUBTYPE = 0x10
KJRH120L_HEADER_MARKER = 0xFE
KJRH120L_UNIT_PARAMS_START_INDEX = 0x0438
KJRH120L_UNIT_PARAMS_PREFIX = bytes.fromhex("10fe0438")
KJRH120L_UNIT_PARAMS_HEADER = bytes.fromhex("10fe0438050800ee")
KJRH120L_COMP_FRQ_INDEX = 8
KJRH120L_FAN_SPEED_INDEX = 10
KJRH120L_T3_INDEX = 13
KJRH120L_UNIT_T4_INDEX = 14
KJRH120L_TP_INDEX = 15
KJRH120L_TWIN_INDEX = 16
KJRH120L_TWOUT_INDEX = 17
KJRH120L_COMP_CURRENT_INDEX = 23
KJRH120L_ODU_VOLTAGE_INDEX = 24
KJRH120L_EXV_INDEX = 26
KJRH120L_T1_INDEX = 81
KJRH120L_T2_INDEX = 83
KJRH120L_T2B_INDEX = 84
KJRH120L_BUFFER_TANK_INDEX = 87
KJRH120L_PRESSURE_H_INDEX = 90
KJRH120L_PRESSURE_L_INDEX = 92
KJRH120L_SUCTION_INDEX = 94
KJRH120L_DC_VOLTAGE_INDEX = 98
KJRH120L_TF_INDEX = 99
KJRH120L_WATER_FLOW_INDEX = 102
KJRH120L_UNIT_CAPACITY_INDEX = 105
KJRH120L_TOTAL_KWH_INDEX = 114
KJRH120L_TOTAL_THERMAL_KWH_INDEX = 118
KJRH120L_UNIT_PARAMS_MIN_LEN = KJRH120L_TWOUT_INDEX + 2
KJRH120L_UNIT_PARAMS_MASK_START = 140
_ENERGY_COUNTER_SENTINEL = 0xFFFFFFFF
KJRH120L_WATER_TEMP_MIN = -20
KJRH120L_WATER_TEMP_MAX = 100
KJRH120L_COIL_TEMP_MIN = -40
KJRH120L_COIL_TEMP_MAX = 80
KJRH120L_DISCHARGE_TEMP_MIN = -30
KJRH120L_DISCHARGE_TEMP_MAX = 125
KJRH120L_PLATE_TEMP_MIN = -30
KJRH120L_PLATE_TEMP_MAX = 120

# Live 0x10 fields cleared on a retained rebuild so a stale poll reading is
# never republished (P2, #366, #372).
_KJRH120L_UNIT_LIVE_STATUS_FIELDS = (
    "comp_frq",
    "comp_running",
    "fan_speed_rpm",
    "comp_current",
    "exv_drg",
    "pressure_h",
    "pressure_l",
    "unit_capacity_kw",
)
_KJRH120L_UNIT_LIVE_SENSOR_FIELDS = (
    "t3_temp",
    "tp_temp",
    "twin_temp",
    "twout_temp",
    "odu_voltage",
    "t1_temp",
    "t2_temp",
    "t2b_temp",
    "buffer_tank_temp",
    "suction_temp",
    "dc_voltage",
    "tf_temp",
    "water_flow",
)

# Subtype 0x0A (HMI parameters, 202 B, header ``0a fe 05 0a <end:u16> <len:u16>``):
# Verified against Inventor MX290-10S (#131) wired controller readout:
#   - body[11..12] (u16 BE): comp_run_minutes (8699 MIN)
#   - body[13..14] (u16 BE): comp_total_run_hours (373 h)
#   - body[15..16] (u16 BE): fan_total_run_hours (371 h)
KJRH120L_HMI_PARAMS_SUBTYPE = 0x0A
KJRH120L_HMI_PARAMS_START_INDEX = 0x050A
KJRH120L_HMI_PARAMS_PREFIX = bytes.fromhex("0afe050a")
KJRH120L_COMP_RUN_MINUTES_INDEX = 11
KJRH120L_COMP_RUN_HOURS_INDEX = 13
KJRH120L_FAN_RUN_HOURS_INDEX = 15
KJRH120L_HMI_PARAMS_MIN_LEN = KJRH120L_FAN_RUN_HOURS_INDEX + 3

_KJRH120L_MODES = {0: "Off", 1: "Heat", 2: "Cool", 3: "Auto", 4: "Water Pump"}


def mask_kjrh120l_unit_params_serial(body: bytes | bytearray) -> bytes:
    """Return a KJRH-120L 0x10 body with body[140:] zeroed, length kept."""
    return mask_tail_bytes(body, KJRH120L_UNIT_PARAMS_MASK_START)


def _validate_kjrh120l_block_header(
    body: bytes,
    *,
    prefix: bytes,
    start_index: int,
    min_len: int,
    kind: str,
) -> None:
    """Validate a KJRH-120L ``<sub> fe <start:u16> <end:u16> <len:u16>`` header."""
    if len(body) < min_len or bytes(body[:4]) != prefix:
        raise ValueError(
            f"The heat pump's subtype 0x{prefix[0]:02x} reply does not match "
            f"the KJRH-120L {kind} layout ({len(body)} body bytes)"
        )
    end_index = int.from_bytes(body[4:6], "big")
    payload_len = int.from_bytes(body[6:8], "big")
    if end_index < start_index or payload_len <= 0 or len(body) != 8 + payload_len + 1:
        raise ValueError(
            f"The heat pump's subtype 0x{prefix[0]:02x} reply does not match "
            f"the KJRH-120L {kind} layout ({len(body)} body bytes)"
        )


def validate_kjrh120l_unit_params(body: bytes) -> None:
    """Validate the KJRH-120L subtype 0x10 header and framing (#413, #131).

    Accepts any ``10 fe 04 38 <end:u16> <len:u16>`` reply whose start register
    is ``0x0438`` (anchoring ``body[8..]``) and whose declared payload length
    matches ``len(body) == 8 + payload_len + 1`` (covering both the 247-byte
    SOLIUS #413 and 248-byte Inventor #131 replies). An unexpected layout
    disables the probe for the session rather than decoding wrong offsets.
    """
    _validate_kjrh120l_block_header(
        body,
        prefix=KJRH120L_UNIT_PARAMS_PREFIX,
        start_index=KJRH120L_UNIT_PARAMS_START_INDEX,
        min_len=KJRH120L_UNIT_PARAMS_MIN_LEN,
        kind="unit-parameters",
    )


def validate_kjrh120l_hmi_params(body: bytes) -> None:
    """Validate the KJRH-120L subtype 0x0A header and framing (#131)."""
    _validate_kjrh120l_block_header(
        body,
        prefix=KJRH120L_HMI_PARAMS_PREFIX,
        start_index=KJRH120L_HMI_PARAMS_START_INDEX,
        min_len=KJRH120L_HMI_PARAMS_MIN_LEN,
        kind="HMI-parameters",
    )


def _u16_be(body: bytes, index: int) -> int | None:
    """Read a big-endian uint16 at ``body[index:index+2]``, treating 0xFFFF as None."""
    if len(body) <= index + 1:
        return None
    val = (body[index] << 8) | body[index + 1]
    return None if val == 0xFFFF else val


def _u32_be(body: bytes, index: int) -> int | None:
    """Read a big-endian uint32 at ``body[index:index+4]`` if in bounds."""
    if len(body) <= index + 3:
        return None
    return int.from_bytes(body[index : index + 4], "big")


def _read_kjrh120l_unit_counters(payload: bytes) -> tuple[float | None, int | None]:
    """Read valid ``(total_kwh, total_thermal_kwh)`` from a KJRH-120L 0x10 payload.

    ``0`` (uninitialised) and ``0xFFFFFFFF`` (absent) are rejected so a
    TOTAL_INCREASING energy sensor never records a meter reset or spike (P2).
    """
    total_kwh: float | None = None
    raw_elec = _u32_be(payload, KJRH120L_TOTAL_KWH_INDEX)
    if raw_elec is not None and 0 < raw_elec < _ENERGY_COUNTER_SENTINEL:
        total_kwh = round(raw_elec / 100, 2)
    total_thermal: int | None = None
    raw_therm = _u32_be(payload, KJRH120L_TOTAL_THERMAL_KWH_INDEX)
    if raw_therm is not None and 0 < raw_therm < _ENERGY_COUNTER_SENTINEL:
        # ``total_thermal_kwh`` is an int field; floor keeps it monotonic.
        total_thermal = raw_therm // 100
    return total_kwh, total_thermal


def apply_kjrh120l_unit_params(
    status: ITSStatus,
    sensors: ITSSensors | None,
    unit_body: bytes | None,
    *,
    retained: bool,
) -> tuple[ITSStatus, ITSSensors | None]:
    """Overlay hardware-verified KJRH-120L 0x10 telemetry onto status & sensors.

    ``retained`` (a push rebuild) clears live 0x10 fields so a stale poll
    reading is never carried forward from a cached snapshot (P2, #366, #372),
    while preserving cumulative lifetime energy counters (matching ATW 0x10
    and KJRH-120L 0x0A lifetime run hours).
    """
    if unit_body is None:
        return status, sensors
    body = bytes(unit_body)
    if retained:
        cleared_status_fields: dict[str, Any] = dict.fromkeys(
            _KJRH120L_UNIT_LIVE_STATUS_FIELDS
        )
        try:
            validate_kjrh120l_unit_params(body)
        except ValueError:
            pass
        else:
            total_kwh, total_thermal = _read_kjrh120l_unit_counters(body[:-1])
            if total_kwh is not None:
                cleared_status_fields["total_kwh"] = total_kwh
            if total_thermal is not None:
                cleared_status_fields["total_thermal_kwh"] = total_thermal
        cleared_status = dataclasses.replace(status, **cleared_status_fields)
        if sensors is None:
            return cleared_status, None
        cleared_sensor_fields: dict[str, Any] = dict.fromkeys(
            _KJRH120L_UNIT_LIVE_SENSOR_FIELDS
        )
        return cleared_status, dataclasses.replace(sensors, **cleared_sensor_fields)
    try:
        validate_kjrh120l_unit_params(body)
    except ValueError:
        return status, sensors
    # Exclude the 1-byte trailing terminator (0xFF, or 0x00 after body[140:]
    # masking) so optional bounds checks on shorter valid frames never read it.
    payload = body[:-1]

    status_updates: dict[str, Any] = dict.fromkeys(_KJRH120L_UNIT_LIVE_STATUS_FIELDS)
    raw_frq = payload[KJRH120L_COMP_FRQ_INDEX]
    if raw_frq != 0xFF:
        status_updates["comp_frq"] = raw_frq
        status_updates["comp_running"] = raw_frq > 0
    raw_fan = payload[KJRH120L_FAN_SPEED_INDEX]
    if raw_fan != 0xFF:
        status_updates["fan_speed_rpm"] = raw_fan * 10
    if len(payload) > KJRH120L_COMP_CURRENT_INDEX:
        raw_cur = payload[KJRH120L_COMP_CURRENT_INDEX]
        if raw_cur != 0xFF:
            status_updates["comp_current"] = raw_cur
    exv_raw = _u16_be(payload, KJRH120L_EXV_INDEX)
    if exv_raw is not None:
        status_updates["exv_drg"] = exv_raw * 8
    status_updates["pressure_h"] = _u16_be(payload, KJRH120L_PRESSURE_H_INDEX)
    status_updates["pressure_l"] = _u16_be(payload, KJRH120L_PRESSURE_L_INDEX)
    capacity = _u16_be(payload, KJRH120L_UNIT_CAPACITY_INDEX)
    if capacity is not None:
        status_updates["unit_capacity_kw"] = capacity / 100
    total_kwh, total_thermal = _read_kjrh120l_unit_counters(payload)
    if total_kwh is not None:
        status_updates["total_kwh"] = total_kwh
    if total_thermal is not None:
        status_updates["total_thermal_kwh"] = total_thermal
    status = dataclasses.replace(status, **status_updates)

    if sensors is None:
        return status, None

    sensor_updates: dict[str, Any] = dict.fromkeys(_KJRH120L_UNIT_LIVE_SENSOR_FIELDS)
    sensor_updates.update(
        {
            "t3_temp": _decode_kjrh120l_temp(
                payload[KJRH120L_T3_INDEX],
                min_temp=KJRH120L_COIL_TEMP_MIN,
                max_temp=KJRH120L_COIL_TEMP_MAX,
            ),
            "tp_temp": _decode_kjrh120l_temp(
                payload[KJRH120L_TP_INDEX],
                min_temp=KJRH120L_DISCHARGE_TEMP_MIN,
                max_temp=KJRH120L_DISCHARGE_TEMP_MAX,
            ),
            "twin_temp": _decode_kjrh120l_temp(
                payload[KJRH120L_TWIN_INDEX],
                min_temp=KJRH120L_WATER_TEMP_MIN,
                max_temp=KJRH120L_WATER_TEMP_MAX,
            ),
            "twout_temp": _decode_kjrh120l_temp(
                payload[KJRH120L_TWOUT_INDEX],
                min_temp=KJRH120L_WATER_TEMP_MIN,
                max_temp=KJRH120L_WATER_TEMP_MAX,
            ),
        }
    )
    if sensors.t4_temp is None:
        t4 = _decode_kjrh120l_temp(
            payload[KJRH120L_UNIT_T4_INDEX],
            min_temp=KJRH120L_OUTDOOR_TEMP_MIN,
            max_temp=KJRH120L_OUTDOOR_TEMP_MAX,
        )
        if t4 is not None:
            sensor_updates["t4_temp"] = t4
    sensor_updates["odu_voltage"] = _u16_be(payload, KJRH120L_ODU_VOLTAGE_INDEX)
    for field_name, idx, lo, hi in (
        ("t1_temp", KJRH120L_T1_INDEX, KJRH120L_WATER_TEMP_MIN, KJRH120L_WATER_TEMP_MAX),
        ("t2_temp", KJRH120L_T2_INDEX, KJRH120L_PLATE_TEMP_MIN, KJRH120L_PLATE_TEMP_MAX),
        ("t2b_temp", KJRH120L_T2B_INDEX, KJRH120L_PLATE_TEMP_MIN, KJRH120L_PLATE_TEMP_MAX),
        (
            "buffer_tank_temp",
            KJRH120L_BUFFER_TANK_INDEX,
            KJRH120L_WATER_TEMP_MIN,
            KJRH120L_WATER_TEMP_MAX,
        ),
        ("suction_temp", KJRH120L_SUCTION_INDEX, KJRH120L_COIL_TEMP_MIN, KJRH120L_COIL_TEMP_MAX),
        ("tf_temp", KJRH120L_TF_INDEX, KJRH120L_PLATE_TEMP_MIN, KJRH120L_PLATE_TEMP_MAX),
    ):
        if len(payload) > idx:
            sensor_updates[field_name] = _decode_kjrh120l_temp(
                payload[idx], min_temp=lo, max_temp=hi
            )
    if len(payload) > KJRH120L_DC_VOLTAGE_INDEX:
        raw_dc_v = payload[KJRH120L_DC_VOLTAGE_INDEX]
        if raw_dc_v != 0xFF:
            sensor_updates["dc_voltage"] = raw_dc_v * 10
    sensor_updates["water_flow"] = _u16_be(payload, KJRH120L_WATER_FLOW_INDEX)

    return status, dataclasses.replace(sensors, **sensor_updates)


def apply_kjrh120l_hmi_params(
    status: ITSStatus,
    hmi_body: bytes | None,
    *,
    live: bool,
) -> ITSStatus:
    """Overlay hardware-verified KJRH-120L 0x0A compressor & fan run times (#131).

    ``live`` False (a retained push rebuild) keeps cumulative lifetime counters
    and clears the live compressor run-minutes timer (P2).
    """
    if hmi_body is None:
        return status
    body = bytes(hmi_body)
    try:
        validate_kjrh120l_hmi_params(body)
    except ValueError:
        return status
    updates: dict[str, Any] = {}
    comp_run_minutes = _u16_be(body, KJRH120L_COMP_RUN_MINUTES_INDEX)
    updates["comp_run_minutes"] = comp_run_minutes if live else None
    comp_hours = (body[KJRH120L_COMP_RUN_HOURS_INDEX] << 8) | body[
        KJRH120L_COMP_RUN_HOURS_INDEX + 1
    ]
    if valid_u16_counter(comp_hours):
        updates["comp_total_run_hours"] = comp_hours
    fan_hours = (body[KJRH120L_FAN_RUN_HOURS_INDEX] << 8) | body[
        KJRH120L_FAN_RUN_HOURS_INDEX + 1
    ]
    if valid_u16_counter(fan_hours):
        updates["fan_total_run_hours"] = fan_hours
    return dataclasses.replace(status, **updates)


def _decode_kjrh120l_temp(
    raw: int, *, min_temp: int, max_temp: int
) -> float | None:
    """Decode KJRH-120L Lua ``temp`` byte: signed ``(raw + 60) mod 256``."""
    if raw == KJRH120L_TEMP_SENTINEL:
        return None
    tmp = (raw + 60) & 0xFF
    temp = tmp - 256 if tmp >= 0x80 else tmp
    if min_temp <= temp <= max_temp:
        return float(temp)
    return None


@dataclasses.dataclass(frozen=True)
class Kjrh120lStatus(DialectStatus):
    """KJRH-120L fields of the subtype 0x01 status body (``ITSStatus.dialect_status``).

    Zone 1 fields are decoded on every KJRH-120L frame regardless of
    body[8:10] (app capture 2026-11-12/14). ``None`` means not decoded.
    """

    # Dual variant's separate DHW target (body[15], issue #5).
    dhw_setpoint: float | None = None
    zone1_power: bool | None = None  # body[8]
    dhw_power: bool | None = None  # body[10]
    run_mode: int | None = None  # body[11], heat=3, cool=2, auto=5
    zone1_setpoint: float | None = None  # body[12]
    zone1_heat_max: int | None = None  # body[37]
    zone1_heat_min: int | None = None  # body[38]
    zone1_cool_max: int | None = None  # body[39]
    zone1_cool_min: int | None = None  # body[40]
    dhw_max: int | None = None  # body[47], int8_t (T_0000_C3_17100003.lua L993)
    dhw_min: int | None = None  # body[48], int8_t (T_0000_C3_17100003.lua L1002)
    # Outdoor ambient temp (body[57] - 196; #148/#142/#136/#119).
    outdoor_temp: float | None = None
    zone1_curve: bool | None = None  # body[16] and body[80], field 0x36
    tbh: bool | None = None  # body[18], field 0x0a
    fast_dhw: bool | None = None  # body[19], field 0x0b
    silent: bool | None = None  # body[21], silence_set_state
    # Subtype 0x05 body[9] (field 0x3b), overlaid by apply_overlays.
    super_silent: bool | None = None

    def flatten_for_diagnostics(self) -> dict[str, Any]:
        return {
            f"kjrh120l_{f.name}": getattr(self, f.name)
            for f in dataclasses.fields(self)
        }


_NO_KJRH120L_STATUS = Kjrh120lStatus()


def kjrh120l_status(status: ITSStatus | None) -> Kjrh120lStatus:
    """Return the KJRH-120L fields of ``status`` (all ``None`` when absent)."""
    if status is None or not isinstance(status.dialect_status, Kjrh120lStatus):
        return _NO_KJRH120L_STATUS
    return status.dialect_status


def kjrh120l_has_zone1(body: bytearray | bytes) -> bool:
    """Return whether a KJRH-120L frame carries the validated Zone-1 variant."""
    return (
        len(body) > KJRH120L_ZONE1_CAP_INDEX_B
        and body[KJRH120L_ZONE1_CAP_INDEX_A] == 0x01
        and body[KJRH120L_ZONE1_CAP_INDEX_B] == 0x01
    )


def decode_kjrh120l_status(body: bytearray | bytes) -> ITSStatus:
    """Decode a KJRH-120L (sn8 17100003) status frame into a clean ITSStatus."""
    status = ITSStatus()
    status.raw_body = bytes(body)
    body_len = len(body)

    # Fault code at body[50] (idx 42, T_0000_C3_17100003.lua L1015-1022).
    # Stays None on short frames or 0xFF sentinel (#319).
    if body_len > KJRH120L_ERROR_CODE_INDEX and body[KJRH120L_ERROR_CODE_INDEX] != 0xFF:
        status.error_code = body[KJRH120L_ERROR_CODE_INDEX]
    else:
        status.error_code = None
    # No compressor-running signal has been confirmed in this frame, so
    # comp_running stays None (unknown, not False; #231). Compressor
    # frequency, energy, run hours, EXV and pressures are not in this frame
    # either and keep the ITSStatus default None (unknown, not 0).
    status.comp_running = None
    # No IBH signal is mapped from this frame either: unknown, not False (#130).
    status.ibh_running = None

    fields: dict[str, Any] = {}
    if body_len > KJRH120L_POWER_INDEX:
        dhw_on = {0: False, 1: True}.get(body[KJRH120L_POWER_INDEX])
        if dhw_on is not None:
            fields["dhw_power"] = dhw_on
            status.mode = KJRH120L_MODE_ON if dhw_on else KJRH120L_MODE_OFF
            status.mode_name = _KJRH120L_MODES.get(
                status.mode, f"Unknown({status.mode})"
            )

    if body_len > KJRH120L_DHW_SETPOINT_INDEX:
        dhw_setpoint = body[KJRH120L_DHW_SETPOINT_INDEX]
        if kjrh120l_has_zone1(body):
            zone1_setpoint = body[KJRH120L_ZONE1_SETPOINT_INDEX]
            status.t5s_def = float(zone1_setpoint)
            status.set_temperature = zone1_setpoint
            fields["dhw_setpoint"] = float(dhw_setpoint)
        else:
            status.t5s_def = float(dhw_setpoint)
            status.set_temperature = dhw_setpoint

    if (
        body_len > KJRH120L_DHW_TANK_TEMP_INDEX
        and body[KJRH120L_DHW_ENABLE_INDEX] == 1
    ):
        status.box_bottom_temp = _decode_kjrh120l_temp(
            body[KJRH120L_DHW_TANK_TEMP_INDEX],
            min_temp=KJRH120L_TANK_TEMP_MIN,
            max_temp=KJRH120L_TANK_TEMP_MAX,
        )

    fields.update(_decode_kjrh120l_fields(body))
    decoded = Kjrh120lStatus(**fields)
    # None when nothing was decoded, so an empty sub-struct never differs
    # from an absent one.
    status.dialect_status = None if decoded == _NO_KJRH120L_STATUS else decoded
    return status


def _decode_i8(raw: int) -> int | None:
    """Decode a signed 8-bit byte, treating 0xFF as unpopulated."""
    return decode_signed_i8(raw, sentinel=0xFF)


def _decode_kjrh120l_fields(body: bytearray | bytes) -> dict[str, Any]:
    """Return the Zone 1, DHW bounds, TBH, Fast DHW, Silent and T4 ``Kjrh120lStatus`` fields."""
    fields: dict[str, Any] = {}
    body_len = len(body)
    if body_len > KJRH120L_ZONE1_POWER_INDEX:
        fields["zone1_power"] = {0: False, 1: True}.get(
            body[KJRH120L_ZONE1_POWER_INDEX]
        )
    if body_len > KJRH120L_RUN_MODE_INDEX:
        fields["run_mode"] = body[KJRH120L_RUN_MODE_INDEX]
    if body_len > KJRH120L_ZONE1_SETPOINT_INDEX:
        fields["zone1_setpoint"] = float(body[KJRH120L_ZONE1_SETPOINT_INDEX])
    if body_len > KJRH120L_ZONE1_COOL_MIN_INDEX:
        fields["zone1_heat_max"] = body[KJRH120L_ZONE1_HEAT_MAX_INDEX]
        fields["zone1_heat_min"] = body[KJRH120L_ZONE1_HEAT_MIN_INDEX]
        fields["zone1_cool_max"] = body[KJRH120L_ZONE1_COOL_MAX_INDEX]
        fields["zone1_cool_min"] = body[KJRH120L_ZONE1_COOL_MIN_INDEX]
    if body_len > KJRH120L_DHW_MIN_INDEX:
        fields["dhw_max"] = _decode_i8(body[KJRH120L_DHW_MAX_INDEX])
        fields["dhw_min"] = _decode_i8(body[KJRH120L_DHW_MIN_INDEX])
    fields["zone1_curve"] = kjrh120l_zone1_curve_state(body)
    for name, index in (
        ("tbh", KJRH120L_TBH_INDEX),
        ("fast_dhw", KJRH120L_FAST_DHW_INDEX),
        ("silent", KJRH120L_SILENT_SET_INDEX),
    ):
        if body_len > index:
            fields[name] = {0: False, 1: True}.get(body[index])
    if body_len > KJRH120L_OUTDOOR_TEMP_INDEX:
        t4 = _decode_kjrh120l_temp(
            body[KJRH120L_OUTDOOR_TEMP_INDEX],
            min_temp=KJRH120L_OUTDOOR_TEMP_MIN,
            max_temp=KJRH120L_OUTDOOR_TEMP_MAX,
        )
        if t4 is not None:
            fields["outdoor_temp"] = t4
    return fields


def kjrh120l_zone1_curve_state(body: bytearray | bytes) -> bool | None:
    """Return the Zone 1 weather curve state for the current mode.

    Reads ``body[16]`` (``zone1_curve_state``) paired with ``body[79]``
    (``zone1_cool_curve_state``) in Cool mode or ``body[80]``
    (``zone1_heat_curve_state``) otherwise. True when either byte is 1, False
    only when both are 0, else None.
    """
    is_cool = (
        len(body) > KJRH120L_RUN_MODE_INDEX
        and body[KJRH120L_RUN_MODE_INDEX] == KJRH120L_RUN_MODE_COOL
    )
    mode_index = KJRH120L_ZONE1_COOL_CURVE_INDEX if is_cool else KJRH120L_ZONE1_CURVE_INDEX_B
    if len(body) <= mode_index:
        return None
    pair = (body[KJRH120L_ZONE1_CURVE_INDEX], body[mode_index])
    if 1 in pair:
        return True
    if pair == (0, 0):
        return False
    return None


def kjrh120l_silent_block(body: bytes) -> dict[int, int]:
    """Return the Silent block fields 0x3a..0x45 from a subtype 0x05 reply body.

    Raises ``ValueError`` unless the body is a subtype 0x05 reply long enough
    to hold all twelve fields, it starts with the full header
    ``05 fe 02 3a 02 45 00 0c``, the enables and the level are 0 or 1, and the
    timer bytes are a valid hour (0-23) and minute (0-59). A write is never
    built from a reply that fails this, so no timer byte is ever invented. The
    0x05 probe (``_KJRH120L_SILENT_PROBE`` via ``query_optional_probe``) uses
    the same check, so an invalid block disables it for the session.
    """
    if len(body) < KJRH120L_SILENT_MIN_LEN or body[0] != KJRH120L_SILENT_SUBTYPE:
        raise ValueError(
            "The heat pump did not report its Silent settings (subtype 0x05, "
            f"{len(body)} body bytes); nothing was sent"
        )
    if bytes(body[: len(KJRH120L_SILENT_HEADER)]) != KJRH120L_SILENT_HEADER:
        raise ValueError(
            "The heat pump's subtype 0x05 reply does not hold the Silent block "
            "(fields 0x3a to 0x45); nothing was sent"
        )
    block = {
        field: body[field - KJRH120L_SILENT_FIELD_OFFSET]
        for field in KJRH120L_SILENT_FIELDS
    }
    bool_flags = (
        KJRH120L_SILENT_ENABLE,
        KJRH120L_SILENT_TIMER1_ENABLE,
        KJRH120L_SILENT_TIMER2_ENABLE,
    )
    valid = (
        all(block[field] in (0, 1) for field in bool_flags)
        and block[KJRH120L_SILENT_LEVEL] in (0, 1, 2)
        and all(block[field] <= _SILENT_HOUR_MAX for field in _SILENT_HOUR_FIELDS)
        and all(block[field] <= _SILENT_MINUTE_MAX for field in _SILENT_MINUTE_FIELDS)
    )
    if not valid:
        raise ValueError(
            "The heat pump reported Silent settings (subtype 0x05) outside the "
            "known layout; nothing was sent"
        )
    return block


def apply_kjrh120l_silent(
    status: ITSStatus, silent_body: bytes | None, *, retained: bool
) -> ITSStatus:
    """Overlay the Super silent level from a subtype 0x05 reply onto ``status``.

    ``retained`` (a push rebuild) means the 0x05 frame is from an earlier
    poll. No 0x01 byte carries the level, so the level is kept only while the
    frame's enable (0x3a) still agrees with the pushed silence_set_state
    (body[21]); otherwise it reads unknown (the ATW rule for its 0x05 frame).
    """
    if silent_body is None:
        return status
    try:
        block = kjrh120l_silent_block(bytes(silent_body))
    except ValueError:
        return status
    kjrh = kjrh120l_status(status)
    if retained and kjrh.silent is not bool(block[KJRH120L_SILENT_ENABLE]):
        return status
    return dataclasses.replace(
        status,
        dialect_status=dataclasses.replace(
            kjrh,
            super_silent={0: False, 1: True}.get(block[KJRH120L_SILENT_LEVEL]),
        ),
    )
