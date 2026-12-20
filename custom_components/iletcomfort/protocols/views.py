"""Pure, dialect-owned entity projections (#192).

A dialect projects what Home Assistant should expose for a device from the
decoded status and a small ``ViewContext`` (owner options and latched
observations). Platforms map these plain dataclasses onto HA entities and do
not branch on ``ModelProfile`` / ``sn8`` themselves.

Nothing here imports Home Assistant.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, replace
from typing import Any

from .its import MODE_COOL, MODE_HEAT, MODE_OFF, MODE_WATERPUMP, ITSStatus


@dataclass(frozen=True)
class ViewContext:
    """Owner options and latched observations a projection may depend on.

    ``c3_basic_control`` is the options-flow opt-in for ATW C3 basic writes.
    ``kjrh120l_zone1_latched`` is the coordinator's latched (and
    profile-gated) observation that a KJRH-120L unit has a Zone 1.
    ``writes_allowed`` is False in phone app coexistence mode, where the
    session refuses every write (#266); the projections then show state only.
    ``receives_push`` is True when the owner's options ask for MQTT push:
    always in phone app coexistence mode, and in HA-primary mode when the
    "Also receive MQTT push" option is on (#312) and the kill switch
    ``const.PRIMARY_PUSH_AVAILABLE`` is on. Only then can the ATW 0x04 frame
    arrive. It means "requested and allowed", not "the client is running":
    while ``sn8`` is still unknown the push client cannot start yet, but the
    push-only entities must stay ``possible`` so that they are added when the
    dialect settles to ATW. A dialect that does not allow push next to
    polling (``supports_primary_push``) exposes no push-only entity.
    ``push_live`` is False only in HA-primary mode with push requested, after
    push data could not arrive for longer than the grace period
    (``const.PUSH_OUTAGE_GRACE_SECONDS``, 60 s): the client is not
    running (a failed start, or the retry is pending) or the MQTT link is
    down (#315). Polling still drives every other entity there, so only the
    push-only data goes unavailable. In phone app mode it stays True: an MQTT
    outage there makes every entity unavailable through the coordinator.
    """

    c3_basic_control: bool = False
    kjrh120l_zone1_latched: bool = False
    writes_allowed: bool = True
    receives_push: bool = False
    push_live: bool = True


@dataclass(frozen=True)
class EntitySupport:
    """Whether one optional entity (or entity group) is supported.

    ``exists``    create it now.
    ``possible``  it exists now or may still appear later (keep listening);
                  when False the dialect can never expose it, so a stale
                  registry entry may be removed.
    ``available`` the data backing an already created entity is present.
    ``writable``  its writes are within the dialect's enabled write envelope.
    """

    exists: bool = False
    possible: bool = False
    available: bool = False
    writable: bool = False
    # Why the dialect refuses a write that the state alone rules out (e.g. the
    # KJRH-120L weather curve); the entity raises it before sending. None when
    # nothing in the state blocks a write.
    read_only_reason: str | None = None


UNSUPPORTED = EntitySupport()
# An always-present entity whose data is available (#315).
ALWAYS_AVAILABLE = EntitySupport(exists=True, possible=True, available=True)


@dataclass(frozen=True)
class EntityCapabilities:
    """Which optional entities the selected dialect exposes for this device.

    The always-present entities (main climate, sensors, binary sensors) are
    not listed. ``profile_settled`` is False while the ``sn8`` model code is
    still unknown: the default (STANDARD) dialect then decides ``exists``, but
    anything another dialect could expose stays ``possible``.
    """

    boost: EntitySupport = UNSUPPORTED
    mute: EntitySupport = UNSUPPORTED
    zone2_climate: EntitySupport = UNSUPPORTED
    dhw_water_heater: EntitySupport = UNSUPPORTED
    # ATW opt-in C3 switches: Weather Curve, Silent Mode and ECO Mode.
    c3_controls: EntitySupport = UNSUPPORTED
    zone2_curve: EntitySupport = UNSUPPORTED
    fast_dhw: EntitySupport = UNSUPPORTED
    tbh: EntitySupport = UNSUPPORTED
    # KJRH-120L Zone 1 entities: Zone 1 Power, DHW Power, Mode, DHW Setpoint,
    # Zone 1 Target, Zone 1 Active Target sensor (#489), Zone 1 Weather Curve,
    # Fast DHW, TBH, Silent Mode and Silent Level (#69).
    kjrh120l_zone1: EntitySupport = UNSUPPORTED
    # KJRH-120L Zone 1 Target and Mode writes: both send field 0x04, so both
    # need the Zone 1 weather curve known to be off (#69). ``available`` is
    # False and ``read_only_reason`` set while the curve is on or unknown.
    kjrh120l_zone1_target: EntitySupport = UNSUPPORTED
    # Read-only entities fed only by the MQTT 0x04 push (#129, #190): DHW
    # Active, Heating Active, TBH Running and Last Energy Update.
    push_operation: EntitySupport = UNSUPPORTED
    # The always-present IBH Running binary sensor (#315). Only its
    # availability is projected here. STANDARD and AQUAPURA decode IBH from a
    # polled frame; KJRH-120L, KJRH-120L2 and KJR-86T3 report it as unknown
    # (None, #130). All of them keep the default (always available). The ATW
    # dialect, where only the 0x04 push carries it, follows the push link
    # (``ViewContext.push_live``).
    ibh_running: EntitySupport = ALWAYS_AVAILABLE
    profile_settled: bool = True
    # Fallback DHW target range when the status frame does not carry live
    # bounds (projected by dialects with a fixed DHW fallback envelope).
    dhw_default_target_range: tuple[float, float] | None = None

    def widen_possible(self, other: EntityCapabilities) -> EntityCapabilities:
        """Return a copy that is also ``possible`` wherever ``other`` is."""
        changes: dict[str, Any] = {}
        for f in fields(self):
            mine = getattr(self, f.name)
            if not isinstance(mine, EntitySupport):
                continue
            theirs: EntitySupport = getattr(other, f.name)
            if theirs.possible and not mine.possible:
                changes[f.name] = replace(mine, possible=True)
        return replace(self, **changes)


# Capabilities whose ``possible`` depends only on the dialect (never on an owner
# option such as the C3 opt-in), so a stale registry entry can safely be
# removed when they are not possible. Do not add option-dependent entries:
# toggling the option would delete the entities and the user's customisations.
REMOVABLE_CAPABILITIES = frozenset({"boost", "mute"})

# Boost and Silent Mode on dialects that write them with the legacy ITS SET.
LEGACY_BOOST_MUTE = EntitySupport(exists=True, possible=True, available=True, writable=True)


# -- climate ----------------------------------------------------------------------

# HVAC modes as plain strings; HA's ``HVACMode`` values are identical.
HVAC_OFF = "off"
HVAC_HEAT = "heat"
HVAC_COOL = "cool"
HVAC_AUTO = "auto"
HVAC_FAN_ONLY = "fan_only"
LEGACY_HVAC_MODES = (HVAC_OFF, HVAC_HEAT, HVAC_COOL, HVAC_FAN_ONLY)
HEAT_OFF_MODES = (HVAC_OFF, HVAC_HEAT)

# Status-frame operating mode → HVAC mode (3 = Auto has no HA mode and reads Off).
_STATUS_MODE_TO_HVAC = {0: HVAC_OFF, 1: HVAC_HEAT, 2: HVAC_COOL, 4: HVAC_FAN_ONLY}
# HVAC mode → legacy SET mode byte, which selects the mode's temperature bounds.
_HVAC_TO_SET_MODE = {
    HVAC_OFF: MODE_OFF,
    HVAC_HEAT: MODE_HEAT,
    HVAC_COOL: MODE_COOL,
    HVAC_FAN_ONLY: MODE_WATERPUMP,
}

# User-facing refusals; kept identical to the pre-#192 climate entity messages.
FAN_ONLY_TEMPERATURE_REFUSED = "Temperature control is unavailable in Fan Only mode"
ATW_CONTROL_DISABLED = (
    "ATW (171H120F) control is disabled by default; enable "
    "experimental ATW control in the integration options"
)
KJRH120L_ZONE1_READ_ONLY = (
    "Zone-1 control is unavailable because its write command has not "
    "been validated; use the DHW setpoint entity for hot water"
)
# Phone app coexistence mode; identical to the session policy refusal (#266).
PHONE_APP_READ_ONLY = (
    "Control is disabled in phone app coexistence mode; "
    "switch to HA primary mode to send commands"
)
# Fallback range when a C3 basic zone reports zeroed or inverted limits.
C3_FALLBACK_RANGE = (10.0, 40.0)


@dataclass(frozen=True)
class ClimateView:
    """What a climate entity shows and accepts, projected by the dialect (#192).

    ``read_only_reason`` refuses every write (raised before anything is sent);
    ``temperature_refusal`` additionally refuses target-temperature writes.
    ``settable_hvac_modes`` lists the modes a write may select, or None when
    the dialect's ``plan_write`` decides. Target writes are clamped to
    ``[min_temp, max_temp]`` by the dialect's ``plan_write`` (``clamp``).
    """

    hvac_modes: tuple[str, ...]
    hvac_mode: str
    target_temperature: float | None
    target_temperature_step: float
    min_temp: float
    max_temp: float
    supports_target_temperature: bool
    supports_turn_on_off: bool
    available: bool = True
    read_only_reason: str | None = None
    temperature_refusal: str | None = None
    settable_hvac_modes: tuple[str, ...] | None = None

    def clamp(self, temperature: float) -> float:
        """Clamp a requested target into this view's bounds."""
        return max(self.min_temp, min(float(temperature), self.max_temp))


def status_hvac_mode(
    status: ITSStatus | None, status_modes: Mapping[int, str] | None = None
) -> str:
    """HVAC mode of a status frame's operating mode (unknown → off).

    ``status_modes`` lets a dialect whose status codes differ from the legacy
    ITS ones (AQUAPURA: 2 = DHW, 3 = Cool) supply its own table.
    """
    if status is None:
        return HVAC_OFF
    modes = _STATUS_MODE_TO_HVAC if status_modes is None else status_modes
    return modes.get(status.mode, HVAC_OFF)


def status_active_setpoint(status: ITSStatus) -> float:
    """Setpoint of the active mode in °C (falls back to the direct target byte)."""
    if status.t5s_def is not None:
        return status.t5s_def
    return float(status.set_temperature)


def legacy_climate_view(
    status: ITSStatus | None,
    bounds: Callable[[int | None], tuple[float, float]],
    *,
    hvac_modes: tuple[str, ...] = LEGACY_HVAC_MODES,
    step: float = 1.0,
    read_only_reason: str | None = None,
    controls_hidden: bool = False,
    zone1_target: float | None = None,
    status_modes: Mapping[int, str] | None = None,
) -> ClimateView:
    """Climate view driven by the status operating mode (legacy ITS semantics).

    ``bounds(set_mode)`` returns the dialect's ``(min, max)`` for the SET mode
    of the current HVAC mode. ``controls_hidden`` drops every feature (a
    read-only card); ``zone1_target`` replaces the active setpoint when given.
    """
    mode = status_hvac_mode(status, status_modes)
    low, high = bounds(_HVAC_TO_SET_MODE.get(mode))
    fan_only = mode == HVAC_FAN_ONLY
    target: float | None
    if status is None or fan_only:
        target = None
    elif zone1_target is not None:
        target = zone1_target
    else:
        target = status_active_setpoint(status)
    return ClimateView(
        hvac_modes=hvac_modes,
        hvac_mode=mode,
        target_temperature=target,
        target_temperature_step=step,
        min_temp=low,
        max_temp=high,
        supports_target_temperature=not controls_hidden and not fan_only,
        supports_turn_on_off=not controls_hidden,
        read_only_reason=read_only_reason,
        temperature_refusal=FAN_ONLY_TEMPERATURE_REFUSED if fan_only else None,
    )


def read_only_c3_hvac_modes(
    *, cap_heat: bool, cap_cool: bool, zone_power: bool, cooling: bool
) -> tuple[str, ...]:
    """HVAC modes a read-only C3 zone reports from its capability bits."""
    modes = [HVAC_OFF]
    if cap_heat or not cap_cool or (zone_power and not cooling):
        modes.append(HVAC_HEAT)
    if cap_cool or cooling:
        modes.append(HVAC_COOL)
    return tuple(modes)


# A unit without a C3 basic Zone 2: the Zone-2 entity stays unavailable.
NO_ZONE2_VIEW = ClimateView(
    hvac_modes=(HVAC_OFF,),
    hvac_mode=HVAC_OFF,
    target_temperature=None,
    target_temperature_step=1.0,
    min_temp=C3_FALLBACK_RANGE[0],
    max_temp=C3_FALLBACK_RANGE[1],
    supports_target_temperature=False,
    supports_turn_on_off=False,
    available=False,
    read_only_reason=ATW_CONTROL_DISABLED,
    settable_hvac_modes=HEAT_OFF_MODES,
)




# -- write policy (phone app coexistence mode, #266) -----------------------------


def dialect_context(ctx: ViewContext) -> ViewContext:
    """Return the context a dialect sees: no C3 opt-in when writes are off.

    The C3 opt-in has no effect while the session refuses writes, so the ATW
    dialect projects its read-only views and does not offer the opt-in
    entities. ``REMOVABLE_CAPABILITIES`` never depend on the opt-in, so this
    cannot make ``async_remove_unsupported`` delete registry entries.
    """
    if ctx.writes_allowed or not ctx.c3_basic_control:
        return ctx
    return replace(ctx, c3_basic_control=False)


def read_only_climate_view(view: ClimateView, ctx: ViewContext) -> ClimateView:
    """Show the climate state only when the session refuses writes."""
    if ctx.writes_allowed:
        return view
    return replace(
        view,
        hvac_modes=(view.hvac_mode,),
        supports_target_temperature=False,
        supports_turn_on_off=False,
        read_only_reason=PHONE_APP_READ_ONLY,
        temperature_refusal=None,
        settable_hvac_modes=(),
    )


def read_only_capabilities(
    caps: EntityCapabilities, ctx: ViewContext
) -> EntityCapabilities:
    """Mark every optional entity not writable when the session refuses writes.

    A dialect's ``read_only_reason`` becomes ``PHONE_APP_READ_ONLY``, so an
    entity that raises it gives the same text as the session refusal.
    """
    if ctx.writes_allowed:
        return caps
    changes: dict[str, Any] = {}
    for f in fields(caps):
        value = getattr(caps, f.name)
        if not isinstance(value, EntitySupport):
            continue
        if value.writable or value.read_only_reason is not None:
            changes[f.name] = replace(
                value,
                writable=False,
                read_only_reason=(
                    PHONE_APP_READ_ONLY if value.read_only_reason is not None else None
                ),
            )
    return replace(caps, **changes)


__all__ = [
    "ATW_CONTROL_DISABLED",
    "C3_FALLBACK_RANGE",
    "ClimateView",
    "dialect_context",
    "EntityCapabilities",
    "EntitySupport",
    "FAN_ONLY_TEMPERATURE_REFUSED",
    "HEAT_OFF_MODES",
    "KJRH120L_ZONE1_READ_ONLY",
    "LEGACY_BOOST_MUTE",
    "legacy_climate_view",
    "LEGACY_HVAC_MODES",
    "NO_ZONE2_VIEW",
    "PHONE_APP_READ_ONLY",
    "read_only_c3_hvac_modes",
    "read_only_capabilities",
    "read_only_climate_view",
    "REMOVABLE_CAPABILITIES",
    "status_active_setpoint",
    "status_hvac_mode",
    "UNSUPPORTED",
    "ViewContext",
]
