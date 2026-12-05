"""Typed, single-intent semantic write commands for iLetComfort heat pumps (#113).

Each command dataclass represents exactly one user action. Validation happens
at construction time so invalid or contradictory command combinations cannot be
represented or passed across the entity → coordinator boundary.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

HvacModeIntent = Literal["off", "heat", "cool", "fan_only"]
ZoneRunModeIntent = Literal["heat", "cool", "auto"]
ZoneNumber = Literal[1, 2]

_VALID_HVAC_MODES = frozenset(("off", "heat", "cool", "fan_only"))
_VALID_ZONE_RUN_MODES = frozenset(("heat", "cool", "auto"))
_VALID_ZONES = frozenset((1, 2))


def _require_finite_temp(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    return float(value)


def _require_zone(zone: int) -> ZoneNumber:
    if not isinstance(zone, bool) and isinstance(zone, int):
        if zone == 1:
            return 1
        if zone == 2:
            return 2
    raise ValueError(f"Zone must be 1 or 2, got {zone!r}")


@dataclass(frozen=True)
class SetPowerCommand:
    """Power the primary climate zone on (restoring last state) or off."""

    on: bool


@dataclass(frozen=True)
class SetHvacModeCommand:
    """Set the primary climate entity's HVAC mode."""

    mode: HvacModeIntent

    def __post_init__(self) -> None:
        if self.mode not in _VALID_HVAC_MODES:
            raise ValueError(f"Unsupported HVAC mode intent {self.mode!r}")


@dataclass(frozen=True)
class SetTargetTemperatureCommand:
    """Set the primary climate entity's target temperature (°C)."""

    temperature: float

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "temperature", _require_finite_temp(self.temperature, "Target temperature")
        )


@dataclass(frozen=True)
class SetBoostCommand:
    """Toggle legacy ITS boost mode."""

    enabled: bool


@dataclass(frozen=True)
class SetSilentModeCommand:
    """Set silent/mute mode level (0=Off, 1=Level 1, 2=Level 2 / Super Silent)."""

    level: int | None = None
    enabled: bool | None = None

    def __post_init__(self) -> None:
        if self.level is None and self.enabled is None:
            raise ValueError("SetSilentModeCommand requires either level or enabled")
        if self.level is not None and self.enabled is not None:
            raise ValueError("SetSilentModeCommand cannot specify both level and enabled")
        if self.level is not None and (
            isinstance(self.level, bool)
            or not isinstance(self.level, int)
            or self.level not in (0, 1, 2)
        ):
            raise ValueError(f"Silent level must be 0, 1, or 2, got {self.level!r}")
        if self.enabled is not None and not isinstance(self.enabled, bool):
            raise ValueError(f"Silent enabled must be a bool, got {self.enabled!r}")


@dataclass(frozen=True)
class SetSilentLevelCommand:
    """Select the Silent level (KJRH-120L field 0x3b) without switching Silent on or off.

    ``super_silent`` False selects Silent, True selects Super silent.
    """

    super_silent: bool

    def __post_init__(self) -> None:
        if not isinstance(self.super_silent, bool):
            raise ValueError(
                f"Silent level super_silent must be a bool, got {self.super_silent!r}"
            )


@dataclass(frozen=True)
class SetEcoModeCommand:
    """Toggle ATW ECO mode (subtype 0x07)."""

    enabled: bool


@dataclass(frozen=True)
class SetDhwPowerCommand:
    """Power domestic hot water (DHW) on or off."""

    on: bool


@dataclass(frozen=True)
class SetDhwTargetCommand:
    """Set domestic hot water (DHW) target temperature (°C)."""

    temperature: float

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "temperature", _require_finite_temp(self.temperature, "DHW target")
        )


@dataclass(frozen=True)
class SetFastDhwCommand:
    """Toggle ATW Fast DHW boost."""

    enabled: bool


@dataclass(frozen=True)
class SetTbhCommand:
    """Switch the tank backup heater (TBH) on or off."""

    on: bool


@dataclass(frozen=True)
class SetZonePowerCommand:
    """Power Zone 1 or Zone 2 on or off."""

    zone: ZoneNumber
    on: bool

    def __post_init__(self) -> None:
        _require_zone(self.zone)


@dataclass(frozen=True)
class SetZoneTargetCommand:
    """Set Zone 1 or Zone 2 water target temperature (°C)."""

    zone: ZoneNumber
    temperature: float

    def __post_init__(self) -> None:
        _require_zone(self.zone)
        object.__setattr__(
            self, "temperature", _require_finite_temp(self.temperature, "Zone target")
        )


@dataclass(frozen=True)
class SetZoneRunModeCommand:
    """Switch Zone 1 run mode (KJRH-120L Heat/Cool/Auto paired with the Zone 1 setpoint)."""

    zone: Literal[1]
    mode: ZoneRunModeIntent

    def __post_init__(self) -> None:
        if isinstance(self.zone, bool) or not isinstance(self.zone, int) or self.zone != 1:
            raise ValueError(f"Run mode switching is only supported for Zone 1, got {self.zone!r}")
        if self.mode not in _VALID_ZONE_RUN_MODES:
            raise ValueError(f"Unsupported Zone run mode {self.mode!r}")


@dataclass(frozen=True)
class SetZoneCurveCommand:
    """Toggle weather-compensation curve for Zone 1 or Zone 2."""

    zone: ZoneNumber
    enabled: bool

    def __post_init__(self) -> None:
        _require_zone(self.zone)


HeatPumpCommand = (
    SetPowerCommand
    | SetHvacModeCommand
    | SetTargetTemperatureCommand
    | SetBoostCommand
    | SetSilentModeCommand
    | SetSilentLevelCommand
    | SetEcoModeCommand
    | SetDhwPowerCommand
    | SetDhwTargetCommand
    | SetFastDhwCommand
    | SetTbhCommand
    | SetZonePowerCommand
    | SetZoneTargetCommand
    | SetZoneRunModeCommand
    | SetZoneCurveCommand
)

__all__ = [
    "HeatPumpCommand",
    "HvacModeIntent",
    "SetBoostCommand",
    "SetDhwPowerCommand",
    "SetDhwTargetCommand",
    "SetEcoModeCommand",
    "SetFastDhwCommand",
    "SetHvacModeCommand",
    "SetPowerCommand",
    "SetSilentLevelCommand",
    "SetSilentModeCommand",
    "SetTargetTemperatureCommand",
    "SetTbhCommand",
    "SetZoneCurveCommand",
    "SetZonePowerCommand",
    "SetZoneRunModeCommand",
    "SetZoneTargetCommand",
    "ZoneNumber",
    "ZoneRunModeIntent",
]
