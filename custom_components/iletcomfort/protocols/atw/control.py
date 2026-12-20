"""ATW (171H120F) climate/DHW views and C3 basic/feature write planning (#110, #151)."""

from __future__ import annotations

from typing import Any

from ...commands import (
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
    SetTbhCommand,
    SetZoneCurveCommand,
    SetZonePowerCommand,
    SetZoneRunModeCommand,
    SetZoneTargetCommand,
)
from ...dollin_protocol import ApiError
from ..codecs import build_c3_query
from ..its import ITSStatus
from ..standard import default_climate_temp_bounds
from ..views import (
    ATW_CONTROL_DISABLED,
    C3_FALLBACK_RANGE,
    HEAT_OFF_MODES,
    HVAC_COOL,
    HVAC_HEAT,
    HVAC_OFF,
    NO_ZONE2_VIEW,
    ClimateView,
    ViewContext,
    legacy_climate_view,
    read_only_c3_hvac_modes,
)
from ..write import (
    C3_CONTROL_DISABLED,
    KJRH120L_ONLY_ZONE1,
    FreshRead,
    WriteContext,
    WritePlan,
    WriteRefused,
)
from .c3_basic import (
    ATW_ZONE1_CURVE_TARGET_REFUSED,
    ATW_ZONE2_CURVE_TARGET_REFUSED,
    BODY_BASIC,
    BODY_ECO,
    BODY_SILENCE,
    C3_MODE_COOL,
    C3_MODE_HEAT,
    C3BasicStatus,
    apply_basic_changes,
    build_basic_set,
    build_feature_set,
    decode_c3_basic,
)
from .decode import atw_c3_basic

ATW_LEGACY_WRITE_REFUSED = (
    "Legacy ITS commands are not supported on ATW (171H120F) units; "
    "use the C3 basic entities (with C3 basic control enabled in options)"
)

# The water heater's displayed range when the unit reports no valid DHW
# limits: Home Assistant's WaterHeaterEntity default of 110-140 °F in °C.
ATW_DHW_FALLBACK_RANGE = ((110 - 32) / 1.8, (140 - 32) / 1.8)


def atw_climate_temp_bounds(
    status: ITSStatus | None, set_mode: int | None
) -> tuple[float, float]:
    """Zone-1 bounds of a read-only/legacy ATW climate (C3 range, else mode defaults)."""
    basic = atw_c3_basic(status)
    if isinstance(basic, C3BasicStatus):
        low, high = (
            basic.zone1_water_range
            if basic.zone1_water_temp
            else (basic.room_min, basic.room_max)
        )
        if 0 < low < high:
            return float(low), float(high)
    return default_climate_temp_bounds(set_mode)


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
    """Zone-1 selectable modes: Off, Heat (when capable), Cool (when capable, #138)."""
    modes: list[str] = [HVAC_OFF]
    if basic.cap_heat or (basic.zone1_power and not basic.is_cooling_mode):
        modes.append(HVAC_HEAT)
    if basic.cap_cool or basic.is_cooling_mode:
        modes.append(HVAC_COOL)
    return tuple(modes)


def _c3_zone2_controlled_modes(basic: C3BasicStatus) -> tuple[str, ...]:
    # Zone 2 only sends SetZonePowerCommand (Heat/Off); Cool is listed only to
    # report a unit that is already cooling.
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
    basic = atw_c3_basic(status)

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
        temperature_refusal=(
            ATW_ZONE1_CURVE_TARGET_REFUSED
            if basic.zone1_water_temp and basic.zone1_curve
            else None
        ),
    )


def atw_zone2_climate_view(status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
    """Zone-2 climate view for dual-zone ATW units (#151).

    Unavailable unless the C3 basic status reports ``double_zone``; read-only
    without the opt-in; with it, Heat/Off and (water-mode) target control.
    """
    basic = atw_c3_basic(status)
    if not isinstance(basic, C3BasicStatus):
        return NO_ZONE2_VIEW
    control = ctx.c3_basic_control
    if control:
        modes = _c3_zone2_controlled_modes(basic)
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
        temperature_refusal=(
            ATW_ZONE2_CURVE_TARGET_REFUSED
            if writable and basic.zone2_water_temp and basic.zone2_curve
            else None
        ),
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
    decoded = atw_c3_basic(ctx.status)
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
        if command.mode == "off":
            return _c3_basic_plan(zone1_power=False)
        if command.mode == "heat":
            return _c3_basic_plan(zone1_power=True, mode=C3_MODE_HEAT)
        if command.mode == "cool":
            return _c3_basic_plan(zone1_power=True, mode=C3_MODE_COOL)
        raise WriteRefused(
            f"{command.mode} is not supported; only Heat, Cool, and Off can be set"
        )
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
    if isinstance(command, SetTbhCommand):
        return _c3_basic_plan(tbh=command.on)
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
