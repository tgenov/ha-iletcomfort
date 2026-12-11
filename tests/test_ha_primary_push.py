"""MQTT push alongside polling in HA-primary mode (#313, epic #312)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort import _async_update_listener, async_unload_entry, const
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
from tests.push_helpers import push_link
from tests.snapshot_helpers import make_state

ATW_SN8 = "171H120F"
PUSH_CLS = "custom_components.iletcomfort.push_supervisor.ILetComfortPushClient"
MONOTONIC = "custom_components.iletcomfort.coordinator.time.monotonic"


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


async def test_ha_primary_push_start_failure_retries_at_most_hourly(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    now = [1000.0]
    caplog.set_level(logging.DEBUG)
    with patch(PUSH_CLS) as push_cls, patch(MONOTONIC, side_effect=lambda: now[0]):
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
        assert coordinator.last_update_success is True
        assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL

        # A poll within the hour must not mint a certificate again.
        now[0] += 3599
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
        assert push_cls.call_count == 1

        # After the hour, the next poll tries once more.
        now[0] += 2
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
        assert push_cls.call_count == 2
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "MQTT push failed to start" in r.message
    ]
    assert len(warnings) == 1


async def test_ha_primary_mqtt_disconnect_keeps_entities_available(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    push_link(coordinator, True)
    push_link(coordinator, False)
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


async def test_phone_app_entry_with_stored_toggle_is_plain_phone_app(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_PHONE_APP, push=True)
    coordinator.schedule_push_sync()
    assert coordinator.push_supervisor.sync_task is None
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock()
        await coordinator.async_sync_push()
    push_cls.assert_called_once()
    assert coordinator.update_interval is None
    assert coordinator.view_context.receives_push


# -- feature flag (kill switch) ----------------------------------------------------------------


def test_feature_is_available_by_default() -> None:
    """Epic #312 is done (#317): the option is offered and a stored True starts push."""
    assert const.PRIMARY_PUSH_AVAILABLE is True


async def test_the_kill_switch_hides_the_option_and_ignores_a_stored_true(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(const, "PRIMARY_PUSH_AVAILABLE", False)
    entry = SimpleNamespace(entry_id="e")
    fake = SimpleNamespace(
        hass=SimpleNamespace(data={DOMAIN: {"e": SimpleNamespace(sn8=ATW_SN8)}}),
        config_entry=entry,
    )
    assert ILetComfortOptionsFlow._offers_primary_push(fake) is False  # type: ignore[arg-type]

    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    assert not coordinator.view_context.receives_push
    assert not coordinator.entity_capabilities.push_operation.exists
    with patch(PUSH_CLS) as push_cls:
        await coordinator.async_sync_push()
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
    push_cls.assert_not_called()


# -- unload ----------------------------------------------------------------------


async def test_unload_during_in_flight_start_leaves_no_client(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True, sn8=None)
    started = asyncio.Event()
    never = asyncio.Event()

    async def slow_start() -> None:
        started.set()
        await never.wait()

    with patch(PUSH_CLS) as push_cls:
        client = push_cls.return_value
        client.async_start = AsyncMock(side_effect=slow_start)
        client.async_stop = AsyncMock()
        coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
        coordinator.schedule_push_sync()
        await started.wait()
        task = coordinator.push_supervisor.sync_task

        await coordinator.async_stop_push()

    assert task is not None and task.done()
    client.async_stop.assert_awaited_once()
    assert not coordinator.push_supervisor.running


async def test_poll_after_unload_does_not_start_push(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    await coordinator.async_stop_push()
    with patch(PUSH_CLS) as push_cls:
        coordinator.schedule_push_sync()
        await coordinator.async_sync_push()
        await coordinator.push_supervisor.async_start()
        await hass.async_block_till_done()
    push_cls.assert_not_called()
    assert coordinator.push_supervisor.sync_task is None


async def test_unload_entry_stops_ha_primary_push(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=True)
    hass.data.setdefault(DOMAIN, {})[coordinator.entry.entry_id] = coordinator
    with patch(PUSH_CLS) as push_cls:
        client = push_cls.return_value
        client.async_start = AsyncMock()
        client.async_stop = AsyncMock()
        await coordinator.async_sync_push()
        with patch.object(
            hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)
        ):
            assert await async_unload_entry(hass, coordinator.entry)
    client.async_stop.assert_awaited_once()


# -- refresh-driven start ----------------------------------------------------------


async def test_refresh_that_settles_sn8_starts_push(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id="user@example.com:APPL1:refresh",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: True},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coordinator = ILetComfortCoordinator(hass, entry)
    client = cls.return_value
    client.async_list_appliances = AsyncMock(
        return_value=[{"applianceCode": "APPL1", "sn8": ATW_SN8}]
    )
    client.async_query_status = AsyncMock(return_value=ITSStatus(mode=1))
    client.async_query_sensors = AsyncMock(return_value=ITSSensors())

    with (
        patch(PUSH_CLS) as push_cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
    ):
        push_cls.return_value.async_start = AsyncMock()
        assert coordinator.sn8 is None
        await coordinator._async_update_data()
        await hass.async_block_till_done()
    assert coordinator.sn8 == ATW_SN8
    push_cls.assert_called_once()
    assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL


# -- options flow and reload -------------------------------------------------------


def _loaded(hass: HomeAssistant, sn8: str | None, options: dict | None = None):
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, sn8=sn8)
    if options is not None:
        hass.config_entries.async_update_entry(coordinator.entry, options=options)
        coordinator.options_snapshot = dict(options)
    hass.data.setdefault(DOMAIN, {})[coordinator.entry.entry_id] = coordinator
    return coordinator


async def test_options_flow_shows_toggle_for_atw(hass: HomeAssistant) -> None:
    entry = _loaded(hass, ATW_SN8).entry
    result = await hass.config_entries.options.async_init(entry.entry_id)
    keys = {str(k.schema): k for k in result["data_schema"].schema}
    assert keys[CONF_HA_PRIMARY_PUSH].default() is False
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock()):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: True},
        )
    assert entry.options[CONF_HA_PRIMARY_PUSH] is True


async def test_options_flow_hides_toggle_for_other_dialects(hass: HomeAssistant) -> None:
    entry = _loaded(hass, "171000AU").entry
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_HA_PRIMARY_PUSH not in {str(k.schema) for k in result["data_schema"].schema}


async def test_options_flow_keeps_hidden_stored_toggle(hass: HomeAssistant) -> None:
    entry = _loaded(
        hass, None, {CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: True}
    ).entry
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_HA_PRIMARY_PUSH not in {str(k.schema) for k in result["data_schema"].schema}
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock()):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY}
        )
    assert entry.options[CONF_HA_PRIMARY_PUSH] is True


async def test_toggle_change_reloads_but_missing_equals_false(hass: HomeAssistant) -> None:
    coordinator = _loaded(hass, ATW_SN8, {CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY})
    entry = coordinator.entry
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload:
        hass.config_entries.async_update_entry(
            entry,
            options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: False},
        )
        await _async_update_listener(hass, entry)
        reload.assert_not_called()

        hass.config_entries.async_update_entry(
            entry,
            options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: True},
        )
        await _async_update_listener(hass, entry)
        reload.assert_called()
