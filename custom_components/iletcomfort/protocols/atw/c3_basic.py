"""Standard Midea C3 "basic" status layout (sn8 171H120F).

The ATW status frame (query body type ``0x01``) of every ``171H120F`` unit seen
so far — Italtherm (#22), Galmet Prima 8GT (#38) and Rotenso Aquami (#124) —
is laid out like the standard Midea C3 basic body (midea-local
``C3BasicBody``, ``data_offset=1``). Indexes below are into the body
*including* the leading body-type byte::

    [1]  power/flags: 0x01 zone1 power, 0x02 zone2 power, 0x04 DHW power,
         0x08 zone1 curve, 0x10 zone2 curve, 0x20 TBH, 0x40 fast DHW
    [2]  capabilities: 0x01 heat, 0x02 cool, 0x04 DHW, 0x08 double zone,
         0x10 zone1 water-temperature control, 0x20 zone2 water-temp control
    [3]  0x02 silent mode, 0x04 holiday, 0x08 ECO
    [4]  mode (2 cool, 3 heat)        [5] mode under auto
    [6]  zone1 water target °C        [7] zone2 water target °C
    [8]  DHW target °C                [9] room target °C × 2
    [10..13] zone1 heat max/min, cool max/min
    [14..17] zone2 heat max/min, cool max/min
    [18..19] room max/min × 2         [20..21] DHW max/min
    [22] DHW tank actual °C           [23] error code
    [24] flags (midea-local offset 23): 0x80 TBH control (confirmed on 171H120F
         #190: stays set while TBH toggles on/off, matching Weex boostertbh_en
         and gating the TBH switch), 0x40 HMI energy-analysis setting,
         0x20 system energy analysis. Not an error code.

Which byte holds the setpoint the official app displays is **not** settled
for every unit (see #124), so the decoder only exposes the raw fields; the
ATW dialect (``protocols/atw.py``) decides what entities show.

Writes (hardware-validated on a Rotenso Aquami, EU cloud, 2026-11-17; each
change sent once, verified by re-query and reverted) use the standard Midea
C3 SET with the same AA header as the status query (``c3_frame.build_c3_frame``):

* basic SET — message type ``0x02``, body ``01`` + 7 bytes
  ``[power, mode, zone1, zone2, dhw, room×2, curve flags]``; direct °C, no
  +35 offset. Supports Heat mode in both water-temperature control
  (``zone1_water_target``, validated on Rotenso, and ``zone2_water_target`` on
  ``double_zone`` units) and room-temperature control (``room_target`` at
  0.5 °C resolution), plus DHW target/power/fast DHW (gated on ``cap_dhw``),
  TBH (gated on ``cap_dhw`` and ``tbh_control``, #190),
  and Zone-1/Zone-2 curve and power. Refuses mode changes and Zone Heat writes
  while the unit is in Cool mode.
* silence SET — body ``05`` + 9 bytes, ECO SET — body ``07`` + 6 bytes. For
  ``0x05`` SET, bit 0 is on/off, bit 1 is Super Silent (``0x03`` = Level 2,
  matching ``midea-local`` ``C3SilentLevel.SUPER_SILENT``), and bits 2–3 are
  timer 1 / timer 2 enable (translated from QUERY bits 1–2); the remaining
  bytes are the device's timer schedule, copied from a fresh query of the same
  body type so the owner's schedule is preserved. For ``0x07`` ECO SET, bit 0
  is on/off.

Every basic SET is built from a fresh status, so only the requested field
changes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..codecs import build_c3_frame

MSG_SET = 0x02

BODY_BASIC = 0x01
BODY_SILENCE = 0x05
BODY_ECO = 0x07

# Switchable features written with their own SET body type.
FEATURE_SILENT = "silent"
FEATURE_ECO = "eco"

# Feature SET payload sizes after the body-type byte (midea-local
# MessageSetSilent / MessageSetECO), and how many of those bytes a query
# reply must carry before a SET may be built from it. The validated ECO reply
# is one byte shorter than its SET payload; that trailing byte was sent as
# 0x00 and accepted by the hardware. Everything else is schedule data and
# must come from the device, never from zero-fill.
_FEATURE_SET_LEN: dict[int, int] = {BODY_SILENCE: 9, BODY_ECO: 6}
_FEATURE_QUERY_MIN_LEN: dict[int, int] = {BODY_SILENCE: 9, BODY_ECO: 5}

# Status byte [4] (T_0000_C3_171H120F.lua / midea-local ``C3DeviceMode``).
C3_MODE_AUTO = 1
C3_MODE_COOL = 2
C3_MODE_HEAT = 3

# body[22] (tank_actual_temp): signed int8 °C with 0xFF as sensor fault sentinel
# (T_0000_C3_171H120F_2023062601.lua L273, L2217, L3602).
C3_TANK_TEMP_FAULT = 0xFF

BASIC_MIN_LEN = 24  # body type byte + 23 data bytes up to the error code
# Optional flags byte after the error code. Every captured frame (25 and 27
# bytes) has it; a 24-byte frame does not, and the flags stay unknown (None).
BASIC_FLAGS_INDEX = 24


@dataclass(frozen=True)
class C3BasicStatus:
    """Decoded C3 basic status (body type 0x01)."""

    zone1_power: bool
    zone2_power: bool
    dhw_power: bool
    zone1_curve: bool
    zone2_curve: bool
    tbh: bool
    fast_dhw: bool
    cap_heat: bool
    cap_cool: bool
    cap_dhw: bool
    double_zone: bool
    zone1_water_temp: bool
    zone2_water_temp: bool
    silent_mode: bool
    holiday: bool
    eco_mode: bool
    mode: int
    zone1_target: int
    zone2_target: int
    dhw_target: int
    room_target: float
    zone1_heat_max: int
    zone1_heat_min: int
    zone1_cool_max: int
    zone1_cool_min: int
    zone2_heat_max: int
    zone2_heat_min: int
    zone2_cool_max: int
    zone2_cool_min: int
    room_max: float
    room_min: float
    dhw_max: int
    dhw_min: int
    dhw_tank_temp: int | None
    error_code: int
    # body[24] flags (midea-local ``tbh_control`` / ``HMIEnergyAnaSetEN`` /
    # ``SysEnergyAnaEN``). ``tbh_control`` (0x80) matches Weex ``boostertbh_en``
    # / ``TBHCtrlOn`` and gates TBH writes (#190); the energy-analysis bits
    # remain raw diagnostic fields only. None when the frame has no body[24].
    tbh_control: bool | None = None
    hmi_energy_analysis: bool | None = None
    sys_energy_analysis: bool | None = None

    @property
    def is_cooling_mode(self) -> bool:
        return self.mode == C3_MODE_COOL

    @property
    def zone1_water_range(self) -> tuple[float, float]:
        """Zone-1 water-target limits for the current operating mode."""
        if self.is_cooling_mode:
            return float(self.zone1_cool_min), float(self.zone1_cool_max)
        return float(self.zone1_heat_min), float(self.zone1_heat_max)

    @property
    def zone2_water_range(self) -> tuple[float, float]:
        """Zone-2 water-target limits for the current operating mode."""
        if self.is_cooling_mode:
            return float(self.zone2_cool_min), float(self.zone2_cool_max)
        return float(self.zone2_heat_min), float(self.zone2_heat_max)


def _decode_signed_tank_temp(raw: int) -> int | None:
    """Decode signed int8 tank_actual_temp (0xFF = sensor fault -> None)."""
    if raw == C3_TANK_TEMP_FAULT:
        return None
    return raw - 256 if raw > 127 else raw


def decode_c3_basic(body: bytes | bytearray) -> C3BasicStatus | None:
    """Decode a C3 basic status body, or None if it is not one."""
    if len(body) < BASIC_MIN_LEN or body[0] != BODY_BASIC:
        return None
    if body[4] not in (C3_MODE_AUTO, C3_MODE_COOL, C3_MODE_HEAT):
        return None
    b1, b2, b3 = body[1], body[2], body[3]
    flags = body[BASIC_FLAGS_INDEX] if len(body) > BASIC_FLAGS_INDEX else None
    return C3BasicStatus(
        zone1_power=bool(b1 & 0x01),
        zone2_power=bool(b1 & 0x02),
        dhw_power=bool(b1 & 0x04),
        zone1_curve=bool(b1 & 0x08),
        zone2_curve=bool(b1 & 0x10),
        tbh=bool(b1 & 0x20),
        fast_dhw=bool(b1 & 0x40),
        cap_heat=bool(b2 & 0x01),
        cap_cool=bool(b2 & 0x02),
        cap_dhw=bool(b2 & 0x04),
        double_zone=bool(b2 & 0x08),
        zone1_water_temp=bool(b2 & 0x10),
        zone2_water_temp=bool(b2 & 0x20),
        silent_mode=bool(b3 & 0x02),
        holiday=bool(b3 & 0x04),
        eco_mode=bool(b3 & 0x08),
        mode=body[4],
        zone1_target=body[6],
        zone2_target=body[7],
        dhw_target=body[8],
        room_target=body[9] / 2,
        zone1_heat_max=body[10],
        zone1_heat_min=body[11],
        zone1_cool_max=body[12],
        zone1_cool_min=body[13],
        zone2_heat_max=body[14],
        zone2_heat_min=body[15],
        zone2_cool_max=body[16],
        zone2_cool_min=body[17],
        room_max=body[18] / 2,
        room_min=body[19] / 2,
        dhw_max=body[20],
        dhw_min=body[21],
        dhw_tank_temp=_decode_signed_tank_temp(body[22]),
        error_code=body[23],
        tbh_control=None if flags is None else bool(flags & 0x80),
        hmi_energy_analysis=None if flags is None else bool(flags & 0x40),
        sys_energy_analysis=None if flags is None else bool(flags & 0x20),
    )


class UnsupportedC3Write(ValueError):
    """The requested change is outside the hardware-validated write envelope."""


ATW_ZONE1_CURVE_TARGET_REFUSED = (
    "Zone-1 water target cannot be changed while the Zone-1 weather curve is on; "
    "turn Weather Curve off first"
)
ATW_ZONE2_CURVE_TARGET_REFUSED = (
    "Zone-2 water target cannot be changed while the Zone-2 weather curve is on; "
    "turn Zone 2 Weather Curve off first"
)


def apply_basic_changes(
    status: C3BasicStatus,
    *,
    mode: int | None = None,
    zone1_power: bool | None = None,
    zone2_power: bool | None = None,
    dhw_power: bool | None = None,
    zone1_curve: bool | None = None,
    zone2_curve: bool | None = None,
    tbh: bool | None = None,
    fast_dhw: bool | None = None,
    zone1_water_target: float | None = None,
    zone2_water_target: float | None = None,
    room_target: float | None = None,
    dhw_target: float | None = None,
) -> C3BasicStatus:
    """Return ``status`` with the requested changes, or raise.

    Only changes validated on hardware are accepted. Heat and Cool modes are
    supported (gated on ``cap_heat`` / ``cap_cool``); switching Heat <-> Cool
    clamps water targets into the destination mode's reported range so a Heat
    setpoint is never sent in Cool mode (or vice versa, #138). Explicit Auto
    operating-mode writes and Zone writes while in Auto mode remain refused
    until validated; DHW/TBH writes echo the current operating mode unchanged.
    """
    if mode is not None:
        if mode == C3_MODE_HEAT:
            if not status.cap_heat:
                raise UnsupportedC3Write("Heat mode is not supported on this unit")
        elif mode == C3_MODE_COOL:
            if not status.cap_cool:
                raise UnsupportedC3Write("Cool mode is not supported on this unit")
        else:
            raise UnsupportedC3Write(
                f"Operating mode {mode} is not supported; only Heat and Cool can be set"
            )
    new_mode = status.mode if mode is None else mode
    target_status = status if new_mode == status.mode else replace(status, mode=new_mode)

    zone2_requested = (
        zone2_power is not None
        or zone2_curve is not None
        or zone2_water_target is not None
    )
    if zone2_requested and not status.double_zone:
        raise UnsupportedC3Write("Zone-2 control is not supported on this unit")
    zone_change = (
        bool(zone1_power)
        or bool(zone2_power)
        or zone1_water_target is not None
        or zone2_water_target is not None
        or room_target is not None
        or zone1_curve is not None
        or zone2_curve is not None
    )
    if zone_change:
        if new_mode not in (C3_MODE_HEAT, C3_MODE_COOL):
            raise UnsupportedC3Write(
                "Zone control is only supported in Heat or Cool mode; switching "
                "out of Auto mode must be done explicitly"
            )
        if new_mode == C3_MODE_HEAT and not status.cap_heat:
            raise UnsupportedC3Write("Heat mode is not supported on this unit")
        if new_mode == C3_MODE_COOL and not status.cap_cool:
            raise UnsupportedC3Write("Cool mode is not supported on this unit")
    if bool(zone2_power) and mode is None and new_mode != C3_MODE_HEAT:
        raise UnsupportedC3Write(
            "Zone-2 power-on is only supported in Heat mode"
        )
    dhw_change = (
        dhw_power is not None
        or dhw_target is not None
        or fast_dhw is not None
        or tbh is not None
    )
    if dhw_change and not status.cap_dhw:
        raise UnsupportedC3Write("DHW control is not supported on this unit")
    if tbh is not None and not status.tbh_control:
        raise UnsupportedC3Write("TBH control is not enabled on this unit")
    if zone1_water_target is not None and room_target is not None:
        raise UnsupportedC3Write(
            "Cannot set Zone-1 water and room targets in one command"
        )

    new_zone1_power = status.zone1_power if zone1_power is None else zone1_power
    new_zone2_power = status.zone2_power if zone2_power is None else zone2_power
    new_zone1_curve = status.zone1_curve if zone1_curve is None else zone1_curve
    new_zone2_curve = status.zone2_curve if zone2_curve is None else zone2_curve
    new_dhw_power = status.dhw_power if dhw_power is None else dhw_power
    new_tbh = status.tbh if tbh is None else tbh
    new_fast_dhw = status.fast_dhw if fast_dhw is None else fast_dhw
    new_dhw_target = status.dhw_target
    if dhw_target is not None:
        if not (0 < status.dhw_min < status.dhw_max) or not (
            status.dhw_min <= dhw_target <= status.dhw_max
        ):
            raise ValueError(
                f"DHW target {dhw_target} °C outside "
                f"{status.dhw_min}-{status.dhw_max} °C"
            )
        new_dhw_target = int(round(dhw_target))
    new_zone1_target = status.zone1_target
    if zone1_water_target is not None:
        if not status.zone1_water_temp:
            raise UnsupportedC3Write(
                "Zone-1 water setpoint writes require water-temperature control"
            )
        if new_zone1_curve:
            raise UnsupportedC3Write(ATW_ZONE1_CURVE_TARGET_REFUSED)
        low, high = target_status.zone1_water_range
        if not (0 < low < high) or not (low <= zone1_water_target <= high):
            raise ValueError(
                f"Zone-1 target {zone1_water_target} °C outside {low:g}-{high:g} °C"
            )
        new_zone1_target = int(round(zone1_water_target))
    elif new_mode != status.mode and status.zone1_water_temp:
        low, high = target_status.zone1_water_range
        if not (0 < low < high):
            raise ValueError(
                f"Invalid Zone-1 water range {low:g}-{high:g} °C for mode {new_mode}"
            )
        new_zone1_target = int(round(max(low, min(float(status.zone1_target), high))))
    new_zone2_target = status.zone2_target
    if zone2_water_target is not None:
        if not status.zone2_water_temp:
            raise UnsupportedC3Write(
                "Zone-2 water setpoint writes require water-temperature control"
            )
        if new_zone2_curve:
            raise UnsupportedC3Write(ATW_ZONE2_CURVE_TARGET_REFUSED)
        low2, high2 = target_status.zone2_water_range
        if not (0 < low2 < high2) or not (low2 <= zone2_water_target <= high2):
            raise ValueError(
                f"Zone-2 target {zone2_water_target} °C outside {low2:g}-{high2:g} °C"
            )
        new_zone2_target = int(round(zone2_water_target))
    elif new_mode != status.mode and status.double_zone and status.zone2_water_temp:
        low2, high2 = target_status.zone2_water_range
        if not (0 < low2 < high2):
            raise ValueError(
                f"Invalid Zone-2 water range {low2:g}-{high2:g} °C for mode {new_mode}"
            )
        new_zone2_target = int(
            round(max(low2, min(float(status.zone2_target), high2)))
        )
    new_room_target = status.room_target
    if room_target is not None:
        if status.zone1_water_temp:
            raise UnsupportedC3Write(
                "Room setpoint writes are only supported with room-temperature control"
            )
        if not (0 < status.room_min < status.room_max) or not (
            status.room_min <= room_target <= status.room_max
        ):
            raise ValueError(
                f"Room target {room_target} °C outside "
                f"{status.room_min:g}-{status.room_max:g} °C"
            )
        new_room_target = round(float(room_target) * 2) / 2
    return replace(
        status,
        mode=new_mode,
        zone1_power=new_zone1_power,
        zone2_power=new_zone2_power,
        zone1_curve=new_zone1_curve,
        zone2_curve=new_zone2_curve,
        dhw_power=new_dhw_power,
        tbh=new_tbh,
        fast_dhw=new_fast_dhw,
        dhw_target=new_dhw_target,
        zone1_target=new_zone1_target,
        zone2_target=new_zone2_target,
        room_target=new_room_target,
    )


def build_basic_set(status: C3BasicStatus) -> str:
    """Build the basic SET frame that writes ``status`` back to the device."""
    power = (
        (0x01 if status.zone1_power else 0)
        | (0x02 if status.zone2_power else 0)
        | (0x04 if status.dhw_power else 0)
    )
    flags = (
        (0x01 if status.zone1_curve else 0)
        | (0x02 if status.zone2_curve else 0)
        | (0x04 if status.tbh else 0)
        | (0x08 if status.fast_dhw else 0)
    )
    body = bytes([
        BODY_BASIC,
        power,
        status.mode,
        status.zone1_target,
        status.zone2_target,
        status.dhw_target,
        int(round(status.room_target * 2)),
        flags,
    ])
    return build_c3_frame(MSG_SET, body)


def _encode_silence_set_flags(
    query_flags: int, on: bool, silent_level: int | None
) -> int:
    """Translate 0x05 QUERY flags byte to 0x05 SET flags byte (#139).

    Midea C3 uses different bit positions in 0x05 QUERY replies vs 0x05 SET
    commands (confirmed against ``midea-local`` ``C3SilentLevel`` /
    ``C3SilenceBody`` and Airwell Wellea Split live tests on #139):

      QUERY (0x05 reply):  bit 0 = ON, bit 1 = timer1, bit 2 = timer2, bit 3 = Super Silent
      SET   (0x05 write):  bit 0 = ON, bit 1 = Super Silent (0x03), bit 2 = timer1, bit 3 = timer2
    """
    upper = query_flags & 0xF0
    timer1 = 0x04 if (query_flags & 0x02) else 0
    timer2 = 0x08 if (query_flags & 0x04) else 0
    query_super = bool(query_flags & 0x08)

    if silent_level is None:
        mode_bits = (0x03 if query_super else 0x01) if on else 0x00
    elif silent_level == 0:
        mode_bits = 0x00
    elif silent_level == 1:
        mode_bits = 0x01
    else:
        mode_bits = 0x03
    return upper | mode_bits | timer1 | timer2


def build_feature_set(
    query_body: bytes | bytearray,
    on: bool,
    *,
    silent_level: int | None = None,
) -> str:
    """Build a silence/ECO SET from that feature's query body, keeping schedules.

    The device's timer bytes are copied from ``query_body`` (unlike
    midea-local, which zeroes them) so the owner's schedules survive. A reply
    too short to carry the whole schedule is rejected rather than zero-filled.

    For Silence (``0x05``), the flags byte is translated from QUERY bit layout
    (bit 1 = timer1, bit 2 = timer2, bit 3 = Super Silent) to SET bit layout
    (bit 1 = Super Silent, bit 2 = timer1, bit 3 = timer2; matching
    ``midea-local`` ``C3SilentLevel.SUPER_SILENT = 0x03``):
      - ``0`` (Off): ``0x00`` + preserved timer enable bits & schedule bytes.
      - ``1`` (Level 1): ``0x01`` + preserved timer enable bits & schedule bytes.
      - ``2`` (Level 2 / Super Silent): ``0x03`` + preserved timer enable bits & schedule bytes.
    """
    if not query_body or query_body[0] not in _FEATURE_SET_LEN:
        raise ValueError("not a silence/ECO query body")
    body_type = query_body[0]
    if silent_level is not None:
        if body_type != BODY_SILENCE:
            raise ValueError("silent_level is only valid for Silence (0x05) writes")
        if silent_level not in (0, 1, 2):
            raise ValueError(f"silent_level must be 0, 1, or 2, got {silent_level!r}")
        if (silent_level == 0) == on:
            raise ValueError(
                f"inconsistent on={on!r} for silent_level={silent_level!r}"
            )
    payload = bytearray(query_body[1:])
    if len(payload) < _FEATURE_QUERY_MIN_LEN[body_type]:
        raise ValueError(
            f"incomplete 0x{body_type:02x} reply ({len(payload)} data bytes); "
            "refusing to overwrite the device's schedule"
        )
    size = _FEATURE_SET_LEN[body_type]
    payload = (payload + bytearray(size))[:size]
    if body_type == BODY_SILENCE:
        payload[0] = _encode_silence_set_flags(payload[0], on, silent_level)
    else:
        payload[0] = (payload[0] & ~0x01) | (0x01 if on else 0)
    return build_c3_frame(MSG_SET, bytes([body_type]) + bytes(payload))


__all__ = [
    "ATW_ZONE1_CURVE_TARGET_REFUSED",
    "ATW_ZONE2_CURVE_TARGET_REFUSED",
    "BODY_BASIC",
    "BODY_ECO",
    "BODY_SILENCE",
    "C3BasicStatus",
    "C3_MODE_AUTO",
    "C3_MODE_COOL",
    "C3_MODE_HEAT",
    "FEATURE_ECO",
    "FEATURE_SILENT",
    "UnsupportedC3Write",
    "apply_basic_changes",
    "build_basic_set",
    "build_feature_set",
    "decode_c3_basic",
]
