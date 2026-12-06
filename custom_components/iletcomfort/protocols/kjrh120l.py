"""KJRH-120L protocol dialect (sn8 17100003, pure-DHW and dual Zone-1 + DHW, #110)."""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping
from typing import Any

from ..api import ITSSensors, ITSStatus
from ..commands import (
    HeatPumpCommand,
    SetBoostCommand,
    SetDhwPowerCommand,
    SetDhwTargetCommand,
    SetEcoModeCommand,
    SetFastDhwCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetSilentLevelCommand,
    SetSilentModeCommand,
    SetTargetTemperatureCommand,
    SetTbhCommand,
    SetZoneCurveCommand,
    SetZonePowerCommand,
    SetZoneRunModeCommand,
    SetZoneTargetCommand,
    ZoneRunModeIntent,
)
from .adapter import BaseProtocolAdapter
from .codecs import decode_signed_i8, mask_tail_bytes
from .probes import OptionalProbe, OverlayContext
from .profile import ModelProfile
from .views import (
    KJRH120L_ZONE1_READ_ONLY,
    ClimateView,
    EntityCapabilities,
    EntitySupport,
    ViewContext,
    legacy_climate_view,
)
from .write import (
    C3_CONTROL_DISABLED,
    STATUS_NOT_REPORTED,
    FreshRead,
    WriteContext,
    WritePlan,
    WriteRefused,
)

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

# Group 00 field ids of the 2026-12-01 capture (#69), all read back.
KJRH120L_FIELD_TBH = 0x0A
KJRH120L_FIELD_FAST_DHW = 0x0B
KJRH120L_FIELD_ZONE1_COOL_CURVE = 0x35
KJRH120L_FIELD_ZONE1_CURVE = 0x36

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

KJRH120L_ZONE1_CURVE_ACTIVE = (
    "Zone 1 weather curve is on: the heat pump sets the Zone 1 target from "
    "the curve and ignores a fixed target. Turn Zone 1 Weather Curve off to "
    "set it"
)
KJRH120L_RUN_MODE_CURVE_ACTIVE = (
    "Zone 1 weather curve is on: a mode change also writes the Zone 1 target, "
    "which would store the curve's target as the fixed one. Turn Zone 1 "
    "Weather Curve off first"
)
KJRH120L_ZONE1_CURVE_UNKNOWN = (
    "The heat pump has not reported whether the Zone 1 weather curve is off, "
    "so the Zone 1 target could be the curve's; write refused"
)
KJRH120L_SILENT_NEEDS_ZONE1 = (
    "Silent Mode and Silent Level are only supported on a KJRH-120L that has "
    "reported a Zone 1"
)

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

# Subtype 0x10 (unit telemetry, 247 B, 8-byte header ``10 fe 04 38 05 08 00 ee``):
# Tw_out (water outlet temperature) sits at body[17] in Lua ``temp`` encoding
# (verified against SOLIUS AEROBOX R290 #413 paired app screenshot: 0xF4 -> 48 °C).
# Live power/energy fields live at body[102..137] and the three 32-byte ASCII
# serial blocks (iduSNCode, oduSNCode, hmiSNCode) start at body[140]
# (T_0000_C3_17100003_2024011601.lua idx 1187..1282, #413).
KJRH120L_UNIT_PARAMS_SUBTYPE = 0x10
KJRH120L_HEADER_MARKER = 0xFE
KJRH120L_UNIT_PARAMS_HEADER = bytes.fromhex("10fe0438050800ee")
KJRH120L_TWOUT_INDEX = 17
KJRH120L_UNIT_PARAMS_MIN_LEN = KJRH120L_TWOUT_INDEX + 1
KJRH120L_UNIT_PARAMS_MASK_START = 140
KJRH120L_WATER_TEMP_MIN = -20
KJRH120L_WATER_TEMP_MAX = 100


def mask_kjrh120l_unit_params_serial(body: bytes | bytearray) -> bytes:
    """Return a KJRH-120L 0x10 body with body[140:] zeroed, length kept."""
    return mask_tail_bytes(body, KJRH120L_UNIT_PARAMS_MASK_START)


def validate_kjrh120l_unit_params(body: bytes) -> None:
    """Validate the KJRH-120L subtype 0x10 header and minimum length (#413).

    Raises ``ValueError`` unless ``body`` starts with the captured 8-byte
    header ``10 fe 04 38 05 08 00 ee`` and is long enough to hold ``body[17]``
    (water outlet temperature). An unexpected 0x10 layout disables the probe
    for the session rather than decoding wrong offsets.
    """
    if (
        len(body) < KJRH120L_UNIT_PARAMS_MIN_LEN
        or bytes(body[: len(KJRH120L_UNIT_PARAMS_HEADER)]) != KJRH120L_UNIT_PARAMS_HEADER
    ):
        raise ValueError(
            "The heat pump's subtype 0x10 reply does not match the KJRH-120L "
            f"unit-parameters layout ({len(body)} body bytes)"
        )


def apply_kjrh120l_unit_params(
    sensors: ITSSensors | None, unit_body: bytes | None, *, retained: bool
) -> ITSSensors | None:
    """Overlay validated live telemetry from a KJRH-120L 0x10 reply onto ``sensors``.

    ``retained`` (a push rebuild) never republishes live 0x10 telemetry so a
    stale poll value is not shown as a fresh reading (P2, #372).
    """
    if sensors is None or unit_body is None or retained:
        return sensors
    body = bytes(unit_body)
    try:
        validate_kjrh120l_unit_params(body)
    except ValueError:
        return sensors
    twout = _decode_kjrh120l_temp(
        body[KJRH120L_TWOUT_INDEX],
        min_temp=KJRH120L_WATER_TEMP_MIN,
        max_temp=KJRH120L_WATER_TEMP_MAX,
    )
    return dataclasses.replace(sensors, twout_temp=twout)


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

_KJRH120L_MODES = {0: "Off", 1: "Heat", 2: "Cool", 3: "Auto", 4: "Water Pump"}

# The KJRH-120L 0x02 sensors frame is mostly zero and no field in it has ever
# matched the official app (#131/#136/#142/#119), so nothing from it is
# published; one capture carried bytes that decoded as refrigerant 100 °C /
# plate HX 8 °C. decode_sensors is therefore an allowlist: it keeps only the
# raw body (for diagnostics) and fields validated from another frame. Today
# that is t4, taken from status body[57]; nothing from 0x02 is published.

# Confirmed short write commands (``00 <field> 01 <value> ff``).
KJRH120L_DHW_ON = "00020101ff"
KJRH120L_DHW_OFF = "00020100ff"
KJRH120L_TEMP_MIN = 20
KJRH120L_TEMP_MAX = 70
KJRH120L_ZONE1_POWER_ON = "00000101ff"
KJRH120L_ZONE1_POWER_OFF = "00000100ff"
_KJRH120L_CAPTURED_RUN_MODES = (
    KJRH120L_RUN_MODE_HEAT,
    KJRH120L_RUN_MODE_COOL,
    KJRH120L_RUN_MODE_AUTO,
)


@dataclasses.dataclass(frozen=True)
class Kjrh120lStatus:
    """KJRH-120L fields of the subtype 0x01 status body (``ITSStatus.kjrh120l``).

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


_NO_KJRH120L_STATUS = Kjrh120lStatus()


def kjrh120l_status(status: ITSStatus | None) -> Kjrh120lStatus:
    """Return the KJRH-120L fields of ``status`` (all ``None`` when absent)."""
    if status is None or status.kjrh120l is None:
        return _NO_KJRH120L_STATUS
    return status.kjrh120l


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
    status.kjrh120l = None if decoded == _NO_KJRH120L_STATUS else decoded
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


def _require_zone1_curve_off(ctx: WriteContext, active_message: str) -> None:
    """Refuse a write that sends field 0x04 unless the curve is known to be off.

    Fails closed: an unknown curve state refuses as well. Without a status the
    caller's own refusal (no status or no range) applies.
    """
    if ctx.status is None:
        return
    curve = kjrh120l_status(ctx.status).zone1_curve
    if curve is True:
        raise WriteRefused(active_message)
    if curve is None:
        raise WriteRefused(KJRH120L_ZONE1_CURVE_UNKNOWN)


def build_kjrh120l_query(subtype: int) -> str:
    """Return the KJRH-120L short query ``ffff <ss> <ss> <ss> ff`` for ``subtype``.

    The cloud rejects the standard long C3 query on this controller (code
    1214); the app sends this form for every subtype it reads.
    """
    byte = _kjrh120l_byte(subtype, "query subtype")
    return f"ffff{byte:02x}{byte:02x}{byte:02x}ff"


def build_kjrh120l_set_temperature(temp: int) -> str:
    """Return the KJRH-120L short DHW-setpoint write command for ``temp`` °C."""
    return f"000701{temp:02x}ff"


def _kjrh120l_byte(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFF:
        raise ValueError(f"KJRH-120L {what} must be an integer 0-255, got {value!r}")
    return value


def build_kjrh120l_zone1_setpoint(temp: int) -> str:
    """Return the Zone 1 setpoint write ``0004 01 <temp> ff``."""
    return "000401{:02x}ff".format(_kjrh120l_byte(temp, "Zone 1 setpoint"))


def build_kjrh120l_run_mode(run_mode: int, zone1_setpoint: int) -> str:
    """Return the run mode write paired with the Zone 1 setpoint."""
    if isinstance(run_mode, bool) or run_mode not in _KJRH120L_CAPTURED_RUN_MODES:
        raise ValueError(f"KJRH-120L run mode must be 2, 3 or 5, got {run_mode!r}")
    return (f"000301{run_mode:02x}ff") + build_kjrh120l_zone1_setpoint(zone1_setpoint)


def build_kjrh120l_flag(field: int, on: bool) -> str:
    """Return the on/off write ``00 <field> 01 <0/1> ff`` for a captured flag field."""
    if field not in (
        KJRH120L_FIELD_TBH,
        KJRH120L_FIELD_FAST_DHW,
        KJRH120L_FIELD_ZONE1_COOL_CURVE,
        KJRH120L_FIELD_ZONE1_CURVE,
    ):
        raise ValueError(f"KJRH-120L field 0x{field:02x} is not a captured on/off field")
    if not isinstance(on, bool):
        raise ValueError(f"KJRH-120L field 0x{field:02x} value must be a bool, got {on!r}")
    return f"00{field:02x}01{1 if on else 0:02x}ff"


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


def build_kjrh120l_silent(body: bytes, changes: Mapping[int, int]) -> str:
    """Return the full Silent block write, built from a fresh subtype 0x05 body.

    The app always sends all twelve group 02 fields 0x3a..0x45 in one command
    (``02 <field> 01 <value> ff`` each). Every value is copied from ``body``
    except the fields in ``changes``, so the unit's timer times and enables
    stay as they are.
    """
    block = kjrh120l_silent_block(body)
    for field, value in changes.items():
        if field not in block or value not in (0, 1):
            raise ValueError(f"Unsupported KJRH-120L Silent change 0x{field:02x}={value!r}")
        block[field] = value
    return "".join(f"02{field:02x}01{block[field]:02x}ff" for field in KJRH120L_SILENT_FIELDS)


def kjrh120l_silent_changes(command: SetSilentModeCommand | SetSilentLevelCommand) -> dict[int, int]:
    """Return the Silent block fields a command changes.

    On changes only 0x3a and the level only 0x3b. Off sets 0x3a = 0 and both
    timer enables (0x3c, 0x41) to 0, as the app does: in the iOS capture of
    2026-12-01 (third session), Silent off with timer 1 enabled sent 0x3a = 0
    with 0x3c = 0, and the unit then read Silent off with every enable 0. The
    unit holds 0x3a at 1 while either enable is 1 (script replay, same day),
    so 0x41 is cleared too. The timer times are copied unchanged.
    """
    if isinstance(command, SetSilentLevelCommand):
        return {KJRH120L_SILENT_LEVEL: 1 if command.super_silent else 0}
    if command.enabled:
        return {KJRH120L_SILENT_ENABLE: 1}
    return {
        KJRH120L_SILENT_ENABLE: 0,
        KJRH120L_SILENT_TIMER1_ENABLE: 0,
        KJRH120L_SILENT_TIMER2_ENABLE: 0,
    }


def _plan_kjrh120l_silent(command: SetSilentModeCommand | SetSilentLevelCommand) -> WritePlan:
    """Plan a Silent write as a fresh subtype 0x05 read, then the full block."""
    changes = kjrh120l_silent_changes(command)
    return WritePlan.read_modify_write(
        FreshRead(
            subtype=KJRH120L_SILENT_SUBTYPE,
            command=build_kjrh120l_query(KJRH120L_SILENT_SUBTYPE),
        ),
        lambda body: build_kjrh120l_silent(body, changes),
        "kjrh120l silent " + " ".join(f"0x{f:02x}={v}" for f, v in changes.items()),
    )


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
        kjrh120l=dataclasses.replace(
            kjrh,
            super_silent={0: False, 1: True}.get(block[KJRH120L_SILENT_LEVEL]),
        ),
    )


def build_kjrh120l_zone1_power(on: bool) -> str:
    """Return the Zone 1 power write for ``on``."""
    if not isinstance(on, bool):
        raise ValueError(f"KJRH-120L Zone 1 power must be a bool, got {on!r}")
    return KJRH120L_ZONE1_POWER_ON if on else KJRH120L_ZONE1_POWER_OFF


def _kjrh120l_valid_range(low: object, high: object) -> tuple[int, int] | None:
    limits = []
    for value in (low, high):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value) or value != int(value):
            return None
        if not 0 <= value <= 0xFF:
            return None
        limits.append(int(value))
    if limits[0] >= limits[1]:
        return None
    return limits[0], limits[1]


def kjrh120l_zone1_range(
    status: ITSStatus, run_mode: int | None = None
) -> tuple[int, int] | None:
    """Return the device-reported Zone 1 ``(min, max)`` for ``run_mode``."""
    kjrh = kjrh120l_status(status)
    if run_mode is None:
        run_mode = kjrh.run_mode
    if run_mode == KJRH120L_RUN_MODE_HEAT:
        return _kjrh120l_valid_range(kjrh.zone1_heat_min, kjrh.zone1_heat_max)
    if run_mode == KJRH120L_RUN_MODE_COOL:
        return _kjrh120l_valid_range(kjrh.zone1_cool_min, kjrh.zone1_cool_max)
    return None


def kjrh120l_dhw_range(status: ITSStatus | None) -> tuple[int, int] | None:
    """Return the device-reported DHW ``(min, max)`` from body[47..48], if valid."""
    if status is None:
        return None
    kjrh = kjrh120l_status(status)
    return _kjrh120l_valid_range(kjrh.dhw_min, kjrh.dhw_max)


def kjrh120l_mode_change_setpoint(status: ITSStatus, run_mode: int) -> int:
    """Return the Zone 1 setpoint to pair with a switch to ``run_mode``.

    Heat and cool clamp the current setpoint into the destination mode's
    reported range. No Auto range is decoded, so Auto sends the current
    setpoint unchanged, as the app did (``00030105ff00040123ff``).
    """
    if run_mode not in _KJRH120L_CAPTURED_RUN_MODES:
        raise ValueError(f"KJRH-120L run mode must be 2, 3 or 5, got {run_mode!r}")
    limits: tuple[int, int] | None = None
    if run_mode != KJRH120L_RUN_MODE_AUTO:
        limits = kjrh120l_zone1_range(status, run_mode)
        if limits is None:
            raise ValueError("The device has not reported a valid Zone 1 range for that mode")
    current = kjrh120l_status(status).zone1_setpoint
    if current is None or not math.isfinite(current):
        raise ValueError("The device has not reported a Zone 1 setpoint")
    if limits is None:
        return _kjrh120l_byte(int(current), "Zone 1 setpoint")
    low, high = limits
    return max(low, min(int(current), high))


_RUN_MODE_INTENTS: dict[str, int] = {
    "heat": KJRH120L_RUN_MODE_HEAT,
    "cool": KJRH120L_RUN_MODE_COOL,
    "auto": KJRH120L_RUN_MODE_AUTO,
}


def zone1_run_mode_setpoint(
    ctx: WriteContext, mode: ZoneRunModeIntent
) -> tuple[int, int]:
    """Return ``(run_mode, clamped Zone 1 setpoint)`` for a run mode switch.

    The app always pairs field 0x03 with the Zone 1 setpoint: for heat and
    cool clamped into the destination mode's device-reported range, for auto
    unchanged. Raises ``WriteRefused`` when the status needed is missing or
    invalid.
    """
    if ctx.status is None:
        raise WriteRefused(STATUS_NOT_REPORTED)
    run_mode = _RUN_MODE_INTENTS[mode]
    try:
        setpoint = kjrh120l_mode_change_setpoint(ctx.status, run_mode)
    except ValueError as err:
        raise WriteRefused(f"Cannot switch to {mode}: {err}") from err
    return run_mode, setpoint


def kjrh120l_is_dual(status: ITSStatus | None, zone1_latched: bool) -> bool:
    """Return whether this is the dual Zone-1 + DHW variant (latched or seen now)."""
    if zone1_latched is True:
        return True
    return bool(status is not None and kjrh120l_has_zone1(status.raw_body))


def kjrh120l_climate_view(status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
    """Climate view: DHW control on pure-DHW units, a read-only Zone-1 card on dual.

    A latched dual unit keeps showing the Zone-1 setpoint (body[12]) even when
    Zone 1 is switched off, rather than flipping to the DHW setpoint (body[15]).
    """
    dual = kjrh120l_is_dual(status, ctx.kjrh120l_zone1_latched)
    zone1 = kjrh120l_status(status).zone1_setpoint if dual else None
    dhw_range = kjrh120l_dhw_range(status)
    temp_bounds = (
        (float(dhw_range[0]), float(dhw_range[1]))
        if dhw_range is not None
        else (float(KJRH120L_TEMP_MIN), float(KJRH120L_TEMP_MAX))
    )
    return legacy_climate_view(
        status,
        lambda _set_mode: temp_bounds,
        read_only_reason=KJRH120L_ZONE1_READ_ONLY if dual else None,
        controls_hidden=dual,
        zone1_target=zone1,
    )


def kjrh120l_zone1_target_support(
    status: ITSStatus | None, latched: bool
) -> EntitySupport:
    """Return the Zone 1 Target and Mode support, which follows the weather curve.

    Both write field 0x04, so both need the curve known to be off. While it is
    on or unknown, Zone 1 Target is unavailable (as in Auto, where no range is
    decoded) and Mode keeps its state but refuses a change with the reason.
    ``plan_kjrh120l_write`` refuses the same writes as the last guard.

    ``read_only_reason`` is the Mode refusal text: the Mode select shows it
    before it sends. Zone 1 Target never shows it, because it goes
    unavailable instead.
    """
    curve = kjrh120l_status(status).zone1_curve
    if curve is False:
        return EntitySupport(
            exists=latched, possible=True, available=latched, writable=True
        )
    return EntitySupport(
        exists=latched,
        possible=True,
        available=False,
        writable=False,
        read_only_reason=(
            KJRH120L_RUN_MODE_CURVE_ACTIVE if curve else KJRH120L_ZONE1_CURVE_UNKNOWN
        ),
    )


def kjrh120l_zone1_target(status: ITSStatus | None, value: float) -> int:
    """Validate a Zone 1 target against the device-reported range (whole °C).

    Raises ``WriteRefused`` when the unit has not reported a valid range for
    its current run mode, the value is not a whole degree, or it is outside
    that range. Nothing is clamped: the app never sends an out-of-range value.
    """
    limits = kjrh120l_zone1_range(status) if status is not None else None
    if limits is None:
        raise WriteRefused(
            "The heat pump has not reported a valid Zone 1 range for its "
            "current mode"
        )
    if not math.isfinite(value) or value != int(value):
        raise WriteRefused(f"Zone 1 target must be a whole degree, got {value}")
    low, high = limits
    if not low <= value <= high:
        raise WriteRefused(
            f"Zone 1 target {value:g} is outside the reported range {low}-{high}"
        )
    return int(value)


def plan_kjrh120l_write(command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
    """Plan a KJRH-120L write as a captured short command, or Silent after a 0x05 read.

    Fields (``00 <field> 01 <value> ff``): 0x00 Zone 1 power, 0x02 DHW power,
    0x03 run mode (paired with the 0x04 setpoint), 0x04 Zone 1 setpoint (never
    0x08, which always forced 23 °C), 0x07 DHW setpoint, 0x0a TBH, 0x0b Fast
    DHW, 0x36 Zone 1 weather curve. Climate targets are clamped to the climate
    view's 20–70 °C, DHW targets to 35–60 °C, and Zone 1 targets are validated
    against the reported range. Zone 1 target and run mode writes are refused
    unless the weather curve is known to be off.

    Silent is the one read-modify-write plan: a fresh subtype 0x05 read, then
    the full group 02 block (``build_kjrh120l_silent``).

    The unit acks Fast DHW and TBH with code 0 but drops them unless the tank
    is below the DHW setpoint, so their state comes from the next status read
    only.
    """
    if isinstance(command, (SetPowerCommand, SetDhwPowerCommand)):
        on = command.on
        return WritePlan.static(
            KJRH120L_DHW_ON if on else KJRH120L_DHW_OFF, f"kjrh120l dhw_power={on}"
        )
    if isinstance(command, SetHvacModeCommand):
        on = command.mode != "off"
        return WritePlan.static(
            KJRH120L_DHW_ON if on else KJRH120L_DHW_OFF, f"kjrh120l dhw_power={on}"
        )
    if isinstance(command, (SetTargetTemperatureCommand, SetDhwTargetCommand)):
        if isinstance(command, SetTargetTemperatureCommand):
            clamped = kjrh120l_climate_view(ctx.status, ctx.view_context).clamp(
                command.temperature
            )
        else:
            dhw_range = kjrh120l_dhw_range(ctx.status)
            low, high = (
                (float(dhw_range[0]), float(dhw_range[1]))
                if dhw_range is not None
                else (float(KJRH120L_DHW_TEMP_MIN), float(KJRH120L_DHW_TEMP_MAX))
            )
            clamped = max(low, min(command.temperature, high))
        temp = int(clamped)
        return WritePlan.static(
            build_kjrh120l_set_temperature(temp), f"kjrh120l dhw_target={temp}"
        )
    if isinstance(command, SetZonePowerCommand) and command.zone == 1:
        return WritePlan.static(
            build_kjrh120l_zone1_power(command.on), f"kjrh120l zone1_power={command.on}"
        )
    if isinstance(command, SetZoneTargetCommand) and command.zone == 1:
        _require_zone1_curve_off(ctx, KJRH120L_ZONE1_CURVE_ACTIVE)
        temp = kjrh120l_zone1_target(ctx.status, command.temperature)
        return WritePlan.static(
            build_kjrh120l_zone1_setpoint(temp), f"kjrh120l zone1_target={temp}"
        )
    if isinstance(command, SetZoneRunModeCommand):
        # No capture shows a mode change with the curve on, and body[12] then
        # holds the curve's target, which the paired 0x04 write would store.
        _require_zone1_curve_off(ctx, KJRH120L_RUN_MODE_CURVE_ACTIVE)
        run_mode, setpoint = zone1_run_mode_setpoint(ctx, command.mode)
        return WritePlan.static(
            build_kjrh120l_run_mode(run_mode, setpoint),
            f"kjrh120l run_mode={run_mode} zone1_target={setpoint}",
        )
    if isinstance(command, SetZoneCurveCommand) and command.zone == 1:
        is_cool = kjrh120l_status(ctx.status).run_mode == KJRH120L_RUN_MODE_COOL
        field = KJRH120L_FIELD_ZONE1_COOL_CURVE if is_cool else KJRH120L_FIELD_ZONE1_CURVE
        return WritePlan.static(
            build_kjrh120l_flag(field, command.enabled),
            f"kjrh120l zone1_curve={command.enabled}",
        )
    if isinstance(command, SetFastDhwCommand):
        return WritePlan.static(
            build_kjrh120l_flag(KJRH120L_FIELD_FAST_DHW, command.enabled),
            f"kjrh120l fast_dhw={command.enabled}",
        )
    if isinstance(command, SetTbhCommand):
        return WritePlan.static(
            build_kjrh120l_flag(KJRH120L_FIELD_TBH, command.on),
            f"kjrh120l tbh={command.on}",
        )
    if isinstance(command, SetSilentLevelCommand) or (
        isinstance(command, SetSilentModeCommand) and command.enabled is not None
    ):
        # The same Zone 1 evidence as the Silent entities and the 0x05 probe.
        # Only Silent is gated here: it is the one read-modify-write, and its
        # fresh 0x05 read needs the Silent block that only a dual unit was
        # seen to answer. The other KJRH writes are static group 00 frames
        # (as the Zone 1 power/target writes before #69); their entities are
        # gated on the latch in the projection.
        if not kjrh120l_is_dual(ctx.status, ctx.kjrh120l_zone1_latched):
            raise WriteRefused(KJRH120L_SILENT_NEEDS_ZONE1)
        return _plan_kjrh120l_silent(command)
    if isinstance(command, SetBoostCommand) or (
        isinstance(command, SetSilentModeCommand) and command.level is not None
    ):
        # No boost write has been captured for this controller, and the legacy
        # three-level Silent select does not match its Silent block. Before
        # #113 these fell through to the DHW-OFF frame; refuse them instead.
        raise WriteRefused("Boost and silent mode are not supported on the KJRH-120L")
    if isinstance(
        command,
        (
            SetEcoModeCommand,
            SetZoneCurveCommand,
            SetZonePowerCommand,
            SetZoneTargetCommand,
        ),
    ):
        raise WriteRefused(C3_CONTROL_DISABLED)
    raise WriteRefused(f"Unsupported command intent: {command!r}")


_KJRH120L_SILENT_PROBE = OptionalProbe(
    subtype=KJRH120L_SILENT_SUBTYPE,
    label="KJRH-120L silent",
    min_len=KJRH120L_SILENT_MIN_LEN,
    command=build_kjrh120l_query(KJRH120L_SILENT_SUBTYPE),
    validate=kjrh120l_silent_block,
    query_label="KJRH-120L silent (0x05)",
    capability="kjrh120l_silent",
    diagnostics_key="0x05_kjrh120l_silent",
)
_KJRH120L_UNIT_PARAMS_PROBE = OptionalProbe(
    subtype=KJRH120L_UNIT_PARAMS_SUBTYPE,
    label="KJRH-120L unit parameters",
    min_len=KJRH120L_UNIT_PARAMS_MIN_LEN,
    command=build_kjrh120l_query(KJRH120L_UNIT_PARAMS_SUBTYPE),
    sanitize=mask_kjrh120l_unit_params_serial,
    validate=validate_kjrh120l_unit_params,
    query_label="KJRH-120L unit_params (0x10)",
    capability="kjrh120l_unit_params",
    diagnostics_key="0x10_kjrh120l_unit_params",
)
KJRH120L_PROBE_CATALOGUE: tuple[OptionalProbe, ...] = (
    _KJRH120L_SILENT_PROBE,
    _KJRH120L_UNIT_PARAMS_PROBE,
)


class Kjrh120lAdapter(BaseProtocolAdapter):
    """Dialect adapter for KJRH-120L controllers (pure-DHW and dual Zone-1 + DHW)."""

    profile = ModelProfile.KJRH120L
    probe_catalogue: tuple[OptionalProbe, ...] = KJRH120L_PROBE_CATALOGUE
    dhw_default_target_range: tuple[float, float] | None = (
        float(KJRH120L_DHW_TEMP_MIN),
        float(KJRH120L_DHW_TEMP_MAX),
    )
    latches_zone1_capability = True
    # Silent is status body[21] only; the legacy ITS ctrl_flag is not decoded
    # for this controller, so a body without body[21] reads unknown.
    legacy_silent_flag = False

    def build_query(self, subtype: int) -> str:
        return build_kjrh120l_query(subtype)

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        return decode_kjrh120l_status(status.raw_body)

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        # Allowlist: start from "nothing reported" and keep only the raw
        # body plus status-frame temperatures (T4 outdoor + T5 DHW tank).
        return ITSSensors(
            raw_body=sensors.raw_body,
            t4_temp=kjrh120l_status(status).outdoor_temp,
            th_temp=status.box_bottom_temp,
        )

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        # Ask for optional subtypes only on a dual Zone-1 unit (latched or
        # seen in this frame), so pure-DHW units never send extra queries.
        # Each probe disables itself for the session on rejection or an
        # unexpected header.
        if not kjrh120l_is_dual(status, zone1_latched):
            return ()
        probes: list[OptionalProbe] = []
        if kjrh120l_status(status).silent is not None:
            probes.append(_KJRH120L_SILENT_PROBE)
        probes.append(_KJRH120L_UNIT_PARAMS_PROBE)
        return tuple(probes)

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
        status = apply_kjrh120l_silent(
            status,
            raw_frames.get(KJRH120L_SILENT_SUBTYPE),
            retained=retained_subtypes,
        )
        sensors = apply_kjrh120l_unit_params(
            sensors,
            raw_frames.get(KJRH120L_UNIT_PARAMS_SUBTYPE),
            retained=retained_subtypes
            and not (context is not None and context.regular_polling),
        )
        return status, sensors

    def observed_zone1(self, status: ITSStatus) -> bool:
        # body[8:10] follow the Zone 1 / Zone 2 power state (00 00 while
        # Zone 1 is off), so the coordinator latches one positive frame.
        return kjrh120l_has_zone1(status.raw_body)

    def describe_variant(self, status: ITSStatus | None) -> str:
        body = bytes(status.raw_body) if status is not None and status.raw_body else b""
        if not body:
            return "kjrh120l_unclassified"
        return "kjrh120l_dual" if kjrh120l_has_zone1(body) else "kjrh120l_pure_dhw"

    def climate_temp_bounds(
        self, status: ITSStatus | None, set_mode: int | None
    ) -> tuple[float, float]:
        return float(KJRH120L_TEMP_MIN), float(KJRH120L_TEMP_MAX)

    def is_kjrh120l_dual(
        self, status: ITSStatus | None, zone1_latched: bool
    ) -> bool:
        return kjrh120l_is_dual(status, zone1_latched)

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return kjrh120l_climate_view(status, ctx)

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        dhw_setpoint = kjrh120l_status(status).dhw_setpoint
        if dhw_setpoint is not None:
            return dhw_setpoint
        # When Zone 1 is off (body[8:10] == 00 00), decode_kjrh120l_status
        # leaves body[15] (the DHW setpoint) in t5s_def so pure-DHW units
        # keep their existing single-setpoint behavior.
        return status.t5s_def

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        # No Boost write has been captured for this controller, and the legacy
        # three-level Silent Mode select does not match its Silent block, so
        # neither is exposed (#192; both writes refuse since #229). Silent is
        # the Silent Mode switch and Silent Level select of the Zone 1 group
        # (#69).
        latched = ctx.kjrh120l_zone1_latched
        return EntityCapabilities(
            kjrh120l_zone1=EntitySupport(
                exists=latched, possible=True, available=latched, writable=True
            ),
            kjrh120l_zone1_target=kjrh120l_zone1_target_support(status, latched),
        )

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_kjrh120l_write(command, ctx)
