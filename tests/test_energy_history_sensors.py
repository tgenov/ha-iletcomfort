"""Energy-history diagnostic sensors (#275, #279).

Two diagnostic sensors show the state of the energy-history import without a
diagnostics download. They exist only when the entry has an
``EnergyHistorySync`` (the vendor label rule is set, the option is on and the
region has energy hosts). While ``LABEL_TIME_RULE`` is None, no new entity is
created for anyone.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.iletcomfort import energy_sync
from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_BACKFILL_SKIPPED,
    DOMAIN,
    OPERATION_MODE_PHONE_APP,
)
from custom_components.iletcomfort.energy_cloud import (
    EnergyApiError,
    EnergySignatureError,
)
from custom_components.iletcomfort.energy_sync import (
    SYNC_STATES,
    EnergyHistorySync,
    SyncStatus,
    sync_state,
)
from custom_components.iletcomfort.sensor import (
    ILetComfortEnergyHistoryLastSuccessSensor,
    ILetComfortEnergyHistoryStatusSensor,
)
from tests.energy_sync_helpers import (
    APPLIANCE_CODE,
    NOW,
    RULE,
    SERIAL,
    TODAY,
    FakeEnergyClient,
    MemoryStore,
    RecordingSleep,
    hourly_data,
    make_entry,
    make_host,
)

STATUS_UID = f"{APPLIANCE_CODE}_energy_history_status"
SUCCESS_UID = f"{APPLIANCE_CODE}_energy_history_last_success"
TRANSLATIONS = (
    Path(__file__).resolve().parents[1] / "custom_components" / "iletcomfort" / "translations" / "en.json"
)


@pytest.fixture
def rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", RULE)


@pytest.fixture
def mock_dollin_client() -> Iterator[MagicMock]:
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
    ):
        client = cls.return_value
        client.access_token = "token-1"
        client.async_login = AsyncMock(return_value={"accessToken": "token-1"})
        client.async_query_sensors = AsyncMock(return_value=ITSSensors())
        client.async_query_status = AsyncMock(return_value=ITSStatus())
        client.async_list_appliances = AsyncMock(
            return_value=[{"applianceCode": APPLIANCE_CODE, "sn": SERIAL, "sn8": "UNKNOWN8"}]
        )
        yield client


class _Built:
    """The energy clients and syncs that a full setup built."""

    def __init__(self) -> None:
        self.clients: list[FakeEnergyClient] = []
        self.syncs: list[EnergyHistorySync] = []
        self.start_date: Any = None  # None: no backfill, only the lookback


@pytest.fixture
def energy_patches() -> Iterator[_Built]:
    """Build each sync with a scripted client, a memory store and a fixed clock."""
    built = _Built()
    real_sync = EnergyHistorySync

    def build(hass: HomeAssistant, entry: Any, host: Any) -> EnergyHistorySync:
        client = FakeEnergyClient(lambda: host.client.access_token, start_date=built.start_date)
        sync = real_sync(
            hass, entry, host,
            client=client,  # type: ignore[arg-type]
            store=MemoryStore(), sleep=RecordingSleep(), now=lambda: NOW,
        )
        built.clients.append(client)
        built.syncs.append(sync)
        return sync

    with ExitStack() as stack:
        stack.enter_context(patch.object(energy_sync, "EnergyHistorySync", side_effect=build))
        stack.enter_context(patch.object(energy_sync, "_recorder_loaded", return_value=True))
        yield built


def _energy_entities(hass: HomeAssistant) -> list[er.RegistryEntry]:
    return [
        e for e in er.async_get(hass).entities.values()
        if e.platform == DOMAIN and "energy_history" in e.unique_id
    ]


def _entity_id(hass: HomeAssistant, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return entity_id


# --- creation -----------------------------------------------------------------------


async def test_no_entity_without_the_time_rule(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mock_dollin_client: MagicMock
) -> None:
    """When LABEL_TIME_RULE is None: no new entity, also with the option on."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", None)
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.data[DOMAIN][entry.entry_id].energy_sync is None
    assert _energy_entities(hass) == []
    assert hass.states.async_entity_ids("sensor")  # the other sensors are there


async def test_no_entity_when_the_option_is_off(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock
) -> None:
    entry = make_entry(enabled=False)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _energy_entities(hass) == []


async def test_both_entities_exist_with_the_rule_and_the_option(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    registry = er.async_get(hass)
    entities = {e.unique_id: e for e in _energy_entities(hass)}
    assert set(entities) == {STATUS_UID, SUCCESS_UID}
    for reg in entities.values():
        assert reg.entity_category is EntityCategory.DIAGNOSTIC
        assert reg.config_entry_id == entry.entry_id
        assert reg.device_id is not None
    sensor_device = registry.async_get(_entity_id(hass, "1990123456789_water_inlet"))
    assert sensor_device is not None
    assert entities[STATUS_UID].device_id == sensor_device.device_id

    status = hass.states.get(_entity_id(hass, STATUS_UID))
    assert status is not None
    assert status.attributes["device_class"] == SensorDeviceClass.ENUM
    assert status.attributes["options"] == list(SYNC_STATES)
    assert status.attributes["friendly_name"] == "Heat pump Energy history status"
    assert status.state == "idle"

    success = hass.states.get(_entity_id(hass, SUCCESS_UID))
    assert success is not None
    assert success.attributes["device_class"] == SensorDeviceClass.TIMESTAMP
    assert success.attributes["friendly_name"] == "Heat pump Energy history last success"
    assert dt_util.parse_datetime(success.state) == NOW


async def test_updates_reach_the_entity_without_polling(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    """The sync pushes its state: running (or backfilling), then idle."""
    energy_patches.start_date = "2026-06-14"
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)
    seen: list[str] = []

    @callback
    def _record(event: Event[Any]) -> None:
        new = event.data["new_state"]
        if new is not None:
            seen.append(new.state)

    # The entities exist before the sync starts, so every transition is seen.
    status_id = "sensor.heat_pump_energy_history_status"
    unsub = async_track_state_change_event(hass, [status_id], _record)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    unsub()

    assert _entity_id(hass, STATUS_UID) == status_id
    assert "backfilling" in seen
    assert "running" in seen
    assert seen[-1] == "idle"
    status = hass.states.get(status_id)
    assert status is not None
    assert status.attributes["last_backfill_day"] == "2026-06-17"
    assert status.attributes["host"] == "https://eu.ibuildinghvac.com"
    assert status.attributes["schedule"] == "hourly"
    entity = hass.data["entity_components"]["sensor"].get_entity(status_id)
    assert entity is not None and entity.should_poll is False


async def test_unload_removes_the_listeners_and_reload_adds_them_again(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    first = energy_patches.syncs[0]
    assert first.listener_count == 2

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert first.listener_count == 0
    second = energy_patches.syncs[1]
    assert second.listener_count == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert second.listener_count == 0


async def test_turning_the_option_off_keeps_the_registry_entries(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    """Option-dependent entities are never removed (user customisations stay)."""
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, energy_sync.CONF_ENERGY_HISTORY: False},
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.data[DOMAIN][entry.entry_id].energy_sync is None
    assert {e.unique_id for e in _energy_entities(hass)} == {STATUS_UID, SUCCESS_UID}
    state = hass.states.get(_entity_id(hass, STATUS_UID))
    assert state is not None and state.state == "unavailable"


async def test_a_failed_platform_setup_closes_the_energy_client(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)

    with patch.object(
        hass.config_entries, "async_forward_entry_setups", new=AsyncMock(side_effect=RuntimeError("x")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert energy_patches.syncs[0]._stopping
    assert energy_patches.clients[0].calls == []  # the sync never started


# --- state mapping ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, "not_running"),
        (SyncStatus(), "idle"),
        (SyncStatus(running=True), "running"),
        (SyncStatus(running=True, backfilling=True), "backfilling"),
        (SyncStatus(stopped=True, last_error=("signature", 3014)), "stopped"),
        (SyncStatus(last_error=("api", 1234)), "error"),
        (SyncStatus(reason="duplicate_appliance"), "not_running"),
        (SyncStatus(reason="recorder_not_loaded"), "not_running"),
        (SyncStatus(reason="no_serial"), "not_running"),
        (SyncStatus(reason="no_start_date"), "idle"),
        (SyncStatus(reason="start_date_unparsable"), "idle"),
        (SyncStatus(running=True, last_error=("api", 1)), "running"),
    ],
)
def test_sync_state(status: SyncStatus | None, expected: str) -> None:
    assert sync_state(status) == expected
    assert expected in SYNC_STATES


def test_state_options_have_translations() -> None:
    en = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
    sensors = en["entity"]["sensor"]
    assert set(sensors["energy_history_status"]["state"]) == set(SYNC_STATES)
    assert sensors["energy_history_status"]["name"]
    assert sensors["energy_history_last_success"]["name"]


# --- transitions on the entity ---------------------------------------------------------------


class _EntityHarness:
    """A sync with its two entities, added to hass without a platform."""

    def __init__(self, hass: HomeAssistant, *, mode: str | None = None, **client_kw: Any) -> None:
        self.entry = make_entry(**({"mode": mode} if mode else {}))
        self.entry.add_to_hass(hass)
        self.host = make_host(hass, self.entry)
        self.client = FakeEnergyClient(lambda: self.host.client.access_token, **client_kw)
        self.sync = EnergyHistorySync(
            hass, self.entry, self.host,  # type: ignore[arg-type]
            client=self.client,  # type: ignore[arg-type]
            store=MemoryStore(), sleep=RecordingSleep(), now=lambda: NOW,
        )
        coordinator = MagicMock()
        coordinator.appliance_code = APPLIANCE_CODE
        coordinator.entry = self.entry
        coordinator.data = None
        coordinator.sn8 = None
        self.status = ILetComfortEnergyHistoryStatusSensor(coordinator, self.sync)
        self.success = ILetComfortEnergyHistoryLastSuccessSensor(coordinator, self.sync)
        self.writes = 0

    async def add(self, hass: HomeAssistant) -> None:
        for n, entity in enumerate((self.status, self.success)):
            entity.hass = hass
            entity.entity_id = f"sensor.energy_{n}"

            def _write(self_: Any = entity) -> None:
                self.writes += 1

            entity.async_write_ha_state = _write  # type: ignore[method-assign]
            await entity.async_added_to_hass()


async def test_run_then_idle_sets_last_success(hass: HomeAssistant, rule: None) -> None:
    h = _EntityHarness(hass, start_date="2026-06-14")
    await h.add(hass)
    assert h.success.native_value is None  # never a fake time
    assert h.status.native_value == "idle"

    await h.sync.async_run(initial=True)

    assert h.writes > 0
    assert h.status.native_value == "idle"
    assert h.success.native_value == NOW
    attrs = h.status.extra_state_attributes
    assert attrs["last_error_kind"] is None
    assert attrs["last_error_code"] is None
    assert attrs["last_backfill_day"] == "2026-06-17"


async def test_error_shows_kind_and_code(hass: HomeAssistant, rule: None) -> None:
    h = _EntityHarness(hass, days={TODAY: EnergyApiError("x (code=1234)", code=1234)})
    await h.add(hass)

    await h.sync.async_run(initial=True)

    assert h.status.native_value == "error"
    attrs = h.status.extra_state_attributes
    assert attrs["last_error_kind"] == "api"
    assert attrs["last_error_code"] == 1234
    assert h.success.native_value is None


async def test_signature_error_stops_the_sync(hass: HomeAssistant, rule: None) -> None:
    h = _EntityHarness(hass, start_date=EnergySignatureError("x (code=3014)", code=3014))
    await h.add(hass)

    await h.sync.async_run(initial=True)

    assert h.status.native_value == "stopped"
    attrs = h.status.extra_state_attributes
    assert (attrs["last_error_kind"], attrs["last_error_code"]) == ("signature", 3014)


async def test_duplicate_appliance_shows_not_running_and_the_reason(
    hass: HomeAssistant, rule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "_recorder_loaded", lambda hass: True)
    make_entry(unique_id="a@example.com:x").add_to_hass(hass)  # the import owner
    h = _EntityHarness(hass)
    await h.add(hass)

    await h.sync.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert h.writes > 0  # async_start pushes the reason
    assert h.status.native_value == "not_running"
    assert h.status.extra_state_attributes["reason"] == "duplicate_appliance"
    assert h.client.calls == []
    await h.sync.async_stop()


async def test_recorder_not_loaded_shows_not_running(hass: HomeAssistant, rule: None) -> None:
    h = _EntityHarness(hass)
    await h.add(hass)

    await h.sync.async_start()

    assert h.status.native_value == "not_running"
    assert h.status.extra_state_attributes["reason"] == "recorder_not_loaded"


async def test_phone_app_mode_after_the_setup_run(
    hass: HomeAssistant, rule: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "_recorder_loaded", lambda hass: True)
    h = _EntityHarness(hass, mode=OPERATION_MODE_PHONE_APP, start_date=None)
    await h.add(hass)

    await h.sync.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    calls = len(h.client.calls)
    writes = h.writes

    assert h.status.native_value == "idle"
    assert h.success.native_value == NOW
    assert h.status.extra_state_attributes["schedule"] == "setup_only"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=3))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(h.client.calls) == calls  # no timer in phone app mode
    assert h.writes == writes
    await h.sync.async_stop()


async def test_removed_entity_gets_no_more_updates(hass: HomeAssistant, rule: None) -> None:
    h = _EntityHarness(hass)
    await h.add(hass)
    assert h.sync.listener_count == 2

    for entity in (h.status, h.success):
        entity._call_on_remove_callbacks()

    assert h.sync.listener_count == 0
    before = h.writes
    await h.sync.async_run(initial=True)
    assert h.writes == before


# --- privacy -----------------------------------------------------------------------------------


async def test_attributes_never_contain_values_serial_or_token(hass: HomeAssistant, rule: None) -> None:
    secret_value = "8.76"
    h = _EntityHarness(
        hass,
        start_date="2026-06-14",
        days={TODAY: hourly_data(TODAY, value=lambda d, hr: secret_value)},
    )
    h.host.client.access_token = "SECRET-TOKEN-123"
    hass.config_entries.async_update_entry(
        h.entry,
        data={**h.entry.data, CONF_ENERGY_BACKFILL_SKIPPED: 2, CONF_ENERGY_BACKFILL_DAY: "2026-06-13"},
    )
    await h.add(hass)

    await h.sync.async_run(initial=True)

    attrs = h.status.extra_state_attributes
    assert attrs["skipped_days"] == 2
    text = json.dumps(
        {"status": h.status.native_value, "attrs": attrs, "success": str(h.success.native_value),
         "success_attrs": h.success.extra_state_attributes},
        default=str,
    )
    for secret in (SERIAL, "SECRET-TOKEN-123", secret_value, "token-1"):
        assert secret not in text
    assert set(attrs) == {
        "last_backfill_day", "skipped_days", "last_error_kind", "last_error_code",
        "reason", "host", "schedule",
    }


def test_unique_ids_are_permanent() -> None:
    coordinator = MagicMock()
    coordinator.appliance_code = "APPL123"
    coordinator.data = None
    coordinator.sn8 = None
    sync = MagicMock()
    assert ILetComfortEnergyHistoryStatusSensor(coordinator, sync).unique_id == (
        "APPL123_energy_history_status"
    )
    assert ILetComfortEnergyHistoryLastSuccessSensor(coordinator, sync).unique_id == (
        "APPL123_energy_history_last_success"
    )


# --- review hardening -------------------------------------------------------------------------

_STATUS_ATTRIBUTES = frozenset(
    {"last_backfill_day", "skipped_days", "host", "reason", "schedule", "last_error_kind", "last_error_code"}
)


async def test_status_attributes_are_not_recorded(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    """The backfill saves progress once per day; only the state goes to the history."""
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(_entity_id(hass, STATUS_UID))
    assert state is not None
    assert state.state_info is not None
    unrecorded = state.state_info["unrecorded_attributes"]
    assert _STATUS_ATTRIBUTES <= unrecorded
    assert set(state.attributes) & _STATUS_ATTRIBUTES == _STATUS_ATTRIBUTES


@pytest.mark.parametrize("first_enabled", [True, False])
async def test_only_the_import_owner_gets_the_sensors(
    hass: HomeAssistant,
    rule: None,
    mock_dollin_client: MagicMock,
    energy_patches: _Built,
    caplog: pytest.LogCaptureFixture,
    first_enabled: bool,
) -> None:
    """A duplicate entry must not win the shared unique IDs (entries set up concurrently)."""
    first = make_entry(enabled=first_enabled, unique_id="a@example.com:x")
    second = make_entry(enabled=True)
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    owner = first if first_enabled else second

    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    entities = _energy_entities(hass)
    assert {e.unique_id for e in entities} == {STATUS_UID, SUCCESS_UID}
    assert {e.config_entry_id for e in entities} == {owner.entry_id}
    assert not [
        r for r in caplog.records
        if "energy_history" in r.getMessage() and "unique ID" in r.getMessage()
    ]
    state = hass.states.get(_entity_id(hass, STATUS_UID))
    assert state is not None and state.state == "idle"


async def test_a_cancelled_platform_setup_closes_the_energy_client(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock, energy_patches: _Built,
) -> None:
    from homeassistant.config_entries import ConfigEntryState, current_entry

    from custom_components.iletcomfort import async_setup_entry

    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    token = current_entry.set(entry)  # as during a real entry setup

    with (
        patch.object(
            hass.config_entries, "async_forward_entry_setups",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await async_setup_entry(hass, entry)
    current_entry.reset(token)

    assert energy_patches.syncs[0]._stopping
    assert energy_patches.clients[0].calls == []
    assert not energy_patches.syncs[0].started
    # The failed setup removed its coordinator and stopped push (#315).
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_the_sync_is_started_only_after_async_start(hass: HomeAssistant, rule: None) -> None:
    h = _EntityHarness(hass)
    assert not h.sync.started

    await h.sync.async_start()  # the recorder is not loaded in this test
    assert not h.sync.started
