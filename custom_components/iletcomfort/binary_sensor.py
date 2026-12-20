"""Binary sensor entities for the iLetComfort integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ILetComfortCoordinator
from .entity import CapabilityGatedEntity, async_add_supported, build_device_info
from .protocols import EntityCapabilities, EntitySupport, HeatPumpState

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class ILetComfortBinarySensorDescription(BinarySensorEntityDescription):
    """Describe an iLetComfort binary sensor."""

    is_on_fn: Callable[[HeatPumpState], bool | None]
    # The dialect projection that backs the entity's data, if any (#315).
    support_fn: Callable[[EntityCapabilities], EntitySupport] | None = None


BINARY_SENSOR_DESCRIPTIONS: tuple[ILetComfortBinarySensorDescription, ...] = (
    ILetComfortBinarySensorDescription(
        key="compressor_running",
        translation_key="compressor_running",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda state: state.compressor_running,
    ),
    # On 171H120F (ATW) units only the MQTT 0x04 push carries the IBH bit, so
    # the state is unknown until a push arrives (phone app mode, #129). In
    # HA-primary mode with push it is unavailable while push data cannot
    # arrive (#315); other dialects keep it available.
    ILetComfortBinarySensorDescription(
        key="ibh_running",
        translation_key="ibh_running",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda state: state.ibh_running,
        support_fn=lambda caps: caps.ibh_running,
    ),
    ILetComfortBinarySensorDescription(
        key="error",
        translation_key="error",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda state: state.has_error,
    ),
)

# Fed only by the ATW MQTT 0x04 push (#129); created per the dialect's
# ``push_operation`` capability.
PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS: tuple[
    ILetComfortBinarySensorDescription, ...
] = (
    ILetComfortBinarySensorDescription(
        key="dhw_active",
        translation_key="dhw_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:water-boiler",
        is_on_fn=lambda state: state.dhw_active,
        support_fn=lambda caps: caps.push_operation,
    ),
    # 0x04 bit 0x01: heating operation, not Zone-1 power and not proven to be
    # the compressor (#129). Diagnostic only; never feeds Compressor Running
    # or the climate entity (AGENTS.md "Principles", P1/P6).
    ILetComfortBinarySensorDescription(
        key="heating_active",
        translation_key="heating_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:radiator",
        is_on_fn=lambda state: state.heating_active,
        support_fn=lambda caps: caps.push_operation,
    ),
    # 0x04 bit 0x08: tank backup heater running (#190, confirmed on one
    # 171H120F unit alongside 0x01 body[1] & 0x20 and a 2 V mains sag).
    # Diagnostic only; never feeds Compressor Running or the climate entity
    # (AGENTS.md "Principles", P1/P6).
    ILetComfortBinarySensorDescription(
        key="tbh_running",
        translation_key="tbh_running",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:heating-coil",
        is_on_fn=lambda state: state.tbh_running,
        support_fn=lambda caps: caps.push_operation,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensor entities."""
    coordinator: ILetComfortCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        ILetComfortBinarySensor(coordinator, description)
        for description in BINARY_SENSOR_DESCRIPTIONS
    )
    async_add_supported(
        coordinator,
        entry,
        async_add_entities,
        lambda caps: caps.push_operation,
        lambda: [
            ILetComfortBinarySensor(coordinator, description)
            for description in PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS
        ],
    )


class ILetComfortBinarySensor(CapabilityGatedEntity, BinarySensorEntity):
    """Binary sensor entity for iLetComfort heat pump."""

    _attr_has_entity_name = True
    entity_description: ILetComfortBinarySensorDescription

    def __init__(
        self,
        coordinator: ILetComfortCoordinator,
        description: ILetComfortBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.appliance_code}_{description.key}"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def is_on(self) -> bool | None:
        if self.coordinator.data is None:
            return None
        return self.entity_description.is_on_fn(self.coordinator.data)
