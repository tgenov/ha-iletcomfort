"""MQTT push alongside polling in HA-primary mode (#313, epic #312)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.config_flow import ILetComfortOptionsFlow
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_HA_PRIMARY_PUSH,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
    REGION_US,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.protocols import get_adapter
from tests.snapshot_helpers import make_state

ATW_SN8 = "171H120F"
PUSH_CLS = "custom_components.iletcomfort.coordinator.ILetComfortPushClient"


# -- dialect flag -------------------------------------------------------------


@pytest.mark.parametrize(
    ("sn8", "supported"),
    [
        (ATW_SN8, True),
        (None, False),
        ("171000AU", False),
        ("17100003", False),
        ("17100007", False),
        ("17186T3A", False),
        ("XXXXXXXX", False),
    ],
)
def test_supports_primary_push_only_on_atw(sn8: str | None, supported: bool) -> None:
    assert get_adapter(sn8).supports_primary_push is supported


@pytest.mark.parametrize(("sn8", "offered"), [(ATW_SN8, True), ("171000AU", False), (None, False)])
def test_options_flow_offers_primary_push_per_dialect(
    sn8: str | None, offered: bool
) -> None:
    entry = SimpleNamespace(entry_id="e")
    hass = SimpleNamespace(data={DOMAIN: {"e": SimpleNamespace(sn8=sn8)}})
    fake = SimpleNamespace(hass=hass, config_entry=entry)
    assert ILetComfortOptionsFlow._offers_primary_push(fake) is offered  # type: ignore[arg-type]


# -- coordinator lifecycle ------------------------------------------------------


def _coordinator(
    hass: HomeAssistant, mode: str, *, push: bool | None = None, sn8: str | None = ATW_SN8
) -> ILetComfortCoordinator:
    options: dict = {CONF_OPERATION_MODE: mode}
    if push is not None:
        options[CONF_HA_PRIMARY_PUSH] = push
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:APPL1:{mode}:{push}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options=options,
        version=2,
    )
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    if sn8 is not None:
        coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": sn8}
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )
    return coordinator


async def test_ha_primary_without_toggle_starts_no_push(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    with patch(PUSH_CLS) as push_cls:
        await coordinator.async_sync_push()
    push_cls.assert_not_called()
    assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL
    assert not coordinator.view_context.receives_push


async def test_ha_primary_toggle_on_atw_starts_push_and_keeps_polling(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock()
        await coordinator.async_sync_push()
    push_cls.assert_called_once()
    push_cls.return_value.async_start.assert_awaited_once()
    assert coordinator.update_interval is not None
    assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL
    assert coordinator.view_context.receives_push
    assert coordinator.entity_capabilities.push_operation.exists


async def test_ha_primary_toggle_on_other_dialect_starts_no_push(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True, sn8="171000AU")
    with patch(PUSH_CLS) as push_cls:
        await coordinator.async_sync_push()
    push_cls.assert_not_called()
    assert not coordinator.entity_capabilities.push_operation.exists


async def test_ha_primary_toggle_waits_for_sn8_then_starts(hass: HomeAssistant) -> None:
    """While sn8 is unknown no push starts; the entities stay possible."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True, sn8=None)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock()
        await coordinator.async_sync_push()
        push_cls.assert_not_called()
        assert coordinator.entity_capabilities.push_operation.possible

        coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
    push_cls.assert_called_once()


async def test_ha_primary_push_stops_when_dialect_changes(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    with patch(PUSH_CLS) as push_cls:
        client = push_cls.return_value
        client.async_start = AsyncMock()
        client.async_stop = AsyncMock()
        await coordinator.async_sync_push()

        coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": "171000AU"}
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
    client.async_stop.assert_awaited_once()
    assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL


async def test_ha_primary_push_start_failure_keeps_polling_and_does_not_retry(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
        assert coordinator.last_update_success is True
        assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL

        # A later poll must not mint a certificate again every 60 s.
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
    push_cls.assert_called_once()


async def test_ha_primary_mqtt_disconnect_keeps_entities_available(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    coordinator._apply_push_connected(True)
    coordinator._apply_push_connected(False)
    assert coordinator.last_update_success is True
    assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL


async def test_phone_app_mode_unchanged(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_PHONE_APP, sn8="171000AU")
    assert coordinator.view_context.receives_push
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock()
        await coordinator.async_sync_push()
    push_cls.assert_called_once()
    assert coordinator.update_interval is None
