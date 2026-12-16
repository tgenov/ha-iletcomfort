"""KJRH-120L write builders, range validation, climate views, and write planning."""

from __future__ import annotations

import math
from collections.abc import Mapping

from ...commands import (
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
from ..its import ITSStatus
from ..views import (
    HVAC_AUTO,
    HVAC_COOL,
    HVAC_HEAT,
    HVAC_OFF,
    KJRH120L_ZONE1_READ_ONLY,
    ClimateView,
    EntitySupport,
    ViewContext,
    legacy_climate_view,
)
from ..write import (
    C3_CONTROL_DISABLED,
    STATUS_NOT_REPORTED,
    FreshRead,
    WriteContext,
    WritePlan,
    WriteRefused,
)
from .decode import (
    KJRH120L_DHW_TEMP_MAX,
    KJRH120L_DHW_TEMP_MIN,
    KJRH120L_RUN_MODE_AUTO,
    KJRH120L_RUN_MODE_COOL,
    KJRH120L_RUN_MODE_HEAT,
    KJRH120L_SILENT_ENABLE,
    KJRH120L_SILENT_FIELDS,
    KJRH120L_SILENT_LEVEL,
    KJRH120L_SILENT_SUBTYPE,
    KJRH120L_SILENT_TIMER1_ENABLE,
    KJRH120L_SILENT_TIMER2_ENABLE,
    kjrh120l_has_zone1,
    kjrh120l_silent_block,
    kjrh120l_status,
)

# Group 00 field ids of the 2026-12-01 capture (#69), all read back.
KJRH120L_FIELD_TBH = 0x0A
KJRH120L_FIELD_FAST_DHW = 0x0B
KJRH120L_FIELD_ZONE1_COOL_CURVE = 0x35
KJRH120L_FIELD_ZONE1_CURVE = 0x36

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

_RUN_MODE_INTENTS: dict[str, int] = {
    "heat": KJRH120L_RUN_MODE_HEAT,
    "cool": KJRH120L_RUN_MODE_COOL,
    "auto": KJRH120L_RUN_MODE_AUTO,
}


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


_KJRH120L_DUAL_HVAC_MODES = (HVAC_OFF, HVAC_HEAT, HVAC_COOL, HVAC_AUTO)
_KJRH120L_RUN_MODE_TO_HVAC = {
    KJRH120L_RUN_MODE_HEAT: HVAC_HEAT,
    KJRH120L_RUN_MODE_COOL: HVAC_COOL,
    KJRH120L_RUN_MODE_AUTO: HVAC_AUTO,
}


def kjrh120l_climate_view(status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
    """Climate view: DHW control on pure-DHW units, a read-only Zone-1 card on dual.

    A latched dual unit keeps showing the Zone-1 mode and setpoint (body[8],
    body[11..12]) rather than DHW power/setpoint (body[10], body[15]), so a
    unit heating Zone 1 with DHW off reports its active Zone-1 mode (#131).
    """
    dual = kjrh120l_is_dual(status, ctx.kjrh120l_zone1_latched)
    if dual:
        kjrh = kjrh120l_status(status)
        if kjrh.zone1_power is True and kjrh.run_mode is not None:
            hvac_mode = _KJRH120L_RUN_MODE_TO_HVAC.get(kjrh.run_mode, HVAC_OFF)
        else:
            hvac_mode = HVAC_OFF
        z1_range = kjrh120l_zone1_range(status) if status is not None else None
        low, high = (
            (float(z1_range[0]), float(z1_range[1]))
            if z1_range is not None
            else (float(KJRH120L_TEMP_MIN), float(KJRH120L_TEMP_MAX))
        )
        return ClimateView(
            hvac_modes=_KJRH120L_DUAL_HVAC_MODES,
            hvac_mode=hvac_mode,
            target_temperature=kjrh.zone1_setpoint,
            target_temperature_step=1.0,
            min_temp=low,
            max_temp=high,
            supports_target_temperature=False,
            supports_turn_on_off=False,
            read_only_reason=KJRH120L_ZONE1_READ_ONLY,
        )
    dhw_range = kjrh120l_dhw_range(status)
    temp_bounds = (
        (float(dhw_range[0]), float(dhw_range[1]))
        if dhw_range is not None
        else (float(KJRH120L_TEMP_MIN), float(KJRH120L_TEMP_MAX))
    )
    return legacy_climate_view(
        status,
        lambda _set_mode: temp_bounds,
    )


def kjrh120l_zone1_target_support(
    status: ITSStatus | None, latched: bool
) -> EntitySupport:
    """Return the Zone 1 Target and Mode support, which follows the weather curve.

    Both write field 0x04, so both need the curve known to be off. While it is
    on or unknown, Zone 1 Target is unavailable (as in Auto, where no range is
    decoded) and Mode keeps its state but refuses a change with the reason.
    ``plan_kjrh120l_write`` refuses the same writes as the last guard.

    ``read_only_reason`` mirrors the Mode refusal text enforced by
    ``plan_kjrh120l_write`` before any cloud I/O. Zone 1 Target never shows
    it, because it goes unavailable instead.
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
