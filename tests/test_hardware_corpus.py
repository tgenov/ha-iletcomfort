"""Declarative Hardware Capture Corpus & HA entity-stability contract tests (#168).

This suite acts as the zero-regression gate for architectural refactors (EPIC #173):
1. Every real sanitized hardware capture in ``tests/corpus/*.json`` must decode
   identically across profile resolution, structural variant classification,
   status/sensors decoding, and ATW 0x10/0x0A overlays.
2. Every existing Home Assistant entity's ``unique_id``, ``device_class``,
   ``state_class``, and ``native_unit_of_measurement`` is pinned so no refactor
   can silently break user automations or HA Recorder / Energy history.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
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

from custom_components.iletcomfort.api import decode_its_sensors, decode_its_status
from custom_components.iletcomfort.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
    PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS,
)
from custom_components.iletcomfort.climate import ILetComfortClimate
from custom_components.iletcomfort.number import (
    ILetComfortKjrh120lDhwSetpoint,
    ILetComfortKjrh120lZone1Setpoint,
)
from custom_components.iletcomfort.protocols import (
    ViewContext,
    build_snapshot,
    flatten_status,
    get_adapter,
    project_entity_capabilities,
)
from custom_components.iletcomfort.protocols.atw import atw_sensors_are_placeholder
from custom_components.iletcomfort.protocols.profile import resolve_profile
from custom_components.iletcomfort.select import (
    KJRH120L_MODE_SELECT_DESCRIPTION,
    KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION,
    MUTE_SELECT_DESCRIPTION,
    ILetComfortSelect,
)
from custom_components.iletcomfort.sensor import (
    KJRH120L_ZONE1_SENSOR_DESCRIPTIONS,
    SENSOR_DESCRIPTIONS,
    ILetComfortEnergyHistoryLastSuccessSensor,
    ILetComfortEnergyHistoryStatusSensor,
    ILetComfortSensor,
)
from custom_components.iletcomfort.switch import (
    BOOST_SWITCH_DESCRIPTION,
    C3_TBH_SWITCH_DESCRIPTION,
    KJRH120L_DHW_POWER_SWITCH_DESCRIPTION,
    KJRH120L_FAST_DHW_SWITCH_DESCRIPTION,
    KJRH120L_SILENT_SWITCH_DESCRIPTION,
    KJRH120L_TBH_SWITCH_DESCRIPTION,
    KJRH120L_ZONE1_CURVE_SWITCH_DESCRIPTION,
    KJRH120L_ZONE1_POWER_SWITCH_DESCRIPTION,
    ILetComfortSwitch,
)
from custom_components.iletcomfort.water_heater import ILetComfortDhw

CORPUS_DIR = Path(__file__).parent / "corpus"


def _hex_csv(csv: str) -> bytes:
    return bytes(int(part, 16) for part in csv.split(","))


def _load_corpus() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for path in sorted(CORPUS_DIR.glob("*.json")):
        cases.extend(json.loads(path.read_text(encoding="utf-8")))
    assert cases, f"No corpus fixtures found in {CORPUS_DIR}"
    return cases


CORPUS_CASES = _load_corpus()


def _decode_corpus_case(case: dict[str, Any]) -> tuple[Any, Any, dict[int, bytes]]:
    """Decode status, sensors, and raw overlay frames for a corpus case.

    Supports both classic subtype-body fixtures (``frames``) and multi-command
    page/table dialects (``read_plan_replies``) executed through the adapter's
    production ``plan_status_read`` / ``plan_sensors_read`` plans.
    """
    sn8 = case["sn8"]
    adapter = get_adapter(sn8)
    if "read_plan_replies" in case:
        replies = case["read_plan_replies"]
        status = adapter.plan_status_read().decode(tuple(replies["status"]))
        sensors = (
            adapter.plan_sensors_read().decode(tuple(replies["sensors"]))
            if "sensors" in replies
            else None
        )
        return status, sensors, {}

    frames = case["frames"]
    status = adapter.decode_status(decode_its_status(_hex_csv(frames["0x01"])))
    sensors = None
    if "0x02" in frames:
        raw_0x02 = _hex_csv(frames["0x02"])
        if "expected_atw_0x02_placeholder" in case:
            assert (
                atw_sensors_are_placeholder(raw_0x02)
                is case["expected_atw_0x02_placeholder"]
            )
        sensors = decode_its_sensors(raw_0x02)

    if "0x10" in frames:
        assert sensors is not None

    raw_frames = {int(key, 16): _hex_csv(value) for key, value in frames.items()}
    return status, sensors, raw_frames


@pytest.mark.parametrize("case", CORPUS_CASES, ids=[c["id"] for c in CORPUS_CASES])
def test_hardware_corpus_decode_contract(case: dict[str, Any]) -> None:
    """Every pinned hardware capture must decode identically to its contract."""
    sn8 = case["sn8"]
    profile = resolve_profile(sn8)
    assert profile.value == case["expected_profile"]

    status, sensors, raw_frames = _decode_corpus_case(case)
    assert get_adapter(sn8).describe_variant(status) == case["expected_variant"]

    # Run the production snapshot builder (poll + MQTT push share it, #225)
    # rather than a hand-written copy of the overlay chain. This covers
    # decoding in poll mode only, not the coordinator's probe gating (e.g.
    # 0x0A is only queried after 0x10 succeeds, but #139 pins 0x0a alone).
    state = build_snapshot(get_adapter(sn8), status, sensors, raw_frames)
    assert state.profile is profile
    assert state.variant == case["expected_variant"]
    status = state.status
    sensors = state.sensors

    # Corpus keys use the flat diagnostics names (kjrh120l_* / atw_*, #236)
    # or dotted paths for nested sub-structs (e.g. kjrh120l2.zone1_power).
    flat_status = flatten_status(status)
    for field, expected in case.get("expected_status", {}).items():
        actual: Any = flat_status
        for part in field.split("."):
            actual = actual[part]
        assert actual == expected, (
            f"{case['id']} ({case['source_issue']}): status.{field}"
        )

    for field, expected in case.get("expected_sensors", {}).items():
        assert sensors is not None
        assert getattr(sensors, field) == expected, (
            f"{case['id']} ({case['source_issue']}): sensors.{field}"
        )


# ---------------------------------------------------------------------------
# Home Assistant Entity-Stability Contract (Recorder / Energy / Automations)
# ---------------------------------------------------------------------------
# Never mutate an existing entry's key, device_class, state_class, or unit in
# place — HA Recorder statistics and user automations depend on these tuples.
_PINNED_SENSORS: dict[str, tuple[Any, Any, Any]] = {
    "water_inlet": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "water_outlet": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "dhw_tank": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "outdoor_ambient": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "condenser": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "evaporator": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "refrigerant": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "plate_hx": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "compressor_freq": (
        SensorDeviceClass.FREQUENCY,
        SensorStateClass.MEASUREMENT,
        UnitOfFrequency.HERTZ,
    ),
    "total_energy": (
        SensorDeviceClass.ENERGY,
        SensorStateClass.TOTAL_INCREASING,
        UnitOfEnergy.KILO_WATT_HOUR,
    ),
    "comp_run_hours": (
        SensorDeviceClass.DURATION,
        SensorStateClass.TOTAL_INCREASING,
        UnitOfTime.HOURS,
    ),
    "pressure_high": (None, SensorStateClass.MEASUREMENT, None),
    "pressure_low": (None, SensorStateClass.MEASUREMENT, None),
    "error_code": (None, None, None),
    "odu_voltage": (
        SensorDeviceClass.VOLTAGE,
        SensorStateClass.MEASUREMENT,
        UnitOfElectricPotential.VOLT,
    ),
    "odu_current": (
        SensorDeviceClass.CURRENT,
        SensorStateClass.MEASUREMENT,
        UnitOfElectricCurrent.AMPERE,
    ),
    "water_flow": (
        SensorDeviceClass.VOLUME_FLOW_RATE,
        SensorStateClass.MEASUREMENT,
        UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
    ),
    "dc_voltage": (
        SensorDeviceClass.VOLTAGE,
        SensorStateClass.MEASUREMENT,
        UnitOfElectricPotential.VOLT,
    ),
    "dc_current": (
        SensorDeviceClass.CURRENT,
        SensorStateClass.MEASUREMENT,
        UnitOfElectricCurrent.AMPERE,
    ),
    "exv_steps": (None, SensorStateClass.MEASUREMENT, None),
    # ATW 0x10 / 0x0A values matched to the wired controller (#341, #366).
    "heat_pump_capacity": (
        SensorDeviceClass.POWER,
        SensorStateClass.MEASUREMENT,
        UnitOfPower.KILO_WATT,
    ),
    "suction_temp": (
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        UnitOfTemperature.CELSIUS,
    ),
    "compressor_target_freq": (
        SensorDeviceClass.FREQUENCY,
        SensorStateClass.MEASUREMENT,
        UnitOfFrequency.HERTZ,
    ),
    "comp_run_time": (
        SensorDeviceClass.DURATION,
        SensorStateClass.MEASUREMENT,
        UnitOfTime.MINUTES,
    ),
    "fan_speed": (None, SensorStateClass.MEASUREMENT, REVOLUTIONS_PER_MINUTE),
    "compressor_current": (
        SensorDeviceClass.CURRENT,
        SensorStateClass.MEASUREMENT,
        UnitOfElectricCurrent.AMPERE,
    ),
    "total_thermal_energy": (
        SensorDeviceClass.ENERGY,
        SensorStateClass.TOTAL_INCREASING,
        UnitOfEnergy.KILO_WATT_HOUR,
    ),
}

_PINNED_BINARY_SENSORS: dict[str, Any] = {
    "compressor_running": BinarySensorDeviceClass.RUNNING,
    "ibh_running": BinarySensorDeviceClass.RUNNING,
    "error": BinarySensorDeviceClass.PROBLEM,
}


# Push-only ATW binary sensors (#129, #190), created from ``push_operation``.
_PINNED_PUSH_OPERATION_BINARY_SENSORS: dict[str, Any] = {
    "dhw_active": (BinarySensorDeviceClass.RUNNING, None),
    "heating_active": (BinarySensorDeviceClass.RUNNING, EntityCategory.DIAGNOSTIC),
    "tbh_running": (BinarySensorDeviceClass.RUNNING, EntityCategory.DIAGNOSTIC),
}


def test_sensor_entity_stability_contract() -> None:
    """All existing sensor keys, device_classes, state_classes, and units stay stable."""
    actual = {
        desc.key: (
            desc.device_class,
            desc.state_class,
            desc.native_unit_of_measurement,
        )
        for desc in SENSOR_DESCRIPTIONS
    }
    for key, contract in _PINNED_SENSORS.items():
        assert key in actual, f"Pinned sensor key removed: {key}"
        assert actual[key] == contract, f"Sensor contract changed for {key}"


def test_binary_sensor_entity_stability_contract() -> None:
    """All existing binary sensor keys and device_classes stay stable."""
    actual = {desc.key: desc.device_class for desc in BINARY_SENSOR_DESCRIPTIONS}
    for key, device_class in _PINNED_BINARY_SENSORS.items():
        assert key in actual, f"Pinned binary sensor key removed: {key}"
        assert actual[key] == device_class


def test_push_operation_binary_sensor_stability_contract() -> None:
    """Push-only binary sensor keys, device classes and categories stay stable."""
    actual = {
        desc.key: (desc.device_class, desc.entity_category)
        for desc in PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS
    }
    assert actual == _PINNED_PUSH_OPERATION_BINARY_SENSORS


def test_platform_unique_id_stability_contract() -> None:
    """Platform unique_id formats stay stable across all entity classes."""
    coord = MagicMock()
    coord.appliance_code = "APPL123"
    coord.sn8 = None
    coord.appliance_meta = None
    coord.data = None

    assert ILetComfortClimate(coord).unique_id == "APPL123_climate"
    assert ILetComfortDhw(coord).unique_id == "APPL123_dhw"
    assert ILetComfortSwitch(coord, BOOST_SWITCH_DESCRIPTION).unique_id == "APPL123_boost"
    assert ILetComfortSwitch(coord, C3_TBH_SWITCH_DESCRIPTION).unique_id == "APPL123_tbh"
    assert ILetComfortSelect(coord, MUTE_SELECT_DESCRIPTION).unique_id == "APPL123_mute"
    assert (
        ILetComfortKjrh120lDhwSetpoint(coord).unique_id
        == "APPL123_kjrh120l_dhw_setpoint"
    )
    assert (
        ILetComfortKjrh120lZone1Setpoint(coord).unique_id
        == "APPL123_kjrh120l_zone1_setpoint"
    )
    assert [
        ILetComfortSensor(coord, d).unique_id for d in KJRH120L_ZONE1_SENSOR_DESCRIPTIONS
    ] == ["APPL123_kjrh120l_zone1_target"]
    assert (
        ILetComfortSelect(coord, KJRH120L_MODE_SELECT_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_mode"
    )
    assert (
        ILetComfortSwitch(coord, KJRH120L_ZONE1_POWER_SWITCH_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_zone1_power"
    )
    assert (
        ILetComfortSwitch(coord, KJRH120L_DHW_POWER_SWITCH_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_dhw_power"
    )
    # KJRH-120L controls from the 2026-12-01 capture (#69).
    assert (
        ILetComfortSwitch(coord, KJRH120L_ZONE1_CURVE_SWITCH_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_zone1_curve"
    )
    assert (
        ILetComfortSwitch(coord, KJRH120L_FAST_DHW_SWITCH_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_fast_dhw"
    )
    assert (
        ILetComfortSwitch(coord, KJRH120L_TBH_SWITCH_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_tbh"
    )
    assert (
        ILetComfortSwitch(coord, KJRH120L_SILENT_SWITCH_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_silent"
    )
    assert (
        ILetComfortSelect(coord, KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION).unique_id
        == "APPL123_kjrh120l_silent_level"
    )
    # Energy-history diagnostic sensors (#275): created only when the entry
    # has an energy-history sync.
    sync = MagicMock()
    assert (
        ILetComfortEnergyHistoryStatusSensor(coord, sync).unique_id
        == "APPL123_energy_history_status"
    )
    assert (
        ILetComfortEnergyHistoryLastSuccessSensor(coord, sync).unique_id
        == "APPL123_energy_history_last_success"
    )


@pytest.mark.parametrize("case", CORPUS_CASES, ids=lambda case: case["id"])
def test_boost_and_mute_exposure_contract(case: dict[str, Any]) -> None:
    """Boost and Silent Mode exposure contract across dialects (#192, #138).

    Deliberate changes:
    - KJRH-120L (#192) & KJRH-120L2 (#272): no legacy Boost/Silent write exists,
      so neither is exposed and stale registry entries are removed.
    - ATW (#138): no legacy Boost write exists, so Boost is not exposed;
      Silent Mode (``mute``) stays exposed.
    - KJR-86T3: Boost (Eco/Disparo TLV write) and Silent Mode are both exposed.
    """
    sn8 = case["sn8"]
    status, _sensors, _raw = _decode_corpus_case(case)
    state = build_snapshot(get_adapter(sn8), status, None, {})
    for latched in (False, True):
        for control in (False, True):
            caps = project_entity_capabilities(
                sn8, state, ViewContext(c3_basic_control=control, kjrh120l_zone1_latched=latched)
            )
            expect_boost = case["expected_profile"] in (
                "standard",
                "aquapura",
                "kjr86t3",
            )
            expect_mute = case["expected_profile"] not in ("kjrh120l", "kjrh120l2")
            assert caps.boost.exists is expect_boost
            assert caps.mute.exists is expect_mute
            assert caps.boost.possible is expect_boost
            assert caps.mute.possible is expect_mute
