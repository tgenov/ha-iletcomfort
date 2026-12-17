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
from custom_components.iletcomfort.energy_cloud import (
    EnergyApiError,
    EnergyResponse,
)
from custom_components.iletcomfort.probe_capture import (
    PROBE_MODE_ENERGY_SCHEMA,
    PROBE_MODE_ENERGY_TEMP_PROFILE,
    PROBE_MODE_PAGES,
    PROBE_MODE_SNAPSHOT,
    PROBE_MODE_SUBTYPES,
    SERVICE_CAPTURE_PROBE,
    THERMAL_ANALYSIS_URL,
    _async_probe_thermal_analysis,
    extract_hourly_temperatures,
    redact_probe_body,
    redact_probe_frame,
    summarize_energy_shape,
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


def test_summarize_energy_shape_strips_values_and_serials() -> None:
    payload = {
        "deviceSn": PLANTED_SERIAL,
        "deviceName": "My Secret Heat Pump",
        PLANTED_SERIAL: {"nested": 1},
        "electricityInfoDTOS": [
            {
                "type": "all",
                "unit": "kWh",
                "electricityInfoListDTOS": [
                    {"statisticalTime": "2026-12-15 04:00:00", "value": "42.7", "unit": "kWh"},
                    {"statisticalTime": "2026-12-15 05:00:00", "value": "0.0", "unit": "kWh"},
                ],
            }
        ],
        "zeroSeries": [
            {"value": 0, "yunit": "kW"},
            {"value": "0.00", "yunit": "kW"},
        ],
        "unexpectedKey": None,
    }
    shape = summarize_energy_shape(payload)
    dumped = json.dumps(shape)
    assert PLANTED_SERIAL not in dumped
    assert "My Secret Heat Pump" not in dumped
    assert "42.7" not in dumped
    assert "unexpectedKey" in shape["keys"]
    assert shape["keys"]["unexpectedKey"] == "null"
    assert shape["keys"]["deviceSn"] == "str"
    assert shape["keys"]["deviceName"] == "str"
    assert "<redacted>" in shape["keys"]
    elec_item = shape["keys"]["electricityInfoDTOS"]["item"]
    assert elec_item["keys"]["type"]["values"] == ["all"]
    assert elec_item["keys"]["unit"]["values"] == ["kWh"]
    pt_item = elec_item["keys"]["electricityInfoListDTOS"]["item"]
    assert pt_item["keys"]["statisticalTime"]["formats"] == ["9999-99-99 99:99:99"]
    assert pt_item["keys"]["value"]["all_zero"] is False
    assert shape["keys"]["zeroSeries"]["item"]["keys"]["value"]["all_zero"] is True


def test_summarize_energy_shape_redacts_sensitive_keys_enums_and_enforces_limits() -> None:
    payload = {
        "user@example.com": 1,
        "550e8400-e29b-41d4-a716-4466a54400b0": 2,
        "SN1A2B3C4D5E6F7G": 3,
        "My Heat Pump Name": 4,
        "type": "a@b.co",
        "sci": "1.5e-3",
        "nan_val": float("nan"),
        "nested": [[1, 2], [3, 4, 5, 6]],
        "deep": {"a": {"b": {"c": {"d": 1}}}},
    }
    shape = summarize_energy_shape(payload, max_depth=3, max_keys=6, max_items=3)
    dumped = json.dumps(shape)
    assert "user@example.com" not in dumped
    assert "550e8400-e29b-41d4-a716-4466a54400b0" not in dumped
    assert "SN1A2B3C4D5E6F7G" not in dumped
    assert "My Heat Pump Name" not in dumped
    assert "a@b.co" not in dumped
    assert shape["keys"]["type"] == "str"
    assert shape["keys"]["sci"] == {"type": "number", "count": 1, "all_zero": False}
    assert shape["keys"]["nan_val"] == {"type": "number", "count": 1, "all_zero": False}
    assert summarize_energy_shape({f"k{i}": i for i in range(6)}, max_keys=4)["dropped_keys"] == 2
    deep_shape = summarize_energy_shape({"a": {"b": {"c": 1}}}, max_depth=2)
    assert deep_shape["keys"]["a"]["keys"]["b"]["depth_limited"] is True
    nested_shape = summarize_energy_shape([[1, 2], [3, 4, 5, 6]], max_items=3)
    assert nested_shape["item"]["min_len"] == 2
    assert nested_shape["item"]["max_len"] == 4
    assert nested_shape["item"]["truncated"] is True


async def test_capture_probe_energy_schema_queries_all_region_hosts(hass) -> None:
    thermal_calls: list[tuple[str, dict[str, object]]] = []

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self.headers: dict[str, str] = {"Content-Length": str(len(body))}
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        class _Content:
            def __init__(self, data: bytes) -> None:
                self._data = data

            async def iter_chunked(self, _size: int):
                yield self._data

        @property
        def content(self):
            return self._Content(self._body)

    class _FakeWebSession:
        def post(self, url, *, data=None, headers=None, timeout=None, allow_redirects=None):
            assert allow_redirects is False
            payload = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
            thermal_calls.append((url, payload))
            body = json.dumps(
                {
                    "sn": PLANTED_SERIAL,
                    "totalPowerReport": {
                        "powerReportList": [
                            {
                                "periodOfTime": "2026-12-15",
                                "theHeatingPower": 5.7,
                                "theHotWaterPower": 2.1,
                                "theNoPatternPower": 0.4,
                            }
                        ]
                    },
                    "totalAuxiliaryRunningReport": {
                        "auxiliaryRunningTimeReportList": [
                            {"periodOfTime": "2026-12-15", "tbhElectricity": 4.2}
                        ]
                    },
                }
            ).encode("utf-8")
            return _FakeResp(200, body)

    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch("custom_components.iletcomfort.coordinator.EnergyCloudClient") as e_cls,
        patch(
            "custom_components.iletcomfort.probe_capture.async_get_clientsession",
            return_value=_FakeWebSession(),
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

        hosts = ("https://eu.ibuildinghvac.com", "https://hbtapp-prod.mideaibp.com")
        energy_client = MagicMock()
        energy_client.hosts = hosts
        energy_client.active_host = hosts[0]

        recorded_all_info: list[tuple[str, str, str, str]] = []

        async def _fake_fetch(query, *, host=None):
            used_host = host or hosts[0]
            if query.endpoint.value == "getAllInfoList":
                recorded_all_info.append(
                    (
                        used_host,
                        query.period.value,
                        query.start.isoformat(),
                        query.end.isoformat(),
                    )
                )
            if used_host == hosts[0] and query.endpoint.value == "getTotalDetail":
                raise EnergyApiError("boom", code=500)
            if used_host == hosts[0] and query.endpoint.value == "getHourInfoList":
                return EnergyResponse(
                    data={"newVendorField": [{"value": "42.7", "unit": "kWh"}]},
                )
            return EnergyResponse(
                data={
                    "sn": PLANTED_SERIAL,
                    "electricityInfoDTOS": [
                        {"type": "all", "value": "12.34", "statisticalTime": "2026-12-15"}
                    ],
                },
            )

        energy_client.async_fetch = AsyncMock(side_effect=_fake_fetch)
        e_cls.return_value = energy_client

        entry = await _setup_entry(hass)
        resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CAPTURE_PROBE,
            {
                "config_entry_id": entry.entry_id,
                "mode": PROBE_MODE_ENERGY_SCHEMA,
                "day": "2026-12-15",
                "label": "after-dec-8",
            },
            blocking=True,
            return_response=True,
        )
        assert resp["mode"] == PROBE_MODE_ENERGY_SCHEMA
        assert resp["day"] == "2026-12-15"
        assert resp["daily_window"] == "2026-12-09..2026-12-15"
        assert resp["week_window"] == "2026-12-13..2026-12-19"
        assert resp["month_window"] == "2026-12-01..2026-12-31"
        assert resp["year_window"] == "2026-01-01..2026-12-31"
        assert resp["label"] == "after-dec-8"
        assert set(resp["hosts"].keys()) == set(hosts)
        host0 = resp["hosts"][hosts[0]]
        assert host0["getTotalDetail"] == {
            "ok": False,
            "error_type": "EnergyApiError",
            "error_code": 500,
        }
        assert host0["getHourInfoList"]["ok"] is True
        assert "newVendorField" in host0["getHourInfoList"]["shape"]["keys"]
        assert host0["getAllInfoList"]["ok"] is True
        assert host0["getAllInfoList:WEEK"]["ok"] is True
        assert host0["getAllInfoList:MONTH"]["ok"] is True
        assert host0["getAllInfoList:YEAR"]["ok"] is True
        assert resp["hosts"][hosts[1]]["getHourInfoList"]["ok"] is True
        assert resp["hosts"][hosts[1]]["getAllInfoList:WEEK"]["ok"] is True
        assert resp["hosts"][hosts[1]]["getAllInfoList:MONTH"]["ok"] is True
        assert resp["hosts"][hosts[1]]["getAllInfoList:YEAR"]["ok"] is True
        assert recorded_all_info == [
            (hosts[0], "DAY", "2026-12-09", "2026-12-15"),
            (hosts[0], "WEEK", "2026-12-13", "2026-12-19"),
            (hosts[0], "MONTH", "2026-12-01", "2026-12-31"),
            (hosts[0], "YEAR", "2026-01-01", "2026-12-31"),
            (hosts[1], "DAY", "2026-12-09", "2026-12-15"),
            (hosts[1], "WEEK", "2026-12-13", "2026-12-19"),
            (hosts[1], "MONTH", "2026-12-01", "2026-12-31"),
            (hosts[1], "YEAR", "2026-01-01", "2026-12-31"),
        ]

        dumped = json.dumps(resp)
        assert PLANTED_SERIAL not in dumped
        assert "42.7" not in dumped
        assert "12.34" not in dumped
        assert "5.7" not in dumped
        assert "4.2" not in dumped
        assert "tok-secret" not in dumped
        assert resp["thermal_analysis"]["url"] == THERMAL_ANALYSIS_URL
        assert resp["thermal_analysis"]["results"]["DAY"]["ok"] is True
        assert resp["thermal_analysis"]["results"]["WEEK"]["ok"] is True
        assert (
            "totalPowerReport"
            in resp["thermal_analysis"]["results"]["WEEK"]["shape"]["keys"]
        )
        assert [c[1]["reportTimeType"] for c in thermal_calls] == ["DAY", "WEEK"]

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert "energy_schema" in diag["probe_captures"]
        assert PLANTED_SERIAL not in json.dumps(diag["probe_captures"]["energy_schema"])


async def test_probe_thermal_analysis_handles_errors_without_leaking_text() -> None:
    class _FailingSession:
        def post(self, url, **kwargs):
            raise RuntimeError(f"secret {PLANTED_SERIAL} exploded")

    result = await _async_probe_thermal_analysis(
        _FailingSession(),
        PLANTED_SERIAL,
        target_day=date(2026, 12, 16),
        week_start=date(2026, 12, 13),
        week_end=date(2026, 12, 19),
    )
    assert result["url"] == THERMAL_ANALYSIS_URL
    assert result["results"]["DAY"] == {
        "ok": False,
        "http_status": None,
        "error_type": "RuntimeError",
    }
    assert result["results"]["WEEK"] == {
        "ok": False,
        "http_status": None,
        "error_type": "RuntimeError",
    }
    assert PLANTED_SERIAL not in json.dumps(result)


async def test_probe_thermal_analysis_http_status_oversized_invalid_json_and_cancel() -> None:
    import asyncio

    class _Resp:
        def __init__(self, status: int, body: bytes, cl: str | None = None) -> None:
            self.status = status
            self.headers: dict[str, str] = {} if cl is None else {"Content-Length": cl}
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        class _Content:
            def __init__(self, data: bytes) -> None:
                self._data = data

            async def iter_chunked(self, _size: int):
                yield self._data

        @property
        def content(self):
            return self._Content(self._body)

    responses = iter(
        [
            _Resp(404, f"not found {PLANTED_SERIAL}".encode()),
            _Resp(200, b"not-json " + PLANTED_SERIAL.encode()),
        ]
    )

    class _Session:
        def post(self, url, **kwargs):
            return next(responses)

    res = await _async_probe_thermal_analysis(
        _Session(),
        PLANTED_SERIAL,
        target_day=date(2026, 12, 16),
        week_start=date(2026, 12, 13),
        week_end=date(2026, 12, 19),
    )
    assert res["results"]["DAY"] == {
        "ok": False,
        "http_status": 404,
        "error_type": "HttpStatusError",
    }
    assert res["results"]["WEEK"] == {
        "ok": False,
        "http_status": 200,
        "error_type": "JSONDecodeError",
    }
    assert PLANTED_SERIAL not in json.dumps(res)

    oversized_responses = iter(
        [
            _Resp(200, b"", cl=str(10 * 1024 * 1024)),
            _Resp(200, b"x" * (6 * 1024 * 1024)),
        ]
    )

    class _OversizedSession:
        def post(self, url, **kwargs):
            return next(oversized_responses)

    res_big = await _async_probe_thermal_analysis(
        _OversizedSession(),
        PLANTED_SERIAL,
        target_day=date(2026, 12, 16),
        week_start=date(2026, 12, 13),
        week_end=date(2026, 12, 19),
    )
    assert res_big["results"]["DAY"]["error_type"] == "ResponseTooLarge"
    assert res_big["results"]["WEEK"]["error_type"] == "ResponseTooLarge"

    class _CancelSession:
        def post(self, url, **kwargs):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _async_probe_thermal_analysis(
            _CancelSession(),
            PLANTED_SERIAL,
            target_day=date(2026, 12, 16),
            week_start=date(2026, 12, 13),
            week_end=date(2026, 12, 19),
        )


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
        for mode in (
            PROBE_MODE_PAGES,
            PROBE_MODE_SUBTYPES,
            PROBE_MODE_ENERGY_TEMP_PROFILE,
            PROBE_MODE_ENERGY_SCHEMA,
        ):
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

    result = await _run_subtypes_probe(
        fake_coord,
        label=None,
        captured_at=datetime(2026, 12, 4, tzinfo=UTC),
    )

    expected = [adapter.build_query(subtype) for subtype in PROBE_SUBTYPES]
    expected += [cmd for _, cmd, _ in adapter.diagnostic_table_probes()]
    assert sent == expected
    assert ("tables" in result) is bool(adapter.diagnostic_table_probes())


async def test_subtypes_probe_includes_kjr86t3_table_700_error_info() -> None:
    """KJR-86T3 subtypes probe also captures table 700 (error_info) for #330."""
    from datetime import datetime

    from custom_components.iletcomfort.probe_capture import _run_subtypes_probe
    from custom_components.iletcomfort.protocols.codecs import build_c3_frame
    from custom_components.iletcomfort.protocols.kjr86t3 import (
        KJR86T3_TABLE_ERROR_INFO,
        build_kjr86t3_table_query,
    )
    from custom_components.iletcomfort.protocols.profile import KJR86T3_SN8

    table_700_cmd = build_kjr86t3_table_query(KJR86T3_TABLE_ERROR_INFO)
    # Build a synthetic table-700 reply: 00 02 bc ... with an ASCII fault code
    # ("E8") and a planted 22-char serial to confirm defense-in-depth scrubbing.
    reply_body = bytearray(48)
    reply_body[0] = 0x00
    reply_body[1:3] = KJR86T3_TABLE_ERROR_INFO.to_bytes(2, "big")
    reply_body[5] = 0x83
    reply_body[12:14] = b"E8"
    reply_body[20 : 20 + len(PLANTED_SERIAL)] = PLANTED_SERIAL.encode("ascii")
    table_700_reply = build_c3_frame(0x03, bytes(reply_body))

    class _FakeSession:
        async def async_run_authenticated_coro(self, func, *, reason: str):
            return await func()

    class _FakeClient:
        async def async_query_hex_command(self, _code: str, cmd: str) -> str:
            if cmd == table_700_cmd:
                return table_700_reply
            return build_c3_frame(0x03, bytes([0x01]))

    class _FakeLock:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_exc):
            return None

    fake_coord = MagicMock()
    fake_coord.sn8 = KJR86T3_SN8
    fake_coord.appliance_code = "APPL1"
    fake_coord.device_lock = _FakeLock()
    fake_coord.session = _FakeSession()
    fake_coord.client = _FakeClient()

    result = await _run_subtypes_probe(
        fake_coord,
        label="fault-capture",
        captured_at=datetime(2026, 12, 18, tzinfo=UTC),
    )

    assert "tables" in result
    t700 = result["tables"]["table_700"]
    assert t700["outcome"] == "answered"
    assert t700["body_len"] == len(reply_body)
    assert PLANTED_SERIAL.encode("ascii").hex() not in t700["frame"].replace(",", "")
    assert b"E8".hex() in t700["frame"].replace(",", "")


async def test_subtypes_probe_classifies_kjr86t3_table_700_echo() -> None:
    """An echoed table-700 query (body[0]==0x01) is classified as 'echo'."""
    from datetime import datetime

    from custom_components.iletcomfort.probe_capture import _run_subtypes_probe
    from custom_components.iletcomfort.protocols.codecs import build_c3_frame
    from custom_components.iletcomfort.protocols.kjr86t3 import (
        KJR86T3_TABLE_ERROR_INFO,
        build_kjr86t3_table_query,
    )
    from custom_components.iletcomfort.protocols.profile import KJR86T3_SN8

    table_700_cmd = build_kjr86t3_table_query(KJR86T3_TABLE_ERROR_INFO)

    class _FakeSession:
        async def async_run_authenticated_coro(self, func, *, reason: str):
            return await func()

    class _FakeClient:
        async def async_query_hex_command(self, _code: str, cmd: str) -> str:
            if cmd == table_700_cmd:
                return table_700_cmd  # exact echo of request
            return build_c3_frame(0x03, bytes([0x01]))

    class _FakeLock:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_exc):
            return None

    fake_coord = MagicMock()
    fake_coord.sn8 = KJR86T3_SN8
    fake_coord.appliance_code = "APPL1"
    fake_coord.device_lock = _FakeLock()
    fake_coord.session = _FakeSession()
    fake_coord.client = _FakeClient()

    result = await _run_subtypes_probe(
        fake_coord,
        label=None,
        captured_at=datetime(2026, 12, 18, tzinfo=UTC),
    )

    assert result["tables"]["table_700"]["outcome"] == "echo"
