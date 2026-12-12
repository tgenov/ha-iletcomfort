"""Energy-history wiring: options flow, service, diagnostics and setup (#278)."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from custom_components.iletcomfort import coordinator as coordinator_mod
from custom_components.iletcomfort import energy_sync
from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    CONF_ENERGY_HISTORY,
    CONF_OPERATION_MODE,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.diagnostics import async_get_config_entry_diagnostics
from custom_components.iletcomfort.energy_cloud import EnergySignatureError
from custom_components.iletcomfort.energy_history import Category, Metric
from custom_components.iletcomfort.energy_statistics import statistic_id
from custom_components.iletcomfort.energy_sync import EnergyHistorySync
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
from tests.snapshot_helpers import make_state

SID_ALL = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.ALL)


@pytest.fixture
def rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", RULE)


# --- options flow -------------------------------------------------------------------


async def _options_form(hass: HomeAssistant, entry: Any) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    return {str(k.schema): k for k in result["data_schema"].schema} | {"__flow_id": result["flow_id"]}


async def test_options_offer_the_import_when_the_time_rule_is_set(hass: HomeAssistant, rule: None) -> None:
    entry = make_entry(enabled=False)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY})

    keys = await _options_form(hass, entry)

    assert CONF_ENERGY_HISTORY in keys
    assert keys[CONF_ENERGY_HISTORY].default() is False
    result = await hass.config_entries.options.async_configure(
        keys["__flow_id"],
        user_input={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_ENERGY_HISTORY: True},
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_ENERGY_HISTORY] is True


async def test_options_hide_the_import_without_a_time_rule_and_keep_the_value(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", None)
    entry = make_entry(enabled=True)
    entry.add_to_hass(hass)

    keys = await _options_form(hass, entry)

    assert CONF_ENERGY_HISTORY not in keys
    await hass.config_entries.options.async_configure(
        keys["__flow_id"], user_input={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY}
    )
    assert entry.options[CONF_ENERGY_HISTORY] is True


async def test_options_hide_the_import_for_a_region_without_energy_hosts(hass: HomeAssistant, rule: None) -> None:
    entry = make_entry(enabled=False, region="cn")
    entry.add_to_hass(hass)

    keys = await _options_form(hass, entry)

    assert CONF_ENERGY_HISTORY not in keys


# --- service --------------------------------------------------------------------------


class _ServiceHarness:
    def __init__(
        self,
        hass: HomeAssistant,
        *,
        mode: str = OPERATION_MODE_HA_PRIMARY,
        enabled: bool = True,
        started: bool = True,
    ) -> None:
        self.entry = make_entry(mode=mode, enabled=enabled)
        self.entry.add_to_hass(hass)
        self.host = make_host(hass, self.entry)
        self.client = FakeEnergyClient(lambda: self.host.client.access_token)
        self.store = MemoryStore()
        self.sleep = RecordingSleep()
        self.sync = EnergyHistorySync(
            hass, self.entry, self.host,  # type: ignore[arg-type]
            client=self.client,  # type: ignore[arg-type]
            store=self.store, sleep=self.sleep, now=lambda: NOW,
        )
        # As after async_start, without its background run.
        self.sync._started = started
        self.host.energy_sync = self.sync
        hass.data.setdefault(DOMAIN, {})[self.entry.entry_id] = self.host
        energy_sync.async_setup_services(hass)

    async def call(self, hass: HomeAssistant, start: str, end: str, entry_id: str | None = None) -> None:
        await hass.services.async_call(
            DOMAIN,
            energy_sync.SERVICE_IMPORT_ENERGY_HISTORY,
            {"config_entry_id": entry_id or self.entry.entry_id, "start": start, "end": end},
            blocking=True,
        )
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_service_re_imports_the_range_day_by_day(hass: HomeAssistant, rule: None) -> None:
    h = _ServiceHarness(hass)

    await h.call(hass, "2026-06-11", "2026-06-13")

    assert h.client.hour_days == [date(2026, 6, 11), date(2026, 6, 12), date(2026, 6, 13)]
    assert len(h.sleep.delays) == len(h.client.calls) - 1
    assert all(1.5 < d <= energy_sync.REQUEST_DELAY_SECONDS for d in h.sleep.delays)
    assert len(h.store.series(SID_ALL)) == 72


async def test_service_re_import_ahead_of_stored_rows_shifts_the_later_sums(hass: HomeAssistant, rule: None) -> None:
    h = _ServiceHarness(hass)
    await h.call(hass, "2026-06-11", "2026-06-13")
    before = {s: total for s, _, total in h.store.series(SID_ALL)}

    h.client.days[date(2026, 6, 11)] = hourly_data(date(2026, 6, 11), value=lambda d, hr: "0.5")
    await h.call(hass, "2026-06-11", "2026-06-11")

    after = h.store.series(SID_ALL)
    assert [a[2] for a in after] == sorted(a[2] for a in after)
    assert h.store.adjusts  # later rows moved with async_adjust_statistics, not rewritten
    later = [s for s, _, _ in after if s.date() >= date(2026, 6, 12)]
    delta = after[-1][2] - before[max(before)]
    assert all({s: t for s, _, t in after}[s] == before[s] + delta for s in later)


@pytest.mark.parametrize(
    ("start", "end", "key"),
    [
        ("2026-06-13", "2026-06-12", "invalid_range"),
        ("2026-06-12", "2026-06-20", "end_not_before_today"),
        ("2026-06-01", "2026-06-12", "before_start_date"),
        ("2024-01-01", "2026-06-19", "range_too_long"),
    ],
)
async def test_service_validates_the_dates(hass: HomeAssistant, rule: None, start: str, end: str, key: str) -> None:
    h = _ServiceHarness(hass)
    h.client.start_date = "2020-01-01" if key == "range_too_long" else "2026-06-10"

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, start, end)

    assert err.value.translation_key == key
    assert h.client.hour_days == []


async def test_service_refuses_without_a_time_rule(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", None)
    h = _ServiceHarness(hass)

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12")

    assert err.value.translation_key == "time_rule_unknown"
    assert h.client.calls == []


async def test_service_refuses_in_phone_app_mode(hass: HomeAssistant, rule: None) -> None:
    h = _ServiceHarness(hass, mode=OPERATION_MODE_PHONE_APP)

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12")

    assert err.value.translation_key == "phone_app_mode"
    assert h.client.calls == []
    assert h.host.client.logins == 0


async def test_service_refuses_when_the_option_is_off(hass: HomeAssistant, rule: None) -> None:
    h = _ServiceHarness(hass, enabled=False)

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12")

    assert err.value.translation_key == "energy_history_disabled"


async def test_service_refuses_an_unknown_entry(hass: HomeAssistant, rule: None) -> None:
    h = _ServiceHarness(hass)

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12", entry_id="not-an-entry")

    assert err.value.translation_key == "entry_not_loaded"


# --- diagnostics ------------------------------------------------------------------------


async def test_diagnostics_show_the_sync_state_without_secrets(hass: HomeAssistant, rule: None) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        cls.return_value.access_token = "SECRET-TOKEN-123"
        coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = {"sn": SERIAL, "sn8": "171H120F", "applianceCode": APPLIANCE_CODE}
    coordinator.data = make_state(ITSStatus(), ITSSensors(), sn8="171H120F")
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    secret_value = "8.76"
    client = FakeEnergyClient(lambda: coordinator.client.access_token)
    client.days[TODAY] = hourly_data(TODAY, value=lambda d, hr: secret_value)
    sync = EnergyHistorySync(
        hass, entry, coordinator, client=client,  # type: ignore[arg-type]
        store=MemoryStore(), sleep=RecordingSleep(), now=lambda: NOW,
    )
    coordinator.energy_sync = sync
    await sync.async_run(initial=True)

    result = await async_get_config_entry_diagnostics(hass, entry)

    block = result["energy_history"]
    assert block["enabled"] is True
    assert block["time_rule"] == "LOCAL_START"
    assert block["host"] == "https://eu.ibuildinghvac.com"
    assert block["last_backfill_day"] == "2026-06-17"
    assert block["last_error"] is None
    assert block["last_sync"] is not None
    assert block["counts"]["requests"] == len(client.calls)
    assert block["counts"]["statistics"] == 11
    assert block["counts"]["rows_written"] > 0
    text = json.dumps(result, default=str)
    for secret in (SERIAL, "SECRET-TOKEN-123", secret_value):
        assert secret not in text


async def test_diagnostics_show_the_last_error_code(hass: HomeAssistant, rule: None) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    client = FakeEnergyClient(lambda: host.client.access_token, start_date=EnergySignatureError("x (code=3014)", code=3014))
    sync = EnergyHistorySync(hass, entry, host, client=client, store=MemoryStore(), now=lambda: NOW)  # type: ignore[arg-type]
    await sync.async_run(initial=True)

    block = energy_sync.diagnostics_block(sync, entry)

    assert block["last_error"] == {"kind": "signature", "code": 3014}
    assert block["stopped"] is True


def test_diagnostics_block_without_a_sync(hass: HomeAssistant) -> None:
    entry = make_entry(enabled=False)
    block = energy_sync.diagnostics_block(None, entry)
    assert block["enabled"] is False
    assert block["state"] == "not_running"


# --- setup and unload -----------------------------------------------------------------------


@pytest.fixture
def mock_dollin_client() -> Any:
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


async def test_setup_starts_the_sync_and_unload_stops_it(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    built: list[FakeEnergyClient] = []

    def factory(
        region: str, token_provider: Any, **_kwargs: Any
    ) -> FakeEnergyClient:
        assert token_provider() == "token-1"  # the coordinator's token (note 1)
        built.append(FakeEnergyClient(token_provider, start_date="2026-06-19"))
        return built[0]

    with (
        patch.object(coordinator_mod, "EnergyCloudClient", side_effect=factory),
        patch.object(energy_sync, "RecorderStatisticsStore", side_effect=lambda hass: MemoryStore()),
        patch.object(energy_sync, "_recorder_loaded", return_value=True),
        patch.object(energy_sync, "_default_sleep", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert hass.services.has_service(DOMAIN, energy_sync.SERVICE_IMPORT_ENERGY_HISTORY)
        assert built and built[0].calls
        coordinator = hass.data[DOMAIN][entry.entry_id]
        sync = coordinator.energy_sync
        assert sync is not None

        ir.async_create_issue(
            hass, DOMAIN, f"{energy_sync.REPAIR_REGION}_{entry.entry_id}",
            is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key=energy_sync.REPAIR_REGION,
        )
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert sync._stopping
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{energy_sync.REPAIR_REGION}_{entry.entry_id}") is None


async def test_setup_without_the_option_builds_no_energy_client(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock
) -> None:
    entry = make_entry(enabled=False)
    entry.add_to_hass(hass)

    with patch.object(energy_sync, "EnergyCloudClient") as cls:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    cls.assert_not_called()
    assert hass.data[DOMAIN][entry.entry_id].energy_sync is None


async def test_service_with_a_permanent_error_stops_the_sync_and_creates_a_repair(
    hass: HomeAssistant, rule: None
) -> None:
    h = _ServiceHarness(hass)
    h.client.start_date = EnergySignatureError("x (code=3014)", code=3014)

    with pytest.raises(HomeAssistantError):
        await h.call(hass, "2026-06-11", "2026-06-12")

    assert h.sync.status.stopped
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"{energy_sync.REPAIR_SIGNATURE}_{h.entry.entry_id}"
    ) is not None
    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12")
    assert err.value.translation_key == "energy_history_stopped"


async def test_service_refuses_a_second_entry_of_the_same_appliance(hass: HomeAssistant, rule: None) -> None:
    make_entry(unique_id="a@example.com:x").add_to_hass(hass)
    h = _ServiceHarness(hass)

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12")

    assert err.value.translation_key == "duplicate_appliance"
    assert h.client.calls == []


async def test_update_listener_does_not_reload_an_entry_without_a_coordinator(hass: HomeAssistant) -> None:
    """During unload the coordinator is gone; a late data update must not reload."""
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.iletcomfort import _async_update_listener

    entry = make_entry()
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload:
        await _async_update_listener(hass, entry)
    reload.assert_not_called()


async def test_a_failed_platform_unload_keeps_the_sync_running(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    built: list[FakeEnergyClient] = []

    def factory(
        region: str, token_provider: Any, **_kwargs: Any
    ) -> FakeEnergyClient:
        built.append(FakeEnergyClient(token_provider, start_date="2026-06-19"))
        return built[0]

    with (
        patch.object(coordinator_mod, "EnergyCloudClient", side_effect=factory),
        patch.object(energy_sync, "RecorderStatisticsStore", side_effect=lambda hass: MemoryStore()),
        patch.object(energy_sync, "_recorder_loaded", return_value=True),
        patch.object(energy_sync, "_default_sleep", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        with patch.object(hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=False)):
            assert not await hass.config_entries.async_unload(entry.entry_id)

        sync = hass.data[DOMAIN][entry.entry_id].energy_sync
        assert not sync._stopping
        built[0].calls.clear()
        await sync.async_run()
        assert built[0].calls  # the sync still runs
        # HA keeps the entry in FAILED_UNLOAD and refuses a second unload.
        await sync.async_stop()
    assert sync._stopping


async def test_unload_during_a_running_backfill(
    hass: HomeAssistant, rule: None, mock_dollin_client: MagicMock
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    built: list[FakeEnergyClient] = []
    started = asyncio.Event()
    never = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        started.set()
        await never.wait()

    def factory(
        region: str, token_provider: Any, **_kwargs: Any
    ) -> FakeEnergyClient:
        built.append(FakeEnergyClient(token_provider, start_date="2026-01-01"))
        return built[0]

    with (
        patch.object(coordinator_mod, "EnergyCloudClient", side_effect=factory),
        patch.object(energy_sync, "RecorderStatisticsStore", side_effect=lambda hass: MemoryStore()),
        patch.object(energy_sync, "_recorder_loaded", return_value=True),
        patch.object(energy_sync, "_default_sleep", new=blocking_sleep),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await started.wait()
        sync = hass.data[DOMAIN][entry.entry_id].energy_sync
        progress = entry.data.get("energy_backfill_day")

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    reload.assert_not_called()
    assert sync._stopping
    assert entry.data.get("energy_backfill_day") == progress
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_service_refuses_before_the_sync_started(hass: HomeAssistant, rule: None) -> None:
    """The sync exists before the platforms; the service waits for async_start (#275 review)."""
    h = _ServiceHarness(hass, started=False)

    with pytest.raises(ServiceValidationError) as err:
        await h.call(hass, "2026-06-11", "2026-06-12")

    assert err.value.translation_key == "energy_history_not_started"
    assert h.client.calls == []
