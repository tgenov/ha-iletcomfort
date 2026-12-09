"""Sensor entities for the iLetComfort integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ILetComfortCoordinator
from .energy_sync import (
    SYNC_STATES,
    EnergyHistorySync,
    is_import_owner,
    sensor_attributes,
    sync_state,
)
from .entity import (
    CapabilityGatedEntity,
    async_add_kjrh120l_zone1_entities,
    async_add_supported,
    build_device_info,
)
from .error_codes import ERROR_CODES
from .protocols import EntityCapabilities, EntitySupport, HeatPumpState

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class ILetComfortSensorDescription(SensorEntityDescription):
    """Describe an iLetComfort sensor."""

    value_fn: Callable[[HeatPumpState], Any]
    attributes_fn: Callable[[HeatPumpState], dict[str, str] | None] | None = None
    # The dialect projection that backs the entity's data, if any (#315).
    support_fn: Callable[[EntityCapabilities], EntitySupport] | None = None


def _status_source_attributes(state: HeatPumpState) -> dict[str, str] | None:
    source = state.last_status_source
    return {"source": source} if source is not None else None


SENSOR_DESCRIPTIONS: tuple[ILetComfortSensorDescription, ...] = (
    ILetComfortSensorDescription(
        key="water_inlet",
        translation_key="water_inlet",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.water_inlet_temp,
    ),
    ILetComfortSensorDescription(
        key="water_outlet",
        translation_key="water_outlet",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.water_outlet_temp,
    ),
    ILetComfortSensorDescription(
        key="dhw_tank",
        translation_key="dhw_tank",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.dhw_tank_temp,
    ),
    ILetComfortSensorDescription(
        key="outdoor_ambient",
        translation_key="outdoor_ambient",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.outdoor_temp,
    ),
    ILetComfortSensorDescription(
        key="condenser",
        translation_key="condenser",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.condenser_temp,
    ),
    ILetComfortSensorDescription(
        key="evaporator",
        translation_key="evaporator",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.evaporator_temp,
    ),
    ILetComfortSensorDescription(
        key="refrigerant",
        translation_key="refrigerant",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.refrigerant_temp,
    ),
    ILetComfortSensorDescription(
        key="plate_hx",
        translation_key="plate_hx",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.plate_hx_temp,
    ),
    ILetComfortSensorDescription(
        key="compressor_freq",
        translation_key="compressor_freq",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.compressor_frequency,
    ),
    ILetComfortSensorDescription(
        key="total_energy",
        translation_key="total_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda state: state.total_energy_kwh,
    ),
    ILetComfortSensorDescription(
        key="comp_run_hours",
        translation_key="comp_run_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda state: state.compressor_run_hours,
    ),
    ILetComfortSensorDescription(
        key="pressure_high",
        translation_key="pressure_high",
        icon="mdi:gauge-full",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.high_pressure,
    ),
    ILetComfortSensorDescription(
        key="pressure_low",
        translation_key="pressure_low",
        icon="mdi:gauge-low",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.low_pressure,
    ),
    ILetComfortSensorDescription(
        key="error_code",
        translation_key="error_code",
        icon="mdi:alert-circle-outline",
        value_fn=lambda state: state.error_code,
        attributes_fn=lambda state: (
            ERROR_CODES.get(state.error_code, {}).copy()
            if state.error_code is not None
            else {}
        ),
    ),
    ILetComfortSensorDescription(
        key="odu_voltage",
        translation_key="odu_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.odu_voltage,
    ),
    # odu_current is decoded as fixed-point Amperes (raw 16-bit value / 256).
    # The ÷256 scale was confirmed against the official app for the MSC-70D2N8-A
    # (issue #11): raw 1024 -> 4.0 A. See decode_its_sensors() in api.py.
    ILetComfortSensorDescription(
        key="odu_current",
        translation_key="odu_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda state: state.odu_current,
    ),
    # Extended telemetry populated by ATW subtype 0x10 (verified on NØRDIS #120
    # and Airwell #139) or by a dialect that polls it (KJRH-120L2 pages, #272).
    # Disabled by default so other models do not gain noisy zero entities (#169).
    ILetComfortSensorDescription(
        key="water_flow",
        translation_key="water_flow",
        native_unit_of_measurement=UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.water_flow_m3h,
    ),
    ILetComfortSensorDescription(
        key="dc_voltage",
        translation_key="dc_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.dc_bus_voltage,
    ),
    ILetComfortSensorDescription(
        key="dc_current",
        translation_key="dc_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.dc_current,
    ),
    ILetComfortSensorDescription(
        key="exv_steps",
        translation_key="exv_steps",
        icon="mdi:valve",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.exv_opening,
    ),
    # ATW 0x10 / 0x0A values matched to the wired controller (#341, #366).
    # Diagnostic and disabled by default, like the other extended values.
    ILetComfortSensorDescription(
        key="heat_pump_capacity",
        translation_key="heat_pump_capacity",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.heat_pump_capacity_kw,
    ),
    ILetComfortSensorDescription(
        key="instant_power",
        translation_key="instant_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.instant_power_kw,
    ),
    ILetComfortSensorDescription(
        key="instant_renew_power",
        translation_key="instant_renew_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.instant_renew_power_kw,
    ),
    ILetComfortSensorDescription(
        key="instant_thermal_power",
        translation_key="instant_thermal_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.instant_thermal_power_kw,
    ),
    ILetComfortSensorDescription(
        key="suction_temp",
        translation_key="suction_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.suction_temp,
    ),
    ILetComfortSensorDescription(
        key="buffer_tank_temp",
        translation_key="buffer_tank_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.buffer_tank_temp,
    ),
    ILetComfortSensorDescription(
        key="compressor_target_freq",
        translation_key="compressor_target_freq",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.compressor_target_frequency,
    ),
    # Per-cycle run timer (confirmed to reset to 0 min when compressor stops,
    # #341): MEASUREMENT, not TOTAL_INCREASING.
    ILetComfortSensorDescription(
        key="comp_run_time",
        translation_key="comp_run_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.compressor_run_minutes,
    ),
    ILetComfortSensorDescription(
        key="fan_speed",
        translation_key="fan_speed",
        icon="mdi:fan",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.fan_speed_rpm,
    ),
    ILetComfortSensorDescription(
        key="compressor_current",
        translation_key="compressor_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.compressor_current,
    ),
    ILetComfortSensorDescription(
        key="total_thermal_energy",
        translation_key="total_thermal_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.total_thermal_energy_kwh,
    ),
)

# Data age (#129). A value is as old as the frame that carried it: in phone app
# mode the unit sends a 0x01 status frame only now and then, so the DHW tank
# temperature, setpoints and fault code can be hours old.
DATA_AGE_SENSOR_DESCRIPTIONS: tuple[ILetComfortSensorDescription, ...] = (
    ILetComfortSensorDescription(
        key="last_status_update",
        translation_key="last_status_update",
        icon="mdi:clock-check-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.last_status_update,
        attributes_fn=_status_source_attributes,
    ),
)

# Only where the MQTT 0x04 frame can arrive (``push_operation`` capability).
PUSH_DATA_AGE_SENSOR_DESCRIPTIONS: tuple[ILetComfortSensorDescription, ...] = (
    ILetComfortSensorDescription(
        key="last_energy_update",
        translation_key="last_energy_update",
        icon="mdi:clock-check-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.last_energy_update,
        support_fn=lambda caps: caps.push_operation,
    ),
)

# Read-only active Zone 1 target for dual KJRH-120L units (#489). Stays
# available when the Zone 1 weather curve is on (unlike the writable Zone 1
# Target number entity, which goes unavailable to block fixed-target writes).
KJRH120L_ZONE1_SENSOR_DESCRIPTIONS: tuple[ILetComfortSensorDescription, ...] = (
    ILetComfortSensorDescription(
        key="kjrh120l_zone1_target",
        translation_key="kjrh120l_zone1_target",
        icon="mdi:radiator",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.zone1_target_temp,
        support_fn=lambda caps: caps.kjrh120l_zone1,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensor entities."""
    coordinator: ILetComfortCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        ILetComfortSensor(coordinator, description)
        for description in (*SENSOR_DESCRIPTIONS, *DATA_AGE_SENSOR_DESCRIPTIONS)
    )
    async_add_supported(
        coordinator,
        entry,
        async_add_entities,
        lambda caps: caps.push_operation,
        lambda: [
            ILetComfortSensor(coordinator, description)
            for description in PUSH_DATA_AGE_SENSOR_DESCRIPTIONS
        ],
    )
    async_add_kjrh120l_zone1_entities(
        coordinator,
        entry,
        async_add_entities,
        lambda: [
            ILetComfortSensor(coordinator, description)
            for description in KJRH120L_ZONE1_SENSOR_DESCRIPTIONS
        ],
    )
    # Only when the entry has an energy-history sync (the label rule is set,
    # the option is on and the region has energy hosts, #275) and imports for
    # its appliance. A duplicate entry has the same unique IDs; HA sets up
    # entries concurrently, so it could win them and hide the owner's state.
    # When the option
    # is turned off later, the entities are not created again. Their registry
    # entries stay (unavailable), because a removal of option-dependent
    # entities deletes the user's customisations (AGENTS.md §4).
    sync = coordinator.energy_sync
    if sync is not None and is_import_owner(hass, entry):
        async_add_entities(
            [
                ILetComfortEnergyHistoryStatusSensor(coordinator, sync),
                ILetComfortEnergyHistoryLastSuccessSensor(coordinator, sync),
            ]
        )


class ILetComfortSensor(CapabilityGatedEntity, SensorEntity):
    """Sensor entity for iLetComfort heat pump."""

    _attr_has_entity_name = True
    entity_description: ILetComfortSensorDescription

    def __init__(
        self,
        coordinator: ILetComfortCoordinator,
        description: ILetComfortSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.appliance_code}_{description.key}"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def native_value(self) -> Any:
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(  # pyright: ignore[reportIncompatibleVariableOverride]
        self,
    ) -> dict[str, str] | None:
        """Expose description-provided attributes (e.g. panel fault details)."""
        attributes_fn = self.entity_description.attributes_fn
        if attributes_fn is None:
            return None
        data = self.coordinator.data
        return attributes_fn(data) if data is not None else None


class _EnergyHistorySensor(SensorEntity):
    """Base of the energy-history diagnostic sensors (#275).

    The state comes from the sync, not from the coordinator: the sync pushes
    each change (``EnergyHistorySync.async_add_listener``). There is no
    polling, and a failed device poll does not make these sensors unavailable.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _key: str

    def __init__(self, coordinator: ILetComfortCoordinator, sync: EnergyHistorySync) -> None:
        self._sync = sync
        self._attr_translation_key = self._key
        self._attr_unique_id = f"{coordinator.appliance_code}_{self._key}"
        self._attr_device_info = build_device_info(coordinator)

    async def async_added_to_hass(self) -> None:
        """Listen to the status changes of the sync."""
        await super().async_added_to_hass()
        self.async_on_remove(self._sync.async_add_listener(self.async_write_ha_state))


class ILetComfortEnergyHistoryStatusSensor(_EnergyHistorySensor):
    """State of the energy-history import: one of ``SYNC_STATES``."""

    _key = "energy_history_status"
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, coordinator: ILetComfortCoordinator, sync: EnergyHistorySync) -> None:
        super().__init__(coordinator, sync)
        self._attr_options = list(SYNC_STATES)
    # The backfill saves its progress once per day (up to MAX_BACKFILL_DAYS),
    # and each save updates the attributes. Keep them out of the history.
    _unrecorded_attributes = frozenset(
        {
            "last_backfill_day",
            "skipped_days",
            "host",
            "reason",
            "schedule",
            "last_error_kind",
            "last_error_code",
        }
    )
    _attr_icon = "mdi:database-clock-outline"

    @property
    def native_value(self) -> str:
        return sync_state(self._sync.status)

    @property
    def extra_state_attributes(  # pyright: ignore[reportIncompatibleVariableOverride]
        self,
    ) -> dict[str, Any]:
        """Dates, counts, codes and the host only: no energy value, serial or token."""
        return sensor_attributes(self._sync, self._sync.entry)


class ILetComfortEnergyHistoryLastSuccessSensor(_EnergyHistorySensor):
    """Time of the last sync run without an error. Unknown until the first one."""

    _key = "energy_history_last_success"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:database-check-outline"

    @property
    def native_value(self) -> datetime | None:
        return self._sync.status.last_success
