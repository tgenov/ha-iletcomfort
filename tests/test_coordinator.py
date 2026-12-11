"""Tests for the iLetComfort DataUpdateCoordinator wiring."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import (
    ApiError,
    AuthError,
    ITSSensors,
    ITSStatus,
)
from custom_components.iletcomfort.commands import (
    SetDhwTargetCommand,
    SetTargetTemperatureCommand,
    SetZonePowerCommand,
    SetZoneRunModeCommand,
)
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_REGION,
    DOMAIN,
    REGION_EU,
    REGION_US,
)
from custom_components.iletcomfort.coordinator import (
    OFFLINE_REPAIR_ID,
    OFFLINE_REPAIR_THRESHOLD,
    SUSTAINED_FAILURE_THRESHOLD,
    ILetComfortCoordinator,
)
from custom_components.iletcomfort.protocols import get_adapter
from custom_components.iletcomfort.protocols.kjrh120l import (
    decode_kjrh120l_status as _decode_kjrh120l_status,
)
from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A as _KJRH120L_SNAPSHOT_A
from tests.push_helpers import push_link, push_status, start_push_callbacks
from tests.snapshot_helpers import make_state


def _entry(region: str | None) -> MockConfigEntry:
    data = {
        CONF_EMAIL: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_APPLIANCE_CODE: "APPL1",
    }
    if region is not None:
        data[CONF_REGION] = region
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com:APPL1",
        data=data,
        version=2,
    )


async def test_coordinator_us_region_routes_to_us_dollin(hass: HomeAssistant):
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        ILetComfortCoordinator(hass, entry)

    mock_cls.assert_called_once()
    assert mock_cls.call_args.kwargs["api_base"] == "https://us.dollin.net"


async def test_coordinator_eu_region_routes_to_eu_dollin(hass: HomeAssistant):
    entry = _entry(REGION_EU)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        ILetComfortCoordinator(hass, entry)

    assert mock_cls.call_args.kwargs["api_base"] == "https://eu.dollin.net"


async def test_coordinator_defaults_to_us_when_region_missing(
    hass: HomeAssistant,
):
    """Legacy v1 entries with no CONF_REGION should still resolve to US."""
    entry = _entry(region=None)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        ILetComfortCoordinator(hass, entry)

    assert mock_cls.call_args.kwargs["api_base"] == "https://us.dollin.net"


async def test_token_file_is_scoped_per_entry(hass: HomeAssistant):
    """The token file path must include the entry_id so multi-entry doesn't collide."""
    entry_a = _entry(REGION_US)
    entry_b = _entry(REGION_US)
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)

    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True):
        coord_a = ILetComfortCoordinator(hass, entry_a)
        coord_b = ILetComfortCoordinator(hass, entry_b)

    # Different entries → different token files (entry_id is in the name).
    assert coord_a._token_file != coord_b._token_file
    assert entry_a.entry_id in str(coord_a._token_file)
    assert entry_b.entry_id in str(coord_b._token_file)
    assert coord_a._token_file.name.startswith("iletcomfort_token_")


async def test_poll_falls_back_to_cache_on_truncated_frame(hass: HomeAssistant):
    """A truncated-frame ApiError must keep cached data, not blank the entities.

    Issue #5: the device intermittently returns empty frames; the coordinator
    should preserve the last good ITSStatus/ITSSensors rather than overwriting
    them with all-defaults.
    """
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    cached_status = ITSStatus(mode=1)
    cached_sensors = ITSSensors()
    coord.data = make_state(cached_status, cached_sensors, sn8=coord.sn8)

    client.async_query_status.side_effect = ApiError("truncated frame")
    client.async_query_sensors.side_effect = ApiError("truncated frame")

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        result = await coord._poll()

    assert result.status is cached_status
    assert result.sensors is cached_sensors


async def test_single_transient_failure_logs_debug_not_warning(
    hass: HomeAssistant, caplog
):
    """A one-off cloud/DNS blip (fail then success) must stay at DEBUG.

    Issue #44: on a flaky vendor cloud an isolated 502/RemoteDisconnected/DNS
    failure is expected and harmless (the poll falls back to cache and recovers
    next time), so it must not surface a WARNING.
    """
    import logging

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    coord.data = make_state(ITSStatus(mode=1), ITSSensors(), sn8=coord.sn8)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        # One failing poll ...
        client.async_query_status.side_effect = ApiError("502 Bad Gateway")
        client.async_query_sensors.side_effect = ApiError("502 Bad Gateway")
        with caplog.at_level(logging.DEBUG):
            await coord._poll()

        # ... immediately followed by a healthy one.
        client.async_query_status.side_effect = None
        client.async_query_status.return_value = ITSStatus(mode=1)
        client.async_query_sensors.side_effect = None
        client.async_query_sensors.return_value = ITSSensors()
        await coord._poll()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert not warnings
    debug_fallbacks = [
        r
        for r in caplog.records
        if r.levelno == logging.DEBUG and "using cache" in r.getMessage()
    ]
    assert len(debug_fallbacks) == 2  # status + sensors, both at DEBUG


async def test_intermittent_failures_never_warn(hass: HomeAssistant, caplog):
    """fail → success → fail → success must never escalate to WARNING.

    Issue #44: the old "warn on entry to degraded, reset on success" logic
    re-warned on every fresh failure, so an intermittent flaky cloud produced
    hundreds of WARNINGs. Because success resets the streak, no query ever
    reaches the sustained threshold here.
    """
    import logging

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    coord.data = make_state(ITSStatus(mode=1), ITSSensors(), sn8=coord.sn8)
    good_status = ITSStatus(mode=1)
    good_sensors = ITSSensors()

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        with caplog.at_level(logging.WARNING):
            for _ in range(6):
                # Fail this poll.
                client.async_query_status.side_effect = ApiError("code=1214, msg=System error")
                client.async_query_sensors.side_effect = ApiError("RemoteDisconnected")
                await coord._poll()
                # Recover next poll.
                client.async_query_status.side_effect = None
                client.async_query_status.return_value = good_status
                client.async_query_sensors.side_effect = None
                client.async_query_sensors.return_value = good_sensors
                await coord._poll()

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_sustained_failures_warn_once_at_threshold_then_debug(
    hass: HomeAssistant, caplog
):
    """SUSTAINED_FAILURE_THRESHOLD consecutive failures warn exactly once.

    Issue #44: DEBUG for every poll below the threshold, a single WARNING at
    the threshold poll, then DEBUG again for the ongoing sustained failure so
    a genuinely stuck state is flagged once without flooding the log.
    """
    import logging

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    coord.data = make_state(ITSStatus(mode=1), ITSSensors(), sn8=coord.sn8)
    client.async_query_status.side_effect = ApiError("502 Bad Gateway")
    client.async_query_sensors.side_effect = ApiError("502 Bad Gateway")

    total_polls = SUSTAINED_FAILURE_THRESHOLD + 2
    warning_polls: list[int] = []

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        with caplog.at_level(logging.DEBUG):
            for poll in range(1, total_polls + 1):
                caplog.clear()
                await coord._poll()
                if [r for r in caplog.records if r.levelno == logging.WARNING]:
                    warning_polls.append(poll)

    # Exactly one poll warned, and it was the threshold poll — one WARNING per
    # query (status + sensors) on that poll only.
    assert warning_polls == [SUSTAINED_FAILURE_THRESHOLD]


async def test_recovery_after_sustained_logs_info_once(hass: HomeAssistant, caplog):
    """Recovering out of the sustained-WARNING state logs a single INFO."""
    import logging

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    coord.data = make_state(ITSStatus(mode=1), ITSSensors(), sn8=coord.sn8)
    client.async_query_status.side_effect = ApiError("502 Bad Gateway")
    client.async_query_sensors.side_effect = ApiError("502 Bad Gateway")

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        for _ in range(SUSTAINED_FAILURE_THRESHOLD):
            await coord._poll()

        client.async_query_status.side_effect = None
        client.async_query_status.return_value = ITSStatus(mode=1)
        client.async_query_sensors.side_effect = None
        client.async_query_sensors.return_value = ITSSensors()
        with caplog.at_level(logging.INFO):
            await coord._poll()

    recovered = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO and "recovered" in r.getMessage()
    ]
    assert len(recovered) == 2  # one each for status + sensors


async def test_first_refresh_populates_appliance_meta_by_code(hass: HomeAssistant):
    """async_first_refresh_with_login caches the appliance whose code matches.

    Diagnostic-only metadata (issue #22): given a mocked list_appliances the
    coordinator stores the dict whose ``applianceCode`` equals appliance_code.
    """
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    client.load_token.return_value = True  # skip login path
    matching = {
        "applianceCode": "APPL1",
        "applianceType": "0xC3",
        "modelNumber": "0",
        "sn8": "171H120F",
        "owner": "someone@example.com",
        "sn": "SECRETSN",
        "name": "Living Room",
        "online": "1",
    }
    other = {"applianceCode": "OTHER", "applianceType": "0x00"}
    client.list_appliances.return_value = [other, matching]

    with patch.object(
        ILetComfortCoordinator, "async_config_entry_first_refresh", new=AsyncMock()
    ):
        await coord.async_first_refresh_with_login()

    assert coord.appliance_meta == matching


async def test_ensure_appliance_meta_failure_leaves_none_and_does_not_block(
    hass: HomeAssistant,
):
    """A list_appliances error must not blank metadata-collection nor block refresh."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    client.load_token.return_value = True  # skip login path
    client.list_appliances.side_effect = ApiError("boom")

    first_refresh = AsyncMock()
    with patch.object(
        ILetComfortCoordinator,
        "async_config_entry_first_refresh",
        new=first_refresh,
    ):
        await coord.async_first_refresh_with_login()

    assert coord.appliance_meta is None
    first_refresh.assert_awaited_once()


async def test_sn8_property_reads_appliance_meta(hass: HomeAssistant):
    """The coordinator exposes the appliance sn8 used to select a decode profile."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True):
        coord = ILetComfortCoordinator(hass, entry)

    assert coord.sn8 is None  # no metadata yet
    coord.appliance_meta = {"sn8": "171H120F"}
    assert coord.sn8 == "171H120F"
    coord.appliance_meta = {"sn8": ""}
    assert coord.sn8 is None


async def test_poll_passes_sn8_and_applies_atw_overrides(hass: HomeAssistant):
    """An ATW (sn8 171H120F) poll passes sn8 to query_status and routes the
    DHW tank temp into th_temp (the "DHW Tank Temperature" sensor) while leaving
    twin_temp (Water Inlet) honest."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    coord.appliance_meta = {"sn8": "171H120F"}
    client = mock_cls.return_value
    # The client already applies the ATW status profile, so its query_status
    # returns box_bottom_temp=46 with twin_temp still 0 from the sensors decode.
    atw_status = ITSStatus(box_bottom_temp=46.0, set_temperature=50, t5s_def=21.0)
    client.async_query_status.return_value = atw_status
    client.async_query_sensors.return_value = ITSSensors(twin_temp=0.0)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        result = await coord._poll()

    # The coordinator resolves the ATW adapter and passes its read plans.
    assert client.async_query_status.call_args.args[0] == "APPL1"
    assert client.async_query_status.call_args.args[1].description == "c3_status_0x01"
    assert client.async_query_sensors.call_args.args[0] == "APPL1"
    assert client.async_query_sensors.call_args.args[1].description == "c3_sensors_0x02"
    # th_temp (DHW Tank Temperature sensor) now reflects the tank reading.
    assert result.sensors.th_temp == 46.0
    # Water Inlet (twin_temp) stays honest — never the tank value.
    assert result.sensors.twin_temp != 46.0


async def test_poll_standard_leaves_sensors_untouched(hass: HomeAssistant):
    """With no sn8 the poll resolves STANDARD and never rewrites the sensors."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    client = mock_cls.return_value
    client.async_query_status.return_value = ITSStatus(box_bottom_temp=99.0, mode=1)
    sensors = ITSSensors(twin_temp=12.0)
    client.async_query_sensors.return_value = sensors

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        result = await coord._poll()

    assert client.async_query_status.call_args.args[0] == "APPL1"
    assert client.async_query_status.call_args.args[1].description == "c3_status_0x01"
    assert client.async_query_sensors.call_args.args[0] == "APPL1"
    assert client.async_query_sensors.call_args.args[1].description == "c3_sensors_0x02"
    assert result.sensors is sensors  # STANDARD is a no-op (object identity)
    assert result.sensors.twin_temp == 12.0  # unchanged by STANDARD


async def test_async_send_command_plans_in_the_sn8_dialect(hass: HomeAssistant):
    """The write path selects the dialect from the appliance sn8, so a KJRH-120L
    gets its short command and not the legacy C3 frame (#113)."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)

    coord.appliance_meta = {"sn8": "17100003"}
    client = mock_cls.return_value
    coord.async_request_refresh = AsyncMock()

    await coord.async_send_command(SetDhwTargetCommand(60))

    warm = get_adapter("17100003").plan_status_read().commands[0]
    assert client.async_send_hex_command.call_args_list == [
        call("APPL1", warm),  # warm-up status read for a static plan (#306)
        call("APPL1", "0007013cff"),
    ]
    coord.async_request_refresh.assert_awaited_once()


async def test_phone_app_mode_rejects_account_control(hass: HomeAssistant):
    """Read-only coexistence mode never steals the phone session for a write."""
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as cls:
        coordinator = ILetComfortCoordinator(hass, entry)

    with pytest.raises(HomeAssistantError, match="HA primary"):
        await coordinator.async_send_command(SetTargetTemperatureCommand(42))

    cls.return_value.async_send_hex_command.assert_not_called()


def _degraded_coordinator(hass: HomeAssistant) -> tuple[ILetComfortCoordinator, MagicMock]:
    """Build a coordinator wired so both queries fall back to cache."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)
    client = mock_cls.return_value
    coord.data = make_state(ITSStatus(mode=1), ITSSensors(), sn8=coord.sn8)
    return coord, client


def _issue_id(coord: ILetComfortCoordinator) -> str:
    return OFFLINE_REPAIR_ID.format(entry_id=coord.entry.entry_id)


async def test_offline_repair_card_created_after_threshold(hass: HomeAssistant):
    """After OFFLINE_REPAIR_THRESHOLD consecutive both-degraded polls, a Repair appears."""
    coord, client = _degraded_coordinator(hass)
    client.async_query_status.side_effect = ApiError("truncated frame")
    client.async_query_sensors.side_effect = ApiError("truncated frame")

    registry = ir.async_get(hass)
    issue_id = _issue_id(coord)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        for _ in range(OFFLINE_REPAIR_THRESHOLD - 1):
            await coord._poll()
            assert registry.async_get_issue(DOMAIN, issue_id) is None

        await coord._poll()
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.translation_key == "device_offline"


async def test_offline_repair_card_masks_appliance_code_placeholder(
    hass: HomeAssistant,
):
    """The offline Repair card must show a suffix-masked appliance_code, not the
    full device-unique id (it surfaces in shareable screenshots/diagnostics)."""
    coord, client = _degraded_coordinator(hass)
    coord.appliance_code = "153931629126443"
    client.async_query_status.side_effect = ApiError("truncated frame")
    client.async_query_sensors.side_effect = ApiError("truncated frame")

    registry = ir.async_get(hass)
    issue_id = _issue_id(coord)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        for _ in range(OFFLINE_REPAIR_THRESHOLD):
            await coord._poll()

    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"appliance_code": "15393…"}


async def test_offline_repair_card_not_created_when_only_one_query_fails(
    hass: HomeAssistant,
):
    """Sensors-only failure (or status-only) must not surface the offline Repair."""
    coord, client = _degraded_coordinator(hass)
    client.async_query_status.return_value = ITSStatus(mode=1)
    client.async_query_sensors.side_effect = ApiError("truncated frame")

    registry = ir.async_get(hass)
    issue_id = _issue_id(coord)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        for _ in range(OFFLINE_REPAIR_THRESHOLD + 2):
            await coord._poll()

    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_offline_repair_card_cleared_on_recovery(hass: HomeAssistant):
    """A single healthy poll clears the Repair card."""
    coord, client = _degraded_coordinator(hass)
    client.async_query_status.side_effect = ApiError("truncated frame")
    client.async_query_sensors.side_effect = ApiError("truncated frame")

    registry = ir.async_get(hass)
    issue_id = _issue_id(coord)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        for _ in range(OFFLINE_REPAIR_THRESHOLD):
            await coord._poll()
        assert registry.async_get_issue(DOMAIN, issue_id) is not None

        client.async_query_status.side_effect = None
        client.async_query_status.return_value = ITSStatus(mode=1)
        client.async_query_sensors.side_effect = None
        client.async_query_sensors.return_value = ITSSensors()
        await coord._poll()

    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_offline_repair_card_reraised_after_recovery_then_redegradation(
    hass: HomeAssistant,
):
    """After clear → degraded again, the Repair card must reappear on threshold."""
    coord, client = _degraded_coordinator(hass)
    client.async_query_status.side_effect = ApiError("truncated frame")
    client.async_query_sensors.side_effect = ApiError("truncated frame")

    registry = ir.async_get(hass)
    issue_id = _issue_id(coord)

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        for _ in range(OFFLINE_REPAIR_THRESHOLD):
            await coord._poll()
        assert registry.async_get_issue(DOMAIN, issue_id) is not None

        # Recover.
        client.async_query_status.side_effect = None
        client.async_query_status.return_value = ITSStatus(mode=1)
        client.async_query_sensors.side_effect = None
        client.async_query_sensors.return_value = ITSSensors()
        await coord._poll()
        assert registry.async_get_issue(DOMAIN, issue_id) is None

        # Degrade again.
        client.async_query_status.side_effect = ApiError("truncated frame")
        client.async_query_sensors.side_effect = ApiError("truncated frame")
        for _ in range(OFFLINE_REPAIR_THRESHOLD):
            await coord._poll()

    assert registry.async_get_issue(DOMAIN, issue_id) is not None


async def test_poll_recovers_missing_model_metadata(hass: HomeAssistant):
    """A failed startup lookup must not pin subsequent polls to STANDARD."""
    entry = _entry(REGION_EU)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as cls:
        coord = ILetComfortCoordinator(hass, entry)
    client = cls.return_value
    matching = {"applianceCode": "APPL1", "sn8": "171H120F"}
    client.list_appliances.side_effect = [ApiError("temporary failure"), [matching]]
    await coord._ensure_appliance_meta()
    assert coord.appliance_meta is None
    client.async_query_status.return_value = ITSStatus()
    client.async_query_sensors.return_value = ITSSensors()
    with patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()):
        await coord._poll()
        await coord._poll()
    assert coord.appliance_meta == matching
    assert coord.sn8 == "171H120F"
    assert client.async_query_status.call_args.args[0] == "APPL1"
    assert client.async_query_status.call_args.args[1].description == "c3_status_0x01"
    assert client.list_appliances.call_count == 2


async def test_metadata_never_uses_a_different_appliance(hass: HomeAssistant):
    entry = _entry(REGION_EU)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as cls:
        coord = ILetComfortCoordinator(hass, entry)
    cls.return_value.list_appliances.return_value = [
        {"applianceCode": "OTHER", "sn8": "17100003"}
    ]
    await coord._ensure_appliance_meta()
    assert coord.appliance_meta is None


async def test_model_discovery_drops_incompatible_cache(hass: HomeAssistant):
    """A failed first ATW poll must not serve old STANDARD values."""
    import pytest
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = _entry(REGION_EU)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as cls:
        coord = ILetComfortCoordinator(hass, entry)
    client = cls.return_value
    coord.data = make_state(ITSStatus(mode=19), ITSSensors(), sn8=coord.sn8)
    coord._last_on_state = (1, 30)
    client.list_appliances.return_value = [{"applianceCode": "APPL1", "sn8": "171H120F"}]
    client.async_query_status.side_effect = ApiError("offline")
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert coord.data is None
    assert coord._last_on_state is None


async def test_metadata_retries_a_record_without_model_code(hass: HomeAssistant):
    entry = _entry(REGION_EU)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as cls:
        coord = ILetComfortCoordinator(hass, entry)
    client = cls.return_value
    client.list_appliances.side_effect = [
        [{"applianceCode": "APPL1"}],
        [{"applianceCode": "APPL1", "sn8": "171H120F"}],
    ]
    await coord._ensure_appliance_meta()
    assert coord.sn8 is None
    await coord._ensure_appliance_meta()
    assert coord.sn8 == "171H120F"


# --- MQTT push wiring (issue #55) -------------------------------------------

def _entry_push(enabled: bool) -> MockConfigEntry:
    from custom_components.iletcomfort.const import CONF_ENABLE_MQTT_PUSH
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com:APPL1",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_ENABLE_MQTT_PUSH: enabled},
        version=2,
    )


def _entry_operation_mode(mode: str) -> MockConfigEntry:
    from custom_components.iletcomfort.const import CONF_OPERATION_MODE

    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com:APPL1",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: mode},
        version=2,
    )


async def test_push_disabled_by_default_no_client_no_interval_change(hass: HomeAssistant):
    """Flag off: no push client, poll interval unchanged — zero regression."""
    from custom_components.iletcomfort.const import DEFAULT_SCAN_INTERVAL

    entry = _entry(REGION_US)  # no options at all
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    with patch(
        "custom_components.iletcomfort.push_supervisor.ILetComfortPushClient"
    ) as push_cls:
        await coordinator.push_supervisor.async_start()

    push_cls.assert_not_called()
    assert coordinator.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL


async def test_phone_app_mode_starts_push_client(hass: HomeAssistant):
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    with patch(
        "custom_components.iletcomfort.push_supervisor.ILetComfortPushClient"
    ) as push_cls:
        instance = push_cls.return_value
        instance.async_start = AsyncMock()
        await coordinator.push_supervisor.async_start()

    push_cls.assert_called_once()
    instance.async_start.assert_awaited_once()
    assert push_cls.call_args.kwargs["appliance_code"] == "APPL1"
    assert push_cls.call_args.kwargs["region"] == REGION_US


async def test_phone_app_mode_push_start_failure_does_not_fall_back_to_polling(
    hass: HomeAssistant,
):
    """A broker/certificate failure cannot restart the account login war."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    with patch(
        "custom_components.iletcomfort.push_supervisor.ILetComfortPushClient"
    ) as push_cls:
        push_cls.return_value.async_start = AsyncMock(
            side_effect=RuntimeError("broker unavailable")
        )
        await coordinator.push_supervisor.async_start()

    assert coordinator.update_interval is None
    assert coordinator.last_update_success is False


async def test_push_status_updates_data_keeping_sensors(hass: HomeAssistant):
    entry = _entry_push(True)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    prior_sensors = ITSSensors()
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=0), prior_sensors, sn8=coordinator.sn8)
    )

    callbacks = await start_push_callbacks(coordinator)
    pushed = ITSStatus(mode=1, set_temperature=42)
    await callbacks.status(pushed)

    assert coordinator.data.status.mode == 1
    assert coordinator.data.status.set_temperature == 42
    # sensors come from the poll, not the push — keep the last good ones
    assert coordinator.data.sensors is prior_sensors


async def test_push_status_ignored_before_first_poll(hass: HomeAssistant):
    """A push arriving before any poll data must not crash."""
    entry = _entry_push(True)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    callbacks = await start_push_callbacks(coordinator)
    await callbacks.status(ITSStatus(mode=1))  # data is None
    # a push before the first poll is ignored, not published with no sensors
    assert coordinator.data is None


async def test_legacy_push_option_migrates_to_phone_app_polling_behavior(
    hass: HomeAssistant,
):
    """Entries created by v0.9-v0.11 keep push without account polling."""
    entry = _entry_push(True)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    push_link(coordinator, True)

    assert coordinator.update_interval is None


async def test_phone_app_mode_connected_disables_account_polling(
    hass: HomeAssistant,
):
    """Coexistence mode must not periodically steal the phone's account session."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    push_link(coordinator, True)

    assert coordinator.update_interval is None


async def test_phone_app_mode_status_watchdog_marks_silent_device_unavailable(
    hass: HomeAssistant,
):
    """An open MQTT socket is insufficient when device status goes silent."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    callbacks = await start_push_callbacks(coordinator)
    await callbacks.link(True)
    coordinator.push_supervisor.check_status_freshness()

    assert coordinator.last_update_success is False


async def test_phone_app_mode_atw_connected_push_never_expires_on_silence(
    hass: HomeAssistant,
):
    """ATW units publish no periodic status; a live MQTT link means fresh (#129).

    The Hyundai HPSI-Split (171H120F) sent no 0x01 status pushes and only
    sporadic 0x04 change notifications, so the 45-minute status heartbeat
    marked a healthy connection unavailable in every test. ATW availability
    therefore follows MQTT transport liveness alone.
    """
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = {"sn8": "171H120F"}
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    callbacks = await start_push_callbacks(coordinator)
    with patch(
        "custom_components.iletcomfort.push_supervisor.async_call_later"
    ) as call_later:
        await callbacks.link(True)
        await callbacks.status(ITSStatus(mode=1))

    call_later.assert_not_called()
    assert not coordinator.push_supervisor.watchdog_pending

    coordinator.push_supervisor.check_status_freshness()
    assert coordinator.last_update_success is True

    await callbacks.link(False)
    assert coordinator.last_update_success is False


async def test_phone_app_mode_watchdog_armed_before_sn8_skips_once_atw_resolves(
    hass: HomeAssistant,
):
    """A heartbeat armed while sn8 was unknown must not expire an ATW unit (#129)."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    with patch(
        "custom_components.iletcomfort.push_supervisor.async_call_later",
        return_value=lambda: None,
    ) as call_later:
        push_link(coordinator, True)
        assert call_later.call_count == 1
        assert coordinator.push_supervisor.watchdog_pending

        coordinator.appliance_meta = {"sn8": "171H120F"}
        coordinator.push_supervisor.check_status_freshness()

        assert call_later.call_count == 1

    assert coordinator.last_update_success is True
    assert not coordinator.push_supervisor.watchdog_pending


async def test_phone_app_mode_status_watchdog_schedules_callback_job(
    hass: HomeAssistant,
):
    """Watchdog timer must run on the event loop, never in an executor (#129)."""
    from homeassistant.core import HassJobType, is_callback

    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    scheduled_jobs: list = []
    with patch(
        "custom_components.iletcomfort.push_supervisor.async_call_later",
        side_effect=lambda _hass, _delay, action: (
            scheduled_jobs.append(action) or (lambda: None)
        ),
    ):
        push_link(coordinator, True)

    assert len(scheduled_jobs) == 1
    job = scheduled_jobs[0]
    assert job.job_type is HassJobType.Callback
    assert is_callback(job.target)

    job.target(None)
    assert coordinator.last_update_success is False


async def test_phone_app_mode_status_push_recovers_from_status_watchdog(
    hass: HomeAssistant,
):
    """A fresh device snapshot restores availability after status goes stale."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    push_link(coordinator, True)
    coordinator.push_supervisor.check_status_freshness()
    push_status(coordinator, ITSStatus(mode=4))

    assert coordinator.last_update_success is True
    assert coordinator.data.status.mode == 4
    await coordinator.async_shutdown()


async def test_push_supervisor_stop_cancels_status_watchdog(
    hass: HomeAssistant,
):
    """Unloading / stopping push cancels the phone-app freshness watchdog timer."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    push_link(coordinator, True)
    assert coordinator.push_supervisor.watchdog_pending

    await coordinator.async_stop_push()
    assert not coordinator.push_supervisor.watchdog_pending

    # Once stopped, a late schedule directive must not re-arm the watchdog.
    coordinator.push_supervisor.apply_watchdog_action("schedule")
    assert not coordinator.push_supervisor.watchdog_pending


async def test_push_supervisor_on_poll_finished_syncs_and_tracks_link(
    hass: HomeAssistant,
):
    """End-of-poll hook reconciles both HA-primary push sync and outage grace."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True):
        coord = ILetComfortCoordinator(hass, entry)

    with (
        patch.object(coord.push_supervisor, "schedule_sync") as mock_sync,
        patch.object(coord.push_supervisor, "track_link") as mock_track,
    ):
        coord.push_supervisor.on_poll_finished()

    mock_sync.assert_called_once_with()
    mock_track.assert_called_once_with()


async def test_phone_app_mode_disconnect_is_unavailable_without_polling(
    hass: HomeAssistant,
):
    """A push outage is visible and never starts an account-session fallback."""
    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP

    entry = _entry_operation_mode(OPERATION_MODE_PHONE_APP)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )

    with patch.object(
        coordinator, "async_request_refresh", new=AsyncMock()
    ) as refresh:
        push_link(coordinator, True)
        push_link(coordinator, False)
        await hass.async_block_till_done()

    assert coordinator.update_interval is None
    assert coordinator.last_update_success is False
    refresh.assert_not_awaited()


async def test_async_stop_push_stops_client(hass: HomeAssistant):
    entry = _entry_push(True)
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)

    with patch(
        "custom_components.iletcomfort.push_supervisor.ILetComfortPushClient"
    ) as push_cls:
        instance = push_cls.return_value
        instance.async_start = AsyncMock()
        instance.async_stop = AsyncMock()
        await coordinator.push_supervisor.async_start()
        await coordinator.async_stop_push()

    instance.async_stop.assert_awaited_once()


# --- KJRH-120L Zone 1 capability latch --------------------------------------


def _kjrh_poll_coordinator(
    hass: HomeAssistant, sn8: str | None, body: bytes
) -> ILetComfortCoordinator:
    from custom_components.iletcomfort.api import decode_its_status
    from custom_components.iletcomfort.protocols import get_adapter

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"applianceCode": "APPL1", "sn8": sn8}
    client = mock_cls.return_value
    client.async_query_status.return_value = get_adapter(sn8).decode_status(
        decode_its_status(bytearray(body)),
    )
    client.async_query_sensors.return_value = ITSSensors()
    return coord


async def _poll_once(coord: ILetComfortCoordinator) -> None:
    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        await coord._poll()


async def test_kjrh120l_dual_frame_latches_zone1_capability(hass: HomeAssistant):
    from custom_components.iletcomfort.const import CONF_KJRH120L_ZONE1_CAPABLE
    from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A

    coord = _kjrh_poll_coordinator(hass, "17100003", KJRH120L_SNAPSHOT_A)
    assert coord.kjrh120l_zone1_capable is False

    await _poll_once(coord)

    assert coord.entry.data[CONF_KJRH120L_ZONE1_CAPABLE] is True
    assert coord.kjrh120l_zone1_capable is True


async def test_kjrh120l_latch_survives_zone_switched_off(hass: HomeAssistant):
    from custom_components.iletcomfort.const import CONF_KJRH120L_ZONE1_CAPABLE
    from custom_components.iletcomfort.protocols.kjrh120l import decode_kjrh120l_status
    from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A, KJRH120L_SNAPSHOT_B

    coord = _kjrh_poll_coordinator(hass, "17100003", KJRH120L_SNAPSHOT_A)
    await _poll_once(coord)
    coord.client.async_query_status.return_value = decode_kjrh120l_status(
        KJRH120L_SNAPSHOT_B
    )
    await _poll_once(coord)

    assert coord.entry.data[CONF_KJRH120L_ZONE1_CAPABLE] is True
    assert coord.kjrh120l_zone1_capable is True


async def test_kjrh120l_never_dual_unit_does_not_latch(hass: HomeAssistant):
    from custom_components.iletcomfort.const import CONF_KJRH120L_ZONE1_CAPABLE
    from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_B

    coord = _kjrh_poll_coordinator(hass, "17100003", KJRH120L_SNAPSHOT_B)
    await _poll_once(coord)

    assert CONF_KJRH120L_ZONE1_CAPABLE not in coord.entry.data
    assert coord.kjrh120l_zone1_capable is False


@pytest.mark.parametrize("sn8", [None, "171H120F", "171000AU", "17100007"])
async def test_non_kjrh_unit_never_latches_zone1_capability(
    hass: HomeAssistant, sn8
):
    """A non-KJRH frame whose body[8:10] happens to read 01 01 is not a Zone 1 unit."""
    from custom_components.iletcomfort.const import CONF_KJRH120L_ZONE1_CAPABLE
    from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A

    coord = _kjrh_poll_coordinator(hass, sn8, KJRH120L_SNAPSHOT_A)
    await _poll_once(coord)

    assert CONF_KJRH120L_ZONE1_CAPABLE not in coord.entry.data
    assert coord.kjrh120l_zone1_capable is False


async def test_capability_flag_alone_does_not_make_non_kjrh_capable(
    hass: HomeAssistant,
):
    from custom_components.iletcomfort.const import CONF_KJRH120L_ZONE1_CAPABLE

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_KJRH120L_ZONE1_CAPABLE: True}
    )
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True):
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": "171H120F"}

    assert coord.kjrh120l_zone1_capable is False


async def test_kjrh120l_push_status_latches_zone1_capability(hass: HomeAssistant):
    from custom_components.iletcomfort.api import decode_its_status
    from custom_components.iletcomfort.const import CONF_KJRH120L_ZONE1_CAPABLE
    from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A, KJRH120L_SNAPSHOT_B

    coord = _kjrh_poll_coordinator(hass, "17100003", KJRH120L_SNAPSHOT_B)
    await _poll_once(coord)
    coord.data = make_state(ITSStatus(), ITSSensors(), sn8=coord.sn8)
    assert CONF_KJRH120L_ZONE1_CAPABLE not in coord.entry.data

    seen_capable_in_listener: list[bool] = []
    unsub = coord.async_add_listener(
        lambda: seen_capable_in_listener.append(coord.kjrh120l_zone1_capable)
    )
    try:
        push_status(coord, decode_its_status(bytearray(KJRH120L_SNAPSHOT_A)))
    finally:
        unsub()
    coord.push_supervisor.cancel_status_watchdog()

    assert seen_capable_in_listener == [True]
    assert coord.entry.data[CONF_KJRH120L_ZONE1_CAPABLE] is True


async def test_async_send_command_sends_kjrh120l_run_mode_with_clamped_setpoint(
    hass: HomeAssistant,
):
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": "17100003"}
    coord.data = make_state(
        _decode_kjrh120l_status(_KJRH120L_SNAPSHOT_A), sn8=coord.sn8
    )
    coord.async_request_refresh = AsyncMock()

    await coord.async_send_command(SetZoneRunModeCommand(zone=1, mode="cool"))

    # Snapshot A's 50 C heating target is clamped into the 5-25 C Cool range.
    warm = get_adapter("17100003").plan_status_read().commands[0]
    assert mock_cls.return_value.async_send_hex_command.call_args_list == [
        call("APPL1", warm),
        call("APPL1", "00030102ff00040119ff"),
    ]
    coord.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("error", [ApiError("code=1214"), ValueError("bad byte")])
async def test_async_send_command_wraps_write_errors(hass: HomeAssistant, error):
    from homeassistant.exceptions import HomeAssistantError

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": "17100003"}
    coord.async_request_refresh = AsyncMock()
    mock_cls.return_value.async_send_hex_command.side_effect = error

    with pytest.raises(HomeAssistantError, match="Heat pump command failed") as exc_info:
        await coord.async_send_command(SetZonePowerCommand(zone=1, on=True))

    assert exc_info.value.__cause__ is error
    coord.async_request_refresh.assert_not_awaited()


async def test_async_send_command_reauths_then_retries_zone1_write(hass: HomeAssistant):
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True) as mock_cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": "17100003"}
    coord.async_request_refresh = AsyncMock()
    coord._async_login = AsyncMock()
    client = mock_cls.return_value
    # The SET is rejected with an auth error, so the transaction (warm-up read
    # and SET) runs again after one re-auth.
    client.async_send_hex_command.side_effect = ["status", AuthError("expired"), "status", "ok"]

    await coord.async_send_command(SetZonePowerCommand(zone=1, on=True))

    coord._async_login.assert_awaited_once()
    warm = get_adapter("17100003").plan_status_read().commands[0]
    assert client.async_send_hex_command.call_args_list == [
        call("APPL1", warm),
        call("APPL1", "00000101ff"),
        call("APPL1", warm),
        call("APPL1", "00000101ff"),
    ]


@pytest.mark.parametrize("failing_method", ["async_query_status", "async_query_sensors"])
async def test_poll_does_not_swallow_programming_errors_as_cache_fallback(
    hass: HomeAssistant,
    failing_method: str,
) -> None:
    """TypeError in status/sensors decoding propagates instead of masking as cache fallback (#425)."""
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True):
        coord = ILetComfortCoordinator(hass, entry)
    coord.data = make_state(ITSStatus(mode=1), ITSSensors())
    coord.appliance_meta = {"applianceCode": "APPL1", "sn8": "00000000"}
    coord.client.async_query_status = AsyncMock(return_value=ITSStatus(mode=1))
    coord.client.async_query_sensors = AsyncMock(return_value=ITSSensors())
    setattr(coord.client, failing_method, AsyncMock(side_effect=TypeError("decoder bug")))

    with (
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        pytest.raises(TypeError, match="decoder bug"),
    ):
        await coord._poll()


async def test_operation_mode_setter_keeps_phone_app_flags_in_sync(
    hass: HomeAssistant,
) -> None:
    """Flipping ``_operation_mode`` keeps coordinator and push supervisor aligned (#433)."""
    from custom_components.iletcomfort.const import (
        OPERATION_MODE_HA_PRIMARY,
        OPERATION_MODE_PHONE_APP,
    )

    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient", autospec=True):
        coord = ILetComfortCoordinator(hass, entry)

    assert coord._phone_app is False
    assert coord.push_supervisor._phone_app is False

    coord._operation_mode = OPERATION_MODE_PHONE_APP
    assert coord._phone_app is True
    assert coord.push_supervisor._phone_app is True
    assert coord.session.policy.operation_mode == OPERATION_MODE_PHONE_APP
    assert coord.health_machine.policy.operation_mode == OPERATION_MODE_PHONE_APP

    coord._operation_mode = OPERATION_MODE_HA_PRIMARY
    assert coord._phone_app is False
    assert coord.push_supervisor._phone_app is False
    assert coord.session.policy.operation_mode == OPERATION_MODE_HA_PRIMARY
    assert coord.health_machine.policy.operation_mode == OPERATION_MODE_HA_PRIMARY
