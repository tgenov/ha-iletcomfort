"""DHW Active and data-age entities for the ATW MQTT push (#129)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.binary_sensor import (
    PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS,
    ILetComfortBinarySensor,
)
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
    REGION_US,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.protocols import (
    EntitySupport,
    ViewContext,
    project_entity_capabilities,
)
from custom_components.iletcomfort.protocols.atw import decode_atw_status
from tests.snapshot_helpers import make_state
from tests.test_atw_push_faults_and_flags import (
    ENERGY_DHW,
    ENERGY_HEAT_IBH,
    STATUS_E8_CLEAR,
    _energy,
)

ATW_SN8 = "171H120F"


def _atw_state(energy: bytes | None = None):
    frames = {0x01: STATUS_E8_CLEAR}
    if energy is not None:
        frames[0x04] = energy
    return make_state(
        decode_atw_status(STATUS_E8_CLEAR), ITSSensors(), frames, sn8=ATW_SN8
    )


def _caps(sn8, state, *, receives_push: bool):
    return project_entity_capabilities(
        sn8, state, ViewContext(writes_allowed=not receives_push, receives_push=receives_push)
    )


# -- projection ------------------------------------------------------------------


def test_atw_in_phone_app_mode_exposes_push_operation_entities() -> None:
    caps = _caps(ATW_SN8, _atw_state(), receives_push=True)
    assert caps.push_operation == EntitySupport(
        exists=True, possible=True, available=True, writable=False
    )


def test_atw_without_push_does_not_expose_them() -> None:
    caps = _caps(ATW_SN8, _atw_state(), receives_push=False)
    assert caps.push_operation == EntitySupport()


@pytest.mark.parametrize("sn8", ["UNKNOWN8", "171000AU", "17100003", "17186T3A"])
def test_dialects_without_0x04_never_expose_them(sn8: str) -> None:
    state = make_state(ITSStatus(mode=1), ITSSensors(), sn8=sn8)
    assert _caps(sn8, state, receives_push=True).push_operation == EntitySupport()


def test_unknown_sn8_keeps_them_possible_in_push_mode() -> None:
    caps = _caps(None, None, receives_push=True)
    assert caps.push_operation.exists is False
    assert caps.push_operation.possible is True


# -- coordinator context ---------------------------------------------------------


def _coordinator(hass: HomeAssistant, mode: str) -> ILetComfortCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:APPL1:{mode}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: mode},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient"):
        return ILetComfortCoordinator(hass, entry)


async def test_view_context_receives_push_follows_operation_mode(
    hass: HomeAssistant,
) -> None:
    assert _coordinator(hass, OPERATION_MODE_PHONE_APP).view_context.receives_push
    assert not _coordinator(
        hass, OPERATION_MODE_HA_PRIMARY
    ).view_context.receives_push


# -- DHW Active entity -----------------------------------------------------------


def _dhw_active_entity(hass: HomeAssistant, state) -> ILetComfortBinarySensor:
    coord = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    coord.data = state
    (description,) = (
        d for d in PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS if d.key == "dhw_active"
    )
    return ILetComfortBinarySensor(coord, description)


async def test_dhw_active_is_unknown_until_the_first_0x04(hass: HomeAssistant) -> None:
    entity = _dhw_active_entity(hass, _atw_state())
    assert entity.is_on is None
    assert entity.unique_id == "APPL1_dhw_active"


async def test_dhw_active_follows_the_0x04_dhw_bit(hass: HomeAssistant) -> None:
    assert _dhw_active_entity(hass, _atw_state(ENERGY_DHW)).is_on is True


# -- Heating Active entity -------------------------------------------------------


def _heating_active_entity(hass: HomeAssistant, state) -> ILetComfortBinarySensor:
    coord = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    coord.data = state
    (description,) = (
        d for d in PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS if d.key == "heating_active"
    )
    return ILetComfortBinarySensor(coord, description)


async def test_heating_active_is_unknown_until_the_first_0x04(hass: HomeAssistant) -> None:
    entity = _heating_active_entity(hass, _atw_state())
    assert entity.is_on is None
    assert entity.unique_id == "APPL1_heating_active"
    assert entity.entity_category == EntityCategory.DIAGNOSTIC


async def test_heating_active_follows_the_0x04_heating_bit(hass: HomeAssistant) -> None:
    assert _heating_active_entity(hass, _atw_state(ENERGY_HEAT_IBH)).is_on is True
    assert _heating_active_entity(hass, _atw_state(ENERGY_DHW)).is_on is False


# -- TBH Running entity ----------------------------------------------------------


def _tbh_running_entity(hass: HomeAssistant, state) -> ILetComfortBinarySensor:
    coord = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    coord.data = state
    (description,) = (
        d for d in PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS if d.key == "tbh_running"
    )
    return ILetComfortBinarySensor(coord, description)


async def test_tbh_running_is_unknown_until_the_first_0x04(hass: HomeAssistant) -> None:
    entity = _tbh_running_entity(hass, _atw_state())
    assert entity.is_on is None
    assert entity.unique_id == "APPL1_tbh_running"
    assert entity.entity_category == EntityCategory.DIAGNOSTIC


async def test_tbh_running_follows_the_0x04_tbh_bit(hass: HomeAssistant) -> None:
    assert _tbh_running_entity(hass, _atw_state(_energy(0x0C))).is_on is True
    assert _tbh_running_entity(hass, _atw_state(ENERGY_DHW)).is_on is False


def setup_coordinator(hass: HomeAssistant, mode: str, sn8: str) -> ILetComfortCoordinator:
    """A loaded coordinator in ``mode`` with a snapshot for ``sn8``."""
    coord = _coordinator(hass, mode)
    coord.appliance_meta = {"applianceCode": "APPL1", "sn8": sn8}
    coord.data = _atw_state() if sn8 == ATW_SN8 else make_state(
        ITSStatus(mode=1), ITSSensors(), sn8=sn8
    )
    hass.data.setdefault(DOMAIN, {})[coord.entry.entry_id] = coord
    return coord


async def _setup_binary_sensors(hass: HomeAssistant, mode: str, sn8: str) -> list[str]:
    from custom_components.iletcomfort import binary_sensor

    coord = setup_coordinator(hass, mode, sn8)
    added: list[str] = []
    await binary_sensor.async_setup_entry(
        hass, coord.entry, lambda entities: added.extend(e.unique_id for e in entities)
    )
    return added


async def test_setup_adds_dhw_active_for_atw_in_phone_app_mode(hass: HomeAssistant) -> None:
    added = await _setup_binary_sensors(hass, OPERATION_MODE_PHONE_APP, ATW_SN8)
    assert "APPL1_dhw_active" in added
    assert "APPL1_heating_active" in added
    assert "APPL1_tbh_running" in added
    assert "APPL1_ibh_running" in added


async def test_setup_skips_dhw_active_in_ha_primary_mode(hass: HomeAssistant) -> None:
    added = await _setup_binary_sensors(hass, OPERATION_MODE_HA_PRIMARY, ATW_SN8)
    assert "APPL1_dhw_active" not in added
    assert "APPL1_heating_active" not in added
    assert "APPL1_tbh_running" not in added


async def test_setup_skips_dhw_active_for_standard(hass: HomeAssistant) -> None:
    added = await _setup_binary_sensors(hass, OPERATION_MODE_PHONE_APP, "UNKNOWN8")
    assert "APPL1_dhw_active" not in added
    assert "APPL1_heating_active" not in added
    assert "APPL1_tbh_running" not in added
