"""Tests for remote HA-native diagnostic probes (iletcomfort.capture_probe, #377)."""

from __future__ import annotations

import json
from datetime import UTC, date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.cloud import ApiError
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_PHONE_APP,
    REGION_EU,
)
from custom_components.iletcomfort.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.iletcomfort.probe_capture import (
    PROBE_MODE_ENERGY_TEMP_PROFILE,
    PROBE_MODE_PAGES,
    PROBE_MODE_SNAPSHOT,
    PROBE_MODE_SUBTYPES,
    SERVICE_CAPTURE_PROBE,
    extract_hourly_temperatures,
    redact_probe_body,
    redact_probe_frame,
    summarize_temp_profile,
)
from custom_components.iletcomfort.protocols.codecs import build_c3_frame
from custom_components.iletcomfort.protocols.kjrh120l2 import (
    KJRH120L2_PAGE_CONFIG,
    build_kjrh120l2_page_query,
    decode_kjrh120l2_sensors,
    decode_kjrh120l2_status,
)
from custom_components.iletcomfort.protocols.profile import KJRH120L2_SN8, ModelProfile
from tests.probe_helpers import bind_optional_probes
from tests.test_kjrh120l2 import (
    CONFIG as KJRH120L2_CONFIG,
)
from tests.test_kjrh120l2 import (
    ECHO as KJRH120L2_ECHO,
)
from tests.test_kjrh120l2 import (
    ENERGY as KJRH120L2_ENERGY,
)
from tests.test_kjrh120l2 import (
    PAGE_2010_HEATING,
)
from tests.test_kjrh120l2 import (
    TELEMETRY as KJRH120L2_TELEMETRY,
)

PLANTED_SERIAL = "0000C3111171H120F001234567890001"


# -- pure redaction & temperature extraction -----------------------------------


def test_redact_probe_frame_scrubs_unknown_page_ascii_serial() -> None:
    body = bytes([0x00, 0x2F, 0x17, 0x01, 0x02]) + PLANTED_SERIAL.encode("ascii") + b"\x00\x05"
    frame_hex = build_c3_frame(0x03, body)
    redacted = redact_probe_frame(frame_hex)
    assert PLANTED_SERIAL.encode("ascii").hex() not in redacted.replace(",", "")
    # Prefix and trailing non-serial bytes stay intact.
    assert ",00,2f,17,01,02,00,00,00" in redacted


def test_redact_probe_body_scrubs_ascii_serial() -> None:
    body = b"\x01\x02" + PLANTED_SERIAL.encode("ascii") + b"\x99"
    redacted = redact_probe_body(body)
    assert PLANTED_SERIAL.encode("ascii").hex() not in redacted.replace(",", "")
    assert redacted.startswith("01,02,00,00")
    assert redacted.endswith(",99")


def test_extract_hourly_temperatures_ignores_energy_and_out_of_range() -> None:
    day = date(2026, 7, 15)
    hourly = {
        "electricityInfoDTOS": [
            {
                "type": "all",
                "electricityInfoListDTOS": [
                    {"statisticalTime": f"{day} 04:00:00", "value": "9.9", "unit": "kWh"}
                ],
            }
        ],
        "t4DTOS": [
            {"statisticalTime": f"{day} 04:00:00", "value": "13.2", "unit": "℃"},
            {"statisticalTime": f"{day} 15:00:00", "value": "27.8", "unit": "℃"},
            {"statisticalTime": f"{day} 16:00:00", "value": "999.0", "unit": "℃"},
        ],
    }
    temps = extract_hourly_temperatures(hourly)
    assert temps == {4: 13.2, 15: 27.8}
    profile = summarize_temp_profile([(day, hourly), (date(2026, 7, 16), None)])
    assert profile["days"][0]["min"] == {"temp": 13.2, "hour": "04:00"}
    assert profile["days"][0]["max"] == {"temp": 27.8, "hour": "15:00"}
    assert profile["days"][1]["points"] == 0
    assert profile["mean"]["trough_hour"] == "04:00"
    assert profile["mean"]["peak_hour"] == "15:00"


# -- HA service integration ----------------------------------------------------


async def _setup_entry(hass, *, phone_app: bool = False):
    options = {CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP} if phone_app else {}
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com:APPL1",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_EU,
        },
        options=options,
        version=2,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_capture_probe_snapshot_slots_and_diagnostics(hass) -> None:
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
    ):
        client = cls.return_value
        client.access_token = "tok-secret"
        client.async_login = AsyncMock(return_value={"accessToken": "tok-secret"})
        client.async_list_appliances = AsyncMock(
            return_value=[
                {"applianceCode": "APPL1", "sn8": KJRH120L2_SN8, "sn": PLANTED_SERIAL}
            ]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l2_status(KJRH120L2_CONFIG, KJRH120L2_ENERGY)
        )
        client.async_query_sensors = AsyncMock(
            return_value=decode_kjrh120l2_sensors(KJRH120L2_TELEMETRY)
        )

        entry = await _setup_entry(hass)
        resp_a = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {
                "config_entry_id": entry.entry_id,
                "mode": PROBE_MODE_SNAPSHOT,
                "slot": "a",
                "label": "compressor running",
            },
            blocking=True,
            return_response=True,
        )
        resp_b = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {
                "config_entry_id": entry.entry_id,
                "mode": PROBE_MODE_SNAPSHOT,
                "slot": "b",
                "label": "compressor idle",
            },
            blocking=True,
            return_response=True,
        )
        assert resp_a["slot"] == "a"
        assert resp_a["label"] == "compressor running"
        assert resp_a["summary"]["compressor_frequency"] == 47
        assert resp_b["slot"] == "b"

        diag = await async_get_config_entry_diagnostics(hass, entry)
        text = json.dumps(diag)
        assert PLANTED_SERIAL not in text
        assert "tok-secret" not in text
        assert set(diag["probe_captures"]) == {"snapshot_a", "snapshot_b"}
        assert diag["probe_captures"]["snapshot_a"]["label"] == "compressor running"
        assert diag["probe_captures"]["snapshot_b"]["label"] == "compressor idle"


async def test_capture_probe_pages_and_subtypes(hass) -> None:
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
    ):
        client = cls.return_value
        client.access_token = "tok-secret"
        client.async_login = AsyncMock(return_value={"accessToken": "tok-secret"})
        client.async_list_appliances = AsyncMock(
            return_value=[
                {"applianceCode": "APPL1", "sn8": KJRH120L2_SN8, "sn": PLANTED_SERIAL}
            ]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l2_status(KJRH120L2_CONFIG, KJRH120L2_ENERGY)
        )
        client.async_query_sensors = AsyncMock(
            return_value=decode_kjrh120l2_sensors(KJRH120L2_TELEMETRY)
        )

        q_2010 = build_kjrh120l2_page_query(KJRH120L2_PAGE_CONFIG)
        q_2f10 = build_kjrh120l2_page_query(0x2F10)
        q_2f12 = build_kjrh120l2_page_query(0x2F12)
        q_2f17 = build_kjrh120l2_page_query(0x2F17)

        async def fake_query(_code: str, cmd: str) -> str:
            if cmd == q_2010:
                return PAGE_2010_HEATING
            if cmd == q_2f10:
                return KJRH120L2_ECHO
            if cmd in (q_2f12, q_2f17):
                raise ApiError("Command failed: System error (code=1214)", code=1214)
            # Subtypes: return 0x10 with a planted serial, echo everything else.
            if cmd.endswith("03101d") or "0310" in cmd:
                body = bytearray(110)
                body[0] = 0x10
                body[96 : 96 + 14] = b"0000C3171H120F"
                return build_c3_frame(0x03, bytes(body))
            return KJRH120L2_ECHO

        client.async_query_hex_command = AsyncMock(side_effect=fake_query)
        entry = await _setup_entry(hass)

        pages_resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {"config_entry_id": entry.entry_id, "mode": PROBE_MODE_PAGES},
            blocking=True,
            return_response=True,
        )
        assert pages_resp["pages"]["0x2010"]["outcome"] == "answered"
        assert pages_resp["pages"]["0x2f10"]["outcome"] == "echo"
        assert pages_resp["pages"]["0x2f12"] == {"outcome": "rejected", "error_code": 1214}

        subtypes_resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {"config_entry_id": entry.entry_id, "mode": PROBE_MODE_SUBTYPES},
            blocking=True,
            return_response=True,
        )
        assert subtypes_resp["subtypes"]["0x10"]["outcome"] == "answered"
        assert b"0000C3171H120F".hex() not in subtypes_resp["subtypes"]["0x10"]["frame"].replace(",", "")

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert "pages" in diag["probe_captures"]
        assert "subtypes" in diag["probe_captures"]


async def test_capture_probe_energy_temp_profile(hass) -> None:
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch("custom_components.iletcomfort.coordinator.EnergyCloudClient") as e_cls,
    ):
        client = cls.return_value
        client.access_token = "tok-secret"
        client.async_login = AsyncMock(return_value={"accessToken": "tok-secret"})
        client.async_list_appliances = AsyncMock(
            return_value=[
                {"applianceCode": "APPL1", "sn8": KJRH120L2_SN8, "sn": PLANTED_SERIAL}
            ]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l2_status(KJRH120L2_CONFIG, KJRH120L2_ENERGY)
        )
        client.async_query_sensors = AsyncMock(
            return_value=decode_kjrh120l2_sensors(KJRH120L2_TELEMETRY)
        )

        energy_client = MagicMock()
        energy_client.active_host = "https://eu.ibuildinghvac.com"
        energy_client.async_get_hour_info_list = AsyncMock(
            side_effect=lambda _sn, d: {
                "electricityInfoDTOS": [
                    {
                        "type": "all",
                        "electricityInfoListDTOS": [
                            {"statisticalTime": f"{d} 04:00:00", "value": "99.9", "unit": "kWh"}
                        ],
                    }
                ],
                "t4DTOS": [
                    {"statisticalTime": f"{d} 04:00:00", "value": "14.0", "unit": "℃"},
                    {"statisticalTime": f"{d} 15:00:00", "value": "28.0", "unit": "℃"},
                ],
            }
        )
        e_cls.return_value = energy_client

        entry = await _setup_entry(hass)
        resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {
                "config_entry_id": entry.entry_id,
                "mode": PROBE_MODE_ENERGY_TEMP_PROFILE,
                "day": "2026-07-15",
                "days": 2,
            },
            blocking=True,
            return_response=True,
        )
        assert resp["host"] == "https://eu.ibuildinghvac.com"
        assert resp["profile"]["mean"]["trough_hour"] == "04:00"
        assert resp["profile"]["mean"]["peak_hour"] == "15:00"
        assert "99.9" not in json.dumps(resp)
        assert PLANTED_SERIAL not in json.dumps(resp)


async def test_phone_app_mode_allows_snapshot_but_refuses_cloud_probes(hass) -> None:
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch(
            "custom_components.iletcomfort.coordinator.ILetComfortCoordinator._async_get_push_certificate",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.iletcomfort.push_supervisor.PrimaryPushSupervisor.async_start",
            new=AsyncMock(),
        ),
    ):
        client = cls.return_value
        client.access_token = "tok-secret"
        client.async_login = AsyncMock(return_value={"accessToken": "tok-secret"})
        client.async_list_appliances = AsyncMock(
            return_value=[
                {"applianceCode": "APPL1", "sn8": KJRH120L2_SN8, "sn": PLANTED_SERIAL}
            ]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l2_status(KJRH120L2_CONFIG, KJRH120L2_ENERGY)
        )
        client.async_query_sensors = AsyncMock(
            return_value=decode_kjrh120l2_sensors(KJRH120L2_TELEMETRY)
        )

        entry = await _setup_entry(hass, phone_app=True)
        # Snapshot works using cached state (no extra cloud calls).
        snap = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {"config_entry_id": entry.entry_id, "mode": PROBE_MODE_SNAPSHOT},
            blocking=True,
            return_response=True,
        )
        assert snap["mode"] == PROBE_MODE_SNAPSHOT
        # Cloud probes are refused so phone app session is never disturbed.
        for mode in (PROBE_MODE_PAGES, PROBE_MODE_SUBTYPES, PROBE_MODE_ENERGY_TEMP_PROFILE):
            with pytest.raises(HomeAssistantError, match="phone app"):
                await hass.services.async_call(
                    DOMAIN,
                    SERVICE_CAPTURE_PROBE,
                    {"config_entry_id": entry.entry_id, "mode": mode},
                    blocking=True,
                )
        client.async_query_hex_command.assert_not_called()


async def test_capture_probe_rejects_unloaded_entry(hass) -> None:
    from custom_components.iletcomfort.probe_capture import async_setup_services

    async_setup_services(hass)
    with pytest.raises(HomeAssistantError, match="not loaded"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {"config_entry_id": "nonexistent", "mode": PROBE_MODE_SNAPSHOT},
            blocking=True,
        )


async def test_capture_probe_subtypes_uses_kjrh120l_dialect_query_and_preserves_power(
    hass,
) -> None:
    """KJRH-120L subtypes probe sends ffff<ss><ss><ss>ff and keeps 0x10 bytes < 140 (#413)."""
    from custom_components.iletcomfort.api import ITSSensors
    from custom_components.iletcomfort.protocols.codecs import (
        extract_c3_body,
        parse_hex_response,
    )
    from custom_components.iletcomfort.protocols.kjrh120l import (
        decode_kjrh120l_status,
    )
    from custom_components.iletcomfort.protocols.profile import KJRH120L_SN8

    kjrh_status_body = bytearray(94)
    kjrh_status_body[0] = 0x01
    kjrh_status_body[1] = 0xFE
    kjrh_status_body[8] = 0x01
    kjrh_status_body[9] = 0x01
    kjrh_status_body[11] = 0x03
    kjrh_status_body[12] = 36
    kjrh_status_body[57] = 210  # 14 °C

    kjrh_0x10 = bytearray(247)
    kjrh_0x10[0] = 0x10
    kjrh_0x10[1] = 0xFE
    kjrh_0x10[17] = 233  # tempTwout = 37 °C ((233 + 60) & 0xFF = 37)
    kjrh_0x10[130:132] = bytes([0x00, 0xA9])  # instantPower0 = 1.69 kW
    kjrh_0x10[132:134] = bytes([0x04, 0x0A])  # instantRenewPower0 = 10.34 kW
    kjrh_0x10[140 : 140 + len(PLANTED_SERIAL)] = PLANTED_SERIAL.encode("ascii")

    sent_commands: list[str] = []

    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
    ):
        client = cls.return_value
        client.access_token = "tok-secret"
        client.async_login = AsyncMock(return_value={"accessToken": "tok-secret"})
        client.async_list_appliances = AsyncMock(
            return_value=[
                {"applianceCode": "APPL1", "sn8": KJRH120L_SN8, "sn": PLANTED_SERIAL}
            ]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l_status(bytes(kjrh_status_body))
        )
        client.async_query_sensors = AsyncMock(
            return_value=ITSSensors(raw_body=bytes([0x02, 0xFE] + [0] * 97))
        )
        bind_optional_probes(client, {0x05: ApiError("code=1214")})

        def _reply_frame(body: bytes) -> str:
            frame = bytes([0xAA, (len(body) + 10) & 0xFF, 0xC3, 0, 0, 0, 0, 0, 0, 0x03])
            frame += body
            return (frame + bytes([(~sum(frame[1:]) + 1) & 0xFF])).hex()

        async def fake_query(_code: str, cmd: str) -> str:
            sent_commands.append(cmd)
            if cmd == "ffff101010ff":
                return _reply_frame(bytes(kjrh_0x10))
            if cmd == "ffff010101ff":
                return _reply_frame(bytes(kjrh_status_body))
            raise ApiError("Command failed: System error (code=1214)", code=1214)

        client.async_query_hex_command = AsyncMock(side_effect=fake_query)
        entry = await _setup_entry(hass)
        sent_commands.clear()

        resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {"config_entry_id": entry.entry_id, "mode": PROBE_MODE_SUBTYPES},
            blocking=True,
            return_response=True,
        )

    assert sent_commands == [
        "ffff010101ff",
        "ffff020202ff",
        "ffff050505ff",
        "ffff070707ff",
        "ffff0a0a0aff",
        "ffff101010ff",
    ]
    assert resp["subtypes"]["0x01"]["outcome"] == "answered"
    assert resp["subtypes"]["0x10"]["outcome"] == "answered"
    assert resp["subtypes"]["0x10"]["body_len"] == 247

    frame_hex = resp["subtypes"]["0x10"]["frame"]
    assert PLANTED_SERIAL.encode("ascii").hex() not in frame_hex.replace(",", "")
    _, body = extract_c3_body(parse_hex_response(frame_hex))
    assert body[17] == 233
    assert bytes(body[130:134]) == bytes([0x00, 0xA9, 0x04, 0x0A])
    assert bytes(body[140:]) == bytes(247 - 140)


@pytest.mark.parametrize("profile", list(ModelProfile))
async def test_subtypes_probe_uses_adapter_build_query_for_every_dialect(
    profile: ModelProfile,
) -> None:
    """Every registered dialect's subtypes probe must emit adapter.build_query(st) (#413)."""
    from datetime import datetime

    from custom_components.iletcomfort.probe_capture import (
        PROBE_SUBTYPES,
        _run_subtypes_probe,
    )
    from custom_components.iletcomfort.protocols import get_adapter
    from custom_components.iletcomfort.protocols.profile import _SN8_PROFILES

    profile_to_sn8 = {p: sn8 for sn8, p in _SN8_PROFILES.items()}
    sn8 = None if profile is ModelProfile.STANDARD else profile_to_sn8[profile]
    adapter = get_adapter(sn8)
    assert adapter.profile is profile

    sent: list[str] = []

    class _FakeSession:
        async def async_run_authenticated_coro(self, func, *, reason: str):
            return await func()

    class _FakeClient:
        async def async_query_hex_command(self, _code: str, cmd: str) -> str:
            sent.append(cmd)
            raise ApiError("Command failed: System error (code=1214)", code=1214)

    class _FakeLock:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_exc):
            return None

    fake_coord = MagicMock()
    fake_coord.sn8 = sn8
    fake_coord.appliance_code = "APPL1"
    fake_coord.device_lock = _FakeLock()
    fake_coord.session = _FakeSession()
    fake_coord.client = _FakeClient()

    await _run_subtypes_probe(
        fake_coord,
        label=None,
        captured_at=datetime(2026, 12, 4, tzinfo=UTC),
    )

    assert sent == [adapter.build_query(subtype) for subtype in PROBE_SUBTYPES]
