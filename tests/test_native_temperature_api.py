"""Native temperature API of the climate and water-heater entities (#219).

Home Assistant 2026.11 deprecates the climate and water-heater temperature
members (``temperature_unit``, ``current_temperature``, ``target_temperature``,
``target_temperature_high/low`` and their ``_attr_`` forms) in favour of the
``native_*`` names. The old names stop working in 2027.11. Source:
``homeassistant/components/climate/entity.py`` and
``homeassistant/components/water_heater/entity.py`` (2026.11.3), with the rule
in ``homeassistant/helpers/deprecation.py::migrate_deprecated_entity_members``.

Home Assistant before 2026.11 (the locked test target and the minimum in
``hacs.json``) reads only the old names. So each entity class provides the
native name and the old name together. These tests pin:

- (a) the 2026.11 rule: no entity class "provides the deprecated" name
  without the native name in the same class (else HA logs the warning);
- (b) native and old names give the same value;
- (c) the unit, values and bounds that HA shows, in metric and in a
  Fahrenheit-configured HA, are unchanged.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from homeassistant.components.climate import ClimateEntity
from homeassistant.components.water_heater import WaterHeaterEntity
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.climate import (
    ILetComfortC3Zone2Climate,
    ILetComfortClimate,
    _ILetComfortViewClimate,
)
from custom_components.iletcomfort.water_heater import ILetComfortDhw
from tests.test_c3_basic import (
    KAISAI_DUAL_ZONE,
    ROTENSO_BASELINE,
    _body,
    _coordinator,
)
from tests.test_climate import _climate

# Deprecated name -> its native replacement, as declared with
# DeprecatedEntityProperty / DeprecatedEntityAttr in HA 2026.11.3 for both
# ClimateEntity and WaterHeaterEntity.
_DEPRECATED_PROPERTIES = {
    "temperature_unit": "native_temperature_unit",
    "current_temperature": "native_current_temperature",
    "target_temperature": "native_target_temperature",
    "target_temperature_high": "native_target_temperature_high",
    "target_temperature_low": "native_target_temperature_low",
}
_DEPRECATED_ATTRS = {
    f"_attr_{old}": f"_attr_{new}" for old, new in _DEPRECATED_PROPERTIES.items()
}

_ENTITY_CLASSES: list[tuple[type, type]] = [
    (_ILetComfortViewClimate, ClimateEntity),
    (ILetComfortClimate, ClimateEntity),
    (ILetComfortC3Zone2Climate, ClimateEntity),
    (ILetComfortDhw, WaterHeaterEntity),
]


def _native_names(name: str) -> frozenset[str]:
    """Names that count as the native provider of ``name`` (HA 2026.11 rule)."""
    if name in _DEPRECATED_PROPERTIES:
        replacement = _DEPRECATED_PROPERTIES[name]
        return frozenset({replacement, f"_attr_{replacement}"})
    return frozenset({_DEPRECATED_ATTRS[name]})


def _deprecated_providers(cls: type, base: type) -> Iterator[str]:
    """Yield each deprecated name that HA 2026.11 would report for ``cls``.

    Mirrors ``migrate_deprecated_entity_members``: the most derived class that
    has the deprecated or a native name wins; it is reported when it is not
    the HA base class and has no native name.
    """
    for name in (*_DEPRECATED_PROPERTIES, *_DEPRECATED_ATTRS):
        native = _native_names(name)
        provider = next(
            (
                klass
                for klass in cls.__mro__
                if name in vars(klass) or not native.isdisjoint(vars(klass))
            ),
            None,
        )
        if provider is None or provider is base:
            continue
        if provider.__module__.startswith("homeassistant."):
            continue
        if native.isdisjoint(vars(provider)):
            yield f"{cls.__qualname__}.{name} (from {provider.__qualname__})"


@pytest.mark.parametrize(("cls", "base"), _ENTITY_CLASSES, ids=lambda c: c.__name__)
def test_no_deprecated_temperature_member_without_native(cls: type, base: type) -> None:
    """HA 2026.11 logs no 'provides the deprecated' warning for the class."""
    assert list(_deprecated_providers(cls, base)) == []


@pytest.mark.parametrize(("cls", "base"), _ENTITY_CLASSES, ids=lambda c: c.__name__)
def test_native_temperature_unit_is_celsius(cls: type, base: type) -> None:
    """The native unit is set on the class and stays Celsius."""
    assert cls._attr_native_temperature_unit == UnitOfTemperature.CELSIUS


def _climates() -> list[tuple[str, object]]:
    return [
        (
            "standard_heat",
            _climate(None, ITSSensors(twin_temp=21.0), ITSStatus(mode=1, t5s_def=35)),
        ),
        ("standard_unknown", _climate(None, ITSSensors(), ITSStatus(mode=4))),
        ("atw", _climate("171H120F", ITSSensors(th_temp=46.0), ITSStatus(mode=1))),
        ("aquapura", _climate("171000AU", ITSSensors(th_temp=40.0), ITSStatus(mode=1))),
        ("kjrh120l", _climate("17100003", ITSSensors(), ITSStatus(mode=1))),
    ]


@pytest.mark.parametrize(("name", "entity"), _climates(), ids=[n for n, _ in _climates()])
def test_climate_native_and_legacy_names_agree(name: str, entity) -> None:
    """Old HA reads the old names, new HA the native names: same values.

    HA 2026.11 reads the unit through ``native_temperature_unit``, which
    returns ``_attr_native_temperature_unit``; HA before 2026.11 has no such
    property, so the test reads the ``_attr_`` form.
    """
    assert entity._attr_native_temperature_unit == entity.temperature_unit
    assert entity.temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.native_current_temperature == entity.current_temperature
    assert entity.native_target_temperature == entity.target_temperature


def test_zone2_and_dhw_native_and_legacy_names_agree(hass: HomeAssistant) -> None:
    zone2 = ILetComfortC3Zone2Climate(_coordinator(hass, KAISAI_DUAL_ZONE))
    assert zone2._attr_native_temperature_unit == zone2.temperature_unit
    assert zone2.native_current_temperature is zone2.current_temperature is None
    assert zone2.native_target_temperature == zone2.target_temperature == 25.0

    for coordinator in (
        _coordinator(hass, _body(ROTENSO_BASELINE)),
        _coordinator(hass, None, sn8=None),
    ):
        dhw = ILetComfortDhw(coordinator)
        assert dhw._attr_native_temperature_unit == dhw.temperature_unit
        assert dhw.native_current_temperature == dhw.current_temperature
        assert dhw.native_target_temperature == dhw.target_temperature


def _shown(hass: HomeAssistant, entity, keys: tuple[str, ...]) -> dict[str, object]:
    entity.hass = hass
    attrs = {**entity.capability_attributes, **entity.state_attributes}
    return {key: attrs.get(key) for key in keys}


_CLIMATE_KEYS = ("current_temperature", "temperature", "min_temp", "max_temp", "target_temp_step")
_DHW_KEYS = ("current_temperature", "temperature", "min_temp", "max_temp", "target_temp_step")


@pytest.mark.parametrize(
    ("units", "expected"),
    [
        (
            METRIC_SYSTEM,
            {
                "current_temperature": 21.0,
                "temperature": 35.0,
                "min_temp": 10.0,
                "max_temp": 40.0,
                "target_temp_step": 1.0,
            },
        ),
        (
            US_CUSTOMARY_SYSTEM,
            {
                "current_temperature": 70.0,
                "temperature": 95.0,
                "min_temp": 50.0,
                "max_temp": 104.0,
                "target_temp_step": 1.0,
            },
        ),
    ],
    ids=["metric", "fahrenheit"],
)
def test_climate_shown_values_unchanged(hass: HomeAssistant, units, expected) -> None:
    hass.config.units = units
    entity = _climate(None, ITSSensors(twin_temp=21.0), ITSStatus(mode=1, t5s_def=35))
    assert _shown(hass, entity, _CLIMATE_KEYS) == expected


@pytest.mark.parametrize(
    ("units", "control", "expected"),
    [
        # Read-only: HA shows no target without TARGET_TEMPERATURE support.
        (
            METRIC_SYSTEM,
            False,
            {
                "current_temperature": None,
                "temperature": None,
                "min_temp": 25.0,
                "max_temp": 55.0,
                "target_temp_step": 1.0,
            },
        ),
        (
            METRIC_SYSTEM,
            True,
            {
                "current_temperature": None,
                "temperature": 25.0,
                "min_temp": 25.0,
                "max_temp": 55.0,
                "target_temp_step": 1.0,
            },
        ),
        (
            US_CUSTOMARY_SYSTEM,
            True,
            {
                "current_temperature": None,
                "temperature": 77.0,
                "min_temp": 77.0,
                "max_temp": 131.0,
                "target_temp_step": 1.0,
            },
        ),
    ],
    ids=["metric_read_only", "metric_control", "fahrenheit_control"],
)
def test_zone2_shown_values_unchanged(
    hass: HomeAssistant, units, control: bool, expected
) -> None:
    hass.config.units = units
    coordinator = _coordinator(hass, KAISAI_DUAL_ZONE)
    coordinator._c3_basic_control = control
    entity = ILetComfortC3Zone2Climate(coordinator)
    assert _shown(hass, entity, _CLIMATE_KEYS) == expected


@pytest.mark.parametrize(
    ("units", "known", "expected"),
    [
        (
            METRIC_SYSTEM,
            True,
            {
                "current_temperature": 16.0,
                "temperature": 55.0,
                "min_temp": 20.0,
                "max_temp": 60.0,
                "target_temp_step": 1.0,
            },
        ),
        (
            US_CUSTOMARY_SYSTEM,
            True,
            {
                "current_temperature": 61.0,
                "temperature": 131.0,
                "min_temp": 68.0,
                "max_temp": 140.0,
                "target_temp_step": 1.0,
            },
        ),
        # No status: HA's default 110-140 °F range, shown in the HA unit.
        (
            METRIC_SYSTEM,
            False,
            {
                "current_temperature": None,
                "temperature": None,
                "min_temp": 43.3,
                "max_temp": 60.0,
                "target_temp_step": 1.0,
            },
        ),
        (
            US_CUSTOMARY_SYSTEM,
            False,
            {
                "current_temperature": None,
                "temperature": None,
                "min_temp": 110.0,
                "max_temp": 140.0,
                "target_temp_step": 1.0,
            },
        ),
    ],
    ids=["metric", "fahrenheit", "metric_default_range", "fahrenheit_default_range"],
)
def test_dhw_shown_values_unchanged(hass: HomeAssistant, units, known, expected) -> None:
    hass.config.units = units
    coordinator = (
        _coordinator(hass, _body(ROTENSO_BASELINE))
        if known
        else _coordinator(hass, None, sn8=None)
    )
    entity = ILetComfortDhw(coordinator)
    assert _shown(hass, entity, _DHW_KEYS) == expected
