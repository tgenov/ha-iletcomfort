"""Tests for live electrical and thermal power from cloud getEnergyLatest (#412)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_PHONE_APP,
    REGION_EU,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.energy_cloud import (
    EnergyApiError,
    EnergyAuthError,
    EnergyRegionError,
    EnergySignatureError,
)
from custom_components.iletcomfort.energy_history import (
    LatestEnergyPower,
    parse_energy_latest,
)
from custom_components.iletcomfort.protocols.base import HeatPumpState
from custom_components.iletcomfort.protocols.kjrh120l import decode_kjrh120l_status
from custom_components.iletcomfort.protocols.profile import (
    KJRH120L_SN8,
    ModelProfile,
)
from custom_components.iletcomfort.sensor import SENSOR_DESCRIPTIONS

# Paired non-zero sample verified on EU SOLIUS AEROBOX R290 (17100003, #412).
SOLIUS_412_NONZERO = {
    "electricityDTO": {
        "statisticalTime": "2026-12-04 08:41:54",
        "value": "1.43",
        "unit": "kW",
    },
    "energyDTO": {
        "statisticalTime": "2026-12-04 08:41:54",
        "allEnergyProduce": "6.10",
        "energyProduce": "1.00",
        "energyReProduce": "5.10",
        "unit": "kW",
    },
    "startTime": None,
}

SOLIUS_412_IDLE = {
    "electricityDTO": {
        "statisticalTime": "2026-11-29 22:26:54",
        "value": "0.00",
        "unit": "kW",
    },
    "startTime": None,
}


def test_parse_energy_latest_solius_412_nonzero() -> None:
    reading = parse_energy_latest(SOLIUS_412_NONZERO)
    assert reading == LatestEnergyPower(
        electrical_power_kw=1.43,
        thermal_power_kw=6.10,
    )


def test_parse_energy_latest_idle_zero_is_preserved() -> None:
    reading = parse_energy_latest(SOLIUS_412_IDLE)
    assert reading == LatestEnergyPower(
        electrical_power_kw=0.0,
        thermal_power_kw=None,
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "bad",
        {},
        {"electricityDTO": {"value": "1.43", "unit": "kWh"}},  # wrong unit
        {"electricityDTO": {"value": "1.43"}},  # missing unit
        {"electricityDTO": {"value": "-0.5", "unit": "kW"}},  # negative
        {"electricityDTO": {"value": "655.35", "unit": "kW"}},  # sentinel
        {"electricityDTO": {"value": "150.0", "unit": "kW"}},  # implausible
        {"electricityDTO": {"value": True, "unit": "kW"}},  # bool
        {"energyDTO": {"allEnergyProduce": "", "unit": "kW"}},  # empty
    ],
)
def test_parse_energy_latest_rejects_bad_or_non_kw_data(payload) -> None:
    assert parse_energy_latest(payload) is None


def test_heat_pump_state_device_0x10_takes_precedence_over_cloud_power() -> None:
    device_status = ITSStatus(instant_power_kw=0.78, instant_renew_power_kw=4.26)
    atw_state = HeatPumpState(
        profile=ModelProfile.ATW,
        variant="atw",
        status=device_status,
        raw_frames={0x10: b"\x10" + b"\x00" * 95},
        has_extended_telemetry=True,
        has_energy_frame=True,
        cloud_instant_power_kw=1.43,
        cloud_thermal_power_kw=6.10,
    )
    assert atw_state.instant_power_kw == 0.78
    assert atw_state.instant_renew_power_kw == 4.26
    assert atw_state.instant_thermal_power_kw == 6.10

    kjrh_state = HeatPumpState(
        profile=ModelProfile.KJRH120L,
        variant="kjrh120l_dual",
        status=ITSStatus(),
        cloud_instant_power_kw=1.43,
        cloud_thermal_power_kw=6.10,
    )
    assert kjrh_state.instant_power_kw == 1.43
    assert kjrh_state.instant_thermal_power_kw == 6.10
    assert kjrh_state.instant_renew_power_kw is None

    by_key = {desc.key: desc for desc in SENSOR_DESCRIPTIONS}
    assert by_key["instant_power"].value_fn(kjrh_state) == 1.43
    assert by_key["instant_thermal_power"].value_fn(kjrh_state) == 6.10


def _kjrh_status_body() -> bytes:
    body = bytearray(94)
    body[0] = 0x01
    body[1] = 0xFE
    body[8] = 0x01
    body[9] = 0x01
    body[11] = 0x03
    body[12] = 36
    body[57] = 210
    return bytes(body)


def _make_coordinator(
    hass: HomeAssistant, *, phone_app: bool = False
) -> tuple[ILetComfortCoordinator, MagicMock]:
    data = {
        CONF_EMAIL: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_APPLIANCE_CODE: "APPL1",
        CONF_REGION: REGION_EU,
    }
    options = {CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP} if phone_app else {}
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=options, version=2)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {
        "applianceCode": "APPL1",
        "sn8": KJRH120L_SN8,
        "sn": "0000C317100003TESTSERIAL01",
    }
    client = cls.return_value
    client.access_token = "tok-1"
    client.async_query_status = AsyncMock(
        return_value=decode_kjrh120l_status(_kjrh_status_body())
    )
    client.async_query_sensors = AsyncMock(
        return_value=ITSSensors(raw_body=bytes([0x02, 0xFE] + [0] * 97))
    )
    return coord, client


async def test_coordinator_poll_populates_cloud_live_power_and_closes_client(
    hass: HomeAssistant,
) -> None:
    coord, _client = _make_coordinator(hass)
    energy_client = MagicMock()
    energy_client.async_get_energy_latest = AsyncMock(return_value=SOLIUS_412_NONZERO)

    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ) as energy_cls,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        state = await coord._poll()

    energy_cls.assert_called_once()
    energy_client.async_get_energy_latest.assert_called_once_with("0000C317100003TESTSERIAL01")
    assert state.instant_power_kw == 1.43
    assert state.instant_thermal_power_kw == 6.10

    await coord.async_stop_push()
    assert coord._energy_client is energy_client

    await coord.async_shutdown()
    assert coord._energy_client is None


async def test_coordinator_skips_energy_latest_in_phone_app_mode(
    hass: HomeAssistant,
) -> None:
    coord, _client = _make_coordinator(hass, phone_app=True)
    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient"
        ) as energy_cls,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        state = await coord._poll()

    energy_cls.assert_not_called()
    assert state.instant_power_kw is None
    assert state.instant_thermal_power_kw is None


@pytest.mark.parametrize(
    "side_effect",
    [
        EnergySignatureError("3014", code=3014),
        EnergyRegionError("3114016", code=3114016),
        None,  # data: null on initial poll
    ],
)
async def test_coordinator_disables_energy_latest_for_session_on_permanent_rejection(
    hass: HomeAssistant, side_effect
) -> None:
    coord, _client = _make_coordinator(hass)
    energy_client = MagicMock()
    if isinstance(side_effect, Exception):
        energy_client.async_get_energy_latest = AsyncMock(side_effect=side_effect)
    else:
        energy_client.async_get_energy_latest = AsyncMock(return_value=None)

    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ),
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        first = await coord._poll()
        second = await coord._poll()

    assert energy_client.async_get_energy_latest.call_count == 1
    assert first.instant_power_kw is None
    assert second.instant_power_kw is None


async def test_coordinator_retries_after_transient_error_and_reauths_on_14005(
    hass: HomeAssistant,
) -> None:
    coord, _client = _make_coordinator(hass)
    energy_client = MagicMock()
    energy_client.async_get_energy_latest = AsyncMock(side_effect=[
        SOLIUS_412_NONZERO,
        EnergyApiError("500", code=500),
        EnergyAuthError("14005", code=14005),
        SOLIUS_412_NONZERO,
    ])

    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ),
        patch.object(coord, "_async_login", new=AsyncMock()) as reauth,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        s1 = await coord._poll()
        s2 = await coord._poll()
        s3 = await coord._poll()

    assert s1.instant_power_kw == 1.43
    assert s2.instant_power_kw is None  # transient 500 -> unknown, no login
    assert reauth.await_count == 1  # only the 14005 triggered re-auth
    assert s3.instant_power_kw == 1.43
    assert s3.instant_thermal_power_kw == 6.10


async def test_coordinator_disables_energy_latest_for_unknown_region(
    hass: HomeAssistant,
) -> None:
    """An unsupported region disables getEnergyLatest cleanly without raising ValueError (#425)."""
    coord, _client = _make_coordinator(hass)
    coord._region = "ap"

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
    ):
        state = await coord._poll()

    assert state.instant_power_kw is None
    assert coord._energy_latest.disabled is True
    assert coord._energy_client is None


async def test_coordinator_logs_allowlisted_energy_latest_fields_at_debug(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """DEBUG log includes only allowlisted DTO fields, never serials or extra keys (#129)."""
    coord, _client = _make_coordinator(hass)
    energy_client = MagicMock()
    energy_client.async_get_energy_latest = AsyncMock(return_value={
        "sn": "SECRET-SN-9999",
        "electricityDTO": {
            "value": "0.00",
            "unit": "kW",
            "statisticalTime": "2026-12-07 13:00:00",
            "extra": "SECRET-EXTRA",
        },
        "energyDTO": {
            "allEnergyProduce": "0.00",
            "energyReProduce": None,
            "unit": "kW",
            "statisticalTime": None,
        },
    })

    with (
        caplog.at_level("DEBUG", logger="custom_components.iletcomfort.energy_latest"),
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ),
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        state = await coord._poll()

    assert state.instant_power_kw == 0.0
    assert state.instant_thermal_power_kw == 0.0
    debug_lines = [r.message for r in caplog.records if "Cloud getEnergyLatest:" in r.message]
    assert len(debug_lines) == 1
    assert "value='0.00'" in debug_lines[0]
    assert "allEnergyProduce='0.00'" in debug_lines[0]
    assert "unit='kW'" in debug_lines[0]
    assert "statisticalTime='2026-12-07 13:00:00'" in debug_lines[0]
    assert "statisticalTime=None" in debug_lines[0]
    assert "SECRET-SN-9999" not in debug_lines[0]
    assert "SECRET-EXTRA" not in debug_lines[0]


async def test_coordinator_shares_single_energy_client_across_consumers(
    hass: HomeAssistant,
) -> None:
    """Coordinator exposes one shared EnergyCloudClient for poller, sync, and probes (#516)."""
    from custom_components.iletcomfort.energy_sync import EnergyHistorySync

    coord, _client = _make_coordinator(hass)
    energy_client = MagicMock()
    energy_client.async_get_energy_latest = AsyncMock(return_value=SOLIUS_412_NONZERO)

    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ) as energy_cls,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        await coord._poll()
        sync = EnergyHistorySync(hass, coord.entry, coord)
        via_getter = coord.get_energy_client()

    energy_cls.assert_called_once()
    assert sync._client is energy_client
    assert via_getter is energy_client


def _atw_energy_body(
    *, total_kwh: int, thermal_kwh: int, outdoor_temp: int, flags: int = 0x01
) -> bytes:
    """Build a minimal valid 20-byte ATW 0x04 energy push body."""
    body = bytearray(20)
    body[0] = 0x04
    body[1] = flags
    body[2:6] = total_kwh.to_bytes(4, "big")
    body[6:10] = thermal_kwh.to_bytes(4, "big")
    body[10] = outdoor_temp & 0xFF
    body[11] = 50  # tank_temp
    body[12] = 30  # tw_in
    body[13] = 50  # tw_out
    body[14] = 48  # t1s
    return bytes(body)


def _atw_status_body(*, mode: int = 1, set_temp: int = 50, flags: int = 0x05) -> bytes:
    """Build a minimal valid 25-byte ATW 0x01 status body."""
    body = bytearray(25)
    body[0] = 0x01
    body[1] = flags
    body[2] = 0x75
    body[3] = 0x90
    body[4] = mode
    body[5] = mode
    body[6] = set_temp
    body[7] = 30
    body[8] = 50
    body[9] = 48
    return bytes(body)


def _make_atw_combined_coordinator(
    hass: HomeAssistant,
) -> tuple[ILetComfortCoordinator, MagicMock]:
    """Create an ATW (171H120F) coordinator in HA-primary combined mode (#129)."""
    from custom_components.iletcomfort.const import CONF_HA_PRIMARY_PUSH
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    data = {
        CONF_EMAIL: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_APPLIANCE_CODE: "APPL1",
        CONF_REGION: REGION_EU,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options={CONF_HA_PRIMARY_PUSH: True},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {
        "applianceCode": "APPL1",
        "sn8": "171H120F",
        "sn": "0000C3171H120FTESTSERIAL01",
    }
    status_body = _atw_status_body(mode=1, set_temp=50, flags=0x05)
    client = cls.return_value
    client.access_token = "tok-1"
    client.async_query_status = AsyncMock(
        return_value=decode_atw_status(status_body)
    )
    # Schedule-template 0x02 frame (forces ATW 0x10/0x0A probe path).
    client.async_query_sensors = AsyncMock(
        return_value=ITSSensors(raw_body=bytes([0x02, 0x00] + [0x03, 0x28, 0, 0, 0, 0] * 6))
    )
    # Reject 0x10/0x0A/0x05/0x07 probes so counter_source latches to push.
    from custom_components.iletcomfort.api import ApiError

    client.async_query_optional_probe = AsyncMock(
        side_effect=ApiError("System error", code=1214)
    )
    # Pretend push link is live so handle_energy / handle_status accept frames.
    coord.push_supervisor._client = MagicMock()
    coord.push_supervisor._link_token = None
    return coord, client


async def test_poll_preserves_push_energy_arriving_during_energy_latest(
    hass: HomeAssistant,
) -> None:
    """Live MQTT 0x04 arriving while getEnergyLatest is in flight must not regress (#129)."""
    coord, _client = _make_atw_combined_coordinator(hass)
    energy_client = MagicMock()
    energy_client.async_get_energy_latest = AsyncMock(return_value=SOLIUS_412_IDLE)

    old_0x04 = _atw_energy_body(total_kwh=15958, thermal_kwh=36380, outdoor_temp=7)
    new_0x04 = _atw_energy_body(total_kwh=15959, thermal_kwh=36383, outdoor_temp=6)

    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ),
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
        patch.object(coord.push_supervisor, "on_poll_finished"),
    ):
        # First poll latches counter_source="push" and populates coord.data.
        coord.data = await coord._poll()
        # Deliver the earlier live 0x04 frame (TE=15958, TTE=36380, T4=7 C).
        coord.push_supervisor.handle_energy(old_0x04, retain=False)
        assert coord.data is not None
        assert coord.data.total_energy_kwh == 15958
        assert coord.data.total_thermal_energy_kwh == 36380
        assert coord.data.sensors is not None
        assert coord.data.sensors.t4_temp == 7.0

        # Simulate a live 0x04 arriving mid-poll while getEnergyLatest is awaiting.
        async def _slow_energy_latest(_sn: str) -> dict:
            coord.push_supervisor.handle_energy(new_0x04, retain=False)
            assert coord.data is not None
            assert coord.data.total_energy_kwh == 15959
            return SOLIUS_412_IDLE

        energy_client.async_get_energy_latest = AsyncMock(side_effect=_slow_energy_latest)

        poll_state = await coord._poll()

    assert poll_state.total_energy_kwh == 15959
    assert poll_state.total_thermal_energy_kwh == 36383
    assert poll_state.sensors is not None
    assert poll_state.sensors.t4_temp == 6.0
    assert poll_state.instant_power_kw == 0.0
    assert poll_state.instant_thermal_power_kw is None


async def test_poll_preserves_push_status_arriving_during_energy_latest(
    hass: HomeAssistant,
) -> None:
    """Live MQTT 0x01 arriving while getEnergyLatest is in flight must win over poll (#129)."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    coord, _client = _make_atw_combined_coordinator(hass)
    energy_client = MagicMock()
    energy_client.async_get_energy_latest = AsyncMock(return_value=SOLIUS_412_IDLE)

    pushed_status = decode_atw_status(
        _atw_status_body(mode=1, set_temp=55, flags=0x05)
    )

    with (
        patch(
            "custom_components.iletcomfort.coordinator.EnergyCloudClient",
            return_value=energy_client,
        ),
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
        patch.object(coord.push_supervisor, "on_poll_finished"),
    ):
        coord.data = await coord._poll()

        async def _slow_energy_latest(_sn: str) -> dict:
            coord.push_supervisor.handle_status(pushed_status)
            return SOLIUS_412_IDLE

        energy_client.async_get_energy_latest = AsyncMock(side_effect=_slow_energy_latest)

        poll_state = await coord._poll()

    assert poll_state.status.t5s_def == 55.0
    assert poll_state.status_source == "push"
