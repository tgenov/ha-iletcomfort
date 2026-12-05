"""Switch entities for the iLetComfort integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .commands import (
    HeatPumpCommand,
    SetBoostCommand,
    SetDhwPowerCommand,
    SetEcoModeCommand,
    SetFastDhwCommand,
    SetSilentModeCommand,
    SetTbhCommand,
    SetZoneCurveCommand,
    SetZonePowerCommand,
)
from .const import DOMAIN
from .coordinator import ILetComfortCoordinator
from .entity import (
    CapabilityGatedEntity,
    SupportSelector,
    async_add_kjrh120l_zone1_entities,
    async_add_supported,
    async_remove_unsupported,
    build_device_info,
)
from .protocols import HeatPumpState

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class ILetComfortSwitchDescription(SwitchEntityDescription):
    """Declarative switch description backed by ``HeatPumpState`` + ``HeatPumpCommand``."""

    is_on_fn: Callable[[HeatPumpState], bool | None]
    command_fn: Callable[[bool], HeatPumpCommand]
    support_fn: SupportSelector | None = None
    gate_value_on_support: bool = False


_BOOST_DESC = ILetComfortSwitchDescription(
    key="boost",
    translation_key="boost",
    icon="mdi:rocket-launch",
    is_on_fn=lambda state: state.boost_enabled,
    command_fn=lambda on: SetBoostCommand(enabled=on),
)

_KJRH120L_ZONE1_POWER_DESC = ILetComfortSwitchDescription(
    key="kjrh120l_zone1_power",
    translation_key="kjrh120l_zone1_power",
    icon="mdi:heating-coil",
    is_on_fn=lambda state: state.zone1_power,
    command_fn=lambda on: SetZonePowerCommand(zone=1, on=on),
)
_KJRH120L_DHW_POWER_DESC = ILetComfortSwitchDescription(
    key="kjrh120l_dhw_power",
    translation_key="kjrh120l_dhw_power",
    icon="mdi:water-boiler",
    is_on_fn=lambda state: state.dhw_power,
    command_fn=lambda on: SetDhwPowerCommand(on=on),
)
_KJRH120L_ZONE1_CURVE_DESC = ILetComfortSwitchDescription(
    key="kjrh120l_zone1_curve",
    translation_key="kjrh120l_zone1_curve",
    icon="mdi:chart-bell-curve-cumulative",
    is_on_fn=lambda state: state.zone1_curve_enabled,
    command_fn=lambda on: SetZoneCurveCommand(zone=1, enabled=on),
)
_KJRH120L_FAST_DHW_DESC = ILetComfortSwitchDescription(
    key="kjrh120l_fast_dhw",
    translation_key="kjrh120l_fast_dhw",
    icon="mdi:water-boiler-alert",
    is_on_fn=lambda state: state.fast_dhw_enabled,
    command_fn=lambda on: SetFastDhwCommand(enabled=on),
)
_KJRH120L_TBH_DESC = ILetComfortSwitchDescription(
    key="kjrh120l_tbh",
    translation_key="kjrh120l_tbh",
    icon="mdi:heating-coil",
    is_on_fn=lambda state: state.tbh_enabled,
    command_fn=lambda on: SetTbhCommand(on=on),
)
_KJRH120L_SILENT_DESC = ILetComfortSwitchDescription(
    key="kjrh120l_silent",
    translation_key="kjrh120l_silent",
    icon="mdi:volume-off",
    is_on_fn=lambda state: state.silent_enabled,
    command_fn=lambda on: SetSilentModeCommand(enabled=on),
)

_C3_CURVE_DESC = ILetComfortSwitchDescription(
    key="zone1_curve",
    translation_key="zone1_curve",
    icon="mdi:chart-bell-curve-cumulative",
    is_on_fn=lambda state: state.zone1_curve_enabled,
    command_fn=lambda on: SetZoneCurveCommand(zone=1, enabled=on),
    support_fn=lambda caps: caps.c3_controls,
    gate_value_on_support=True,
)
_C3_ZONE2_CURVE_DESC = ILetComfortSwitchDescription(
    key="zone2_curve",
    translation_key="zone2_curve",
    icon="mdi:chart-bell-curve-cumulative",
    is_on_fn=lambda state: state.zone2_curve_enabled,
    command_fn=lambda on: SetZoneCurveCommand(zone=2, enabled=on),
    support_fn=lambda caps: caps.c3_controls,
    gate_value_on_support=True,
)
_C3_FAST_DHW_DESC = ILetComfortSwitchDescription(
    key="fast_dhw",
    translation_key="fast_dhw",
    icon="mdi:water-boiler-alert",
    is_on_fn=lambda state: state.fast_dhw_enabled,
    command_fn=lambda on: SetFastDhwCommand(enabled=on),
    support_fn=lambda caps: caps.c3_controls,
    gate_value_on_support=True,
)

_C3_FEATURE_COMMANDS: dict[str, Callable[[bool], HeatPumpCommand]] = {
    "silent": lambda on: SetSilentModeCommand(enabled=on),
    "eco": lambda on: SetEcoModeCommand(enabled=on),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switch entities."""
    coordinator: ILetComfortCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_supported(
        coordinator,
        entry,
        async_add_entities,
        lambda caps: caps.boost,
        lambda: [ILetComfortBoostSwitch(coordinator)],
    )
    # Boost used to be created for every model; drop it where unsupported.
    async_remove_unsupported(
        coordinator,
        entry,
        "switch",
        [boost_unique_id(coordinator.appliance_code)],
        "boost",
    )
    async_add_kjrh120l_zone1_entities(
        coordinator,
        entry,
        async_add_entities,
        lambda: [
            ILetComfortKjrh120lZone1PowerSwitch(coordinator),
            ILetComfortKjrh120lDhwPowerSwitch(coordinator),
            ILetComfortKjrh120lZone1CurveSwitch(coordinator),
            ILetComfortKjrh120lFastDhwSwitch(coordinator),
            ILetComfortKjrh120lTbhSwitch(coordinator),
            ILetComfortKjrh120lSilentSwitch(coordinator),
        ],
    )
    async_add_supported(
        coordinator,
        entry,
        async_add_entities,
        lambda caps: caps.c3_controls,
        lambda: _build_c3_switches(coordinator),
    )


def boost_unique_id(appliance_code: str) -> str:
    """Return the Boost switch unique_id (pinned; see test_hardware_corpus)."""
    return f"{appliance_code}_boost"


def _build_c3_switches(coordinator: ILetComfortCoordinator) -> list[SwitchEntity]:
    """Build opt-in C3 basic switches for an ATW unit."""
    switches: list[SwitchEntity] = [
        ILetComfortC3CurveSwitch(coordinator),
        ILetComfortC3FeatureSwitch(
            coordinator,
            "silent",
            "Silent Mode",
            "mdi:volume-off",
            lambda state: state.silent_enabled,
        ),
        ILetComfortC3FeatureSwitch(
            coordinator,
            "eco",
            "ECO Mode",
            "mdi:leaf",
            lambda state: state.eco_enabled,
        ),
    ]
    caps = coordinator.entity_capabilities
    if caps.zone2_curve.exists:
        switches.append(ILetComfortC3Zone2CurveSwitch(coordinator))
    if caps.fast_dhw.exists:
        switches.append(ILetComfortC3FastDhwSwitch(coordinator))
    return switches


class ILetComfortSwitch(CapabilityGatedEntity, SwitchEntity):
    """Unified switch entity driven by ``ILetComfortSwitchDescription``."""

    _attr_has_entity_name = True
    entity_description: ILetComfortSwitchDescription

    def __init__(
        self,
        coordinator: ILetComfortCoordinator,
        description: ILetComfortSwitchDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.appliance_code}_{description.key}"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def is_on(self) -> bool | None:
        state = self.coordinator.data
        if state is None:
            return None
        desc = self.entity_description
        if desc.gate_value_on_support and desc.support_fn is not None:
            if not desc.support_fn(self.coordinator.entity_capabilities).available:
                return None
        return desc.is_on_fn(state)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_command(self.entity_description.command_fn(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_command(self.entity_description.command_fn(False))


class ILetComfortBoostSwitch(ILetComfortSwitch):
    """Switch entity for boost mode."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _BOOST_DESC)


class ILetComfortKjrh120lZone1PowerSwitch(ILetComfortSwitch):
    """KJRH-120L Zone 1 power, written with field 0x00."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _KJRH120L_ZONE1_POWER_DESC)


class ILetComfortKjrh120lDhwPowerSwitch(ILetComfortSwitch):
    """KJRH-120L DHW power for dual Zone-1 units, written with field 0x02."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _KJRH120L_DHW_POWER_DESC)


class ILetComfortKjrh120lZone1CurveSwitch(ILetComfortSwitch):
    """KJRH-120L Zone 1 weather curve, written with field 0x36."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _KJRH120L_ZONE1_CURVE_DESC)


class ILetComfortKjrh120lFastDhwSwitch(ILetComfortSwitch):
    """KJRH-120L Fast DHW, written with field 0x0b."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _KJRH120L_FAST_DHW_DESC)


class ILetComfortKjrh120lTbhSwitch(ILetComfortSwitch):
    """KJRH-120L tank backup heater (TBH), written with field 0x0a."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _KJRH120L_TBH_DESC)


class ILetComfortKjrh120lSilentSwitch(ILetComfortSwitch):
    """KJRH-120L Silent on/off, written as the full group 02 Silent block."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _KJRH120L_SILENT_DESC)


class ILetComfortC3CurveSwitch(ILetComfortSwitch):
    """Zone-1 weather-compensation curve on/off (sn8 171H120F)."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _C3_CURVE_DESC)


class ILetComfortC3Zone2CurveSwitch(ILetComfortSwitch):
    """Zone-2 weather-compensation curve on/off (dual-zone ATW units)."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _C3_ZONE2_CURVE_DESC)

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.entity_capabilities.zone2_curve.available
        )


class ILetComfortC3FastDhwSwitch(ILetComfortSwitch):
    """Fast DHW on/off (C3Basic flag bit 0x40 in status, bit 0x08 in SET)."""

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator, _C3_FAST_DHW_DESC)


def _c3_feature_command(feature: str) -> Callable[[bool], HeatPumpCommand]:
    def _build(on: bool) -> HeatPumpCommand:
        factory = _C3_FEATURE_COMMANDS.get(feature)
        if factory is None:
            raise HomeAssistantError(
                f"Unsupported C3 feature {feature!r}",
                translation_domain=DOMAIN,
                translation_key="unsupported_c3_feature",
                translation_placeholders={"feature": feature},
            )
        return factory(on)

    return _build


class ILetComfortC3FeatureSwitch(ILetComfortSwitch):
    """Silent / ECO mode; the device keeps its own timer schedule."""

    def __init__(
        self,
        coordinator: ILetComfortCoordinator,
        feature: str,
        name: str,
        icon: str,
        state_fn: Callable[[HeatPumpState], bool | None],
    ) -> None:
        del name  # display name comes from translation_key "{feature}_mode"
        super().__init__(
            coordinator,
            ILetComfortSwitchDescription(
                key=f"{feature}_mode",
                translation_key=f"{feature}_mode",
                icon=icon,
                is_on_fn=state_fn,
                command_fn=_c3_feature_command(feature),
                support_fn=lambda caps: caps.c3_controls,
                gate_value_on_support=True,
            ),
        )
