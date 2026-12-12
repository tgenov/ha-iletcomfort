"""Unit tests for the iLetComfort API client error mapping."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.iletcomfort.api import (
    ApiError,
    AuthError,
    ILetComfortClient,
    ITSStatus,
    build_c3_query,
    mask_identifier,
)
from custom_components.iletcomfort.protocols import get_adapter
from custom_components.iletcomfort.protocols.redact import redact_frame_hex_for_log


def _make_client() -> ILetComfortClient:
    return ILetComfortClient(api_base="https://us.dollin.net")


def _c3_frame(body: bytes) -> str:
    """Build a minimal C3 response frame hex string wrapping the given body.

    ``extract_c3_body`` slices ``raw[10:-1]`` and does not validate the
    checksum, so a 10-byte header + body + 1 trailing byte is enough.
    """
    header = bytes([0xAA, 0x00, 0xC3, 0, 0, 0, 0, 0, 0, 0x04])
    return (header + body + b"\x00").hex()


def test_mask_identifier_suffix_masks_long_value():
    """A long device id keeps the first 5 chars and hides the rest."""
    assert mask_identifier("153931629126443") == "15393…"


def test_mask_identifier_fully_masks_short_value():
    """A value no longer than ``keep`` is fully masked (don't expose it)."""
    # len("APPL1") == 5 == keep → fully masked, not echoed back.
    assert mask_identifier("APPL1") == "…"
    assert mask_identifier("abc") == "…"


def test_mask_identifier_empty_and_none_return_empty_string():
    """None / empty values return an empty string."""
    assert mask_identifier(None) == ""
    assert mask_identifier("") == ""


def test_mask_identifier_respects_custom_keep():
    """A custom ``keep`` controls the visible prefix length."""
    assert mask_identifier("153931629126443", keep=3) == "153…"


def test_login_success_returns_data_and_stores_token():
    client = _make_client()
    fake_response = {
        "code": 0,
        "data": {"accessToken": "us_A_token", "uid": "42"},
    }
    with patch.object(client, "_post_sync", return_value=fake_response):
        data = client.login("user@example.com", "secret")

    assert data["accessToken"] == "us_A_token"
    assert client.access_token == "us_A_token"


def test_login_raises_auth_error_only_for_auth_code_range():
    """Codes in the 14xxx range are account/auth-related; others are API errors."""
    client = _make_client()

    for auth_code in (14000, 14001, 14002, 14005):
        with patch.object(
            client, "_post_sync",
            return_value={"code": auth_code, "msg": "auth failure"},
        ):
            with pytest.raises(AuthError) as exc_info:
                client.login("user@example.com", "x")
            assert str(auth_code) in str(exc_info.value)

    for api_code in (1, 3301, 9999):
        with patch.object(
            client, "_post_sync",
            return_value={"code": api_code, "msg": "api failure"},
        ):
            with pytest.raises(ApiError) as exc_info:
                client.login("user@example.com", "x")
            assert not isinstance(exc_info.value, AuthError)
            assert str(api_code) in str(exc_info.value)


def _std_status_plan():
    return get_adapter(None).plan_status_read()


def _std_sensors_plan():
    return get_adapter(None).plan_sensors_read()


async def test_query_sensors_raises_on_echo_only_frame():
    """A sensors response that is just the subtype echo must raise ApiError.

    Reproduces issue #5 ("SENSORS RAW: 02"): the device returned a one-byte
    body, which would otherwise decode to an all-defaults ITSSensors and blank
    every entity. Raising lets the coordinator fall back to cached data.
    """
    client = _make_client()
    echo_only = _c3_frame(b"\x02")
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=echo_only
    ):
        with pytest.raises(ApiError) as exc_info:
            await client.async_query_sensors("APPL1", _std_sensors_plan())

    assert "truncated" in str(exc_info.value)


async def test_query_sensors_raises_on_partial_frame():
    """A 31-byte sensor body leaves odu_voltage (and temps) undecoded.

    The highest offset among sensor.py's ITSSensors entities is odu_voltage,
    decoded only when body_len > d+30 (>= 32). A 31-byte body would replace
    cached values for those entities with 0/None, so it must be rejected.
    """
    client = _make_client()
    thirty_one = _c3_frame(bytes(31))
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=thirty_one
    ):
        with pytest.raises(ApiError):
            await client.async_query_sensors("APPL1", _std_sensors_plan())


async def test_query_sensors_accepts_full_data_block():
    """A 32-byte sensor body populates every exposed entity (incl. odu_voltage)."""
    client = _make_client()
    body = bytearray(32)
    body[1] = 0x07   # status_byte = body[d+0]
    body[30] = 230   # odu_voltage = body[d+29]
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(bytes(body))
    ):
        sensors = await client.async_query_sensors("APPL1", _std_sensors_plan())

    assert sensors.status_byte == 0x07
    assert sensors.odu_voltage == 230


async def test_query_status_raises_on_truncated_frame():
    """A status body shorter than the primary fields must raise ApiError."""
    client = _make_client()
    truncated = _c3_frame(b"\x01\x00")  # subtype echo + 1 byte, < 6 bytes
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=truncated
    ):
        with pytest.raises(ApiError) as exc_info:
            await client.async_query_status("APPL1", _std_status_plan())

    assert "truncated" in str(exc_info.value)


async def test_query_status_decodes_full_frame():
    """A substantive status body still decodes normally (no false positive)."""
    client = _make_client()
    # d=1, so body[2] (d+1) is the mode byte; set it to 1 (Heat).
    body = bytes([0x01, 0x00, 0x01]) + bytes(17)  # 20-byte body, >= 6
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(body)
    ):
        status = await client.async_query_status("APPL1", _std_status_plan())

    assert isinstance(status, ITSStatus)
    assert status.mode == 1
    assert status.mode_name == "Heat"


# Real frames captured from a Midea MSC-70D2N8-A (issue #11), compressor running.
ISSUE_11_SENSORS_BODY = bytes(
    int(b, 16) for b in (
        "02,01,00,00,00,00,00,00,00,00,00,00,01,02,00,29,49,12,00,01,00,33,"
        "3e,41,69,40,42,ef,04,00,eb,03,31,37,0c,31,37,0c,31,67,23,00,00,01,"
        "72,00,00,00,00,00,00"
    ).split(",")
)
ISSUE_11_STATUS_BODY = bytes(
    int(b, 16) for b in (
        "01,01,01,42,4b,2d,3f,37,0f,23,37,25,28,c0,00,00,80,23,2d,3f,37,00,"
        "23,37,00,3f,00,00,00,00,00,00,01,c2,00,00,01,00,0a,dc,04,e2,00,33,"
        "00,00,00,16,00,00,01"
    ).split(",")
)


async def test_query_sensors_scales_odu_current_to_amps():
    """ODU Current must be the fixed-point value (raw / 256), not the raw int.

    In the real MSC-70D2N8-A frame (issue #11) the current bytes 0x04,0x00
    decode big-endian to 1024, which the integration used to surface as
    "1024 A". The official app shows 4 A, confirming a ÷256 scale.
    """
    client = _make_client()
    with patch.object(
        client, "async_send_hex_command",
        new_callable=AsyncMock,
        return_value=_c3_frame(ISSUE_11_SENSORS_BODY),
    ):
        sensors = await client.async_query_sensors("APPL1", _std_sensors_plan())

    assert sensors.odu_current == 4.0
    assert sensors.odu_voltage == 235
    assert sensors.dc_current == 3


async def test_query_status_marks_compressor_running_from_frequency():
    """Real 51-byte MSC-70D2N8-A frame (issue #11) decodes body[16] compSta and 51 Hz."""
    client = _make_client()
    with patch.object(
        client, "async_send_hex_command",
        new_callable=AsyncMock,
        return_value=_c3_frame(ISSUE_11_STATUS_BODY),
    ):
        status = await client.async_query_status("APPL1", _std_status_plan())

    assert status.comp_frq == 51
    assert status.status_flags_raw == 0x80
    assert status.comp_running is True
    assert status.fan_speed_rpm == 450
    assert status.comp_run_minutes == 0


KJRH120L_SN8 = "17100003"


async def test_query_status_uses_short_command_for_kjrh120l():
    """KJRH-120L (sn8 17100003) must send the short ``ffff010101ff`` status query.

    Its cloud rejects the standard long C3 frame with code 1214 (issues #21/#5).
    """
    client = _make_client()
    body = bytes([0x01, 0x00, 0x00]) + bytes(17)
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(body),
    ) as mock_send:
        await client.async_query_status("APPL1", get_adapter(KJRH120L_SN8).plan_status_read())

    assert mock_send.call_args.args[1] == "ffff010101ff"


async def test_query_status_uses_long_command_for_standard_sn8():
    """An unknown/None sn8 must keep sending the legacy long C3 status query."""
    client = _make_client()
    body = bytes([0x01, 0x00, 0x00]) + bytes(17)
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(body),
    ) as mock_send:
        await client.async_query_status("APPL1", _std_status_plan())

    assert mock_send.call_args.args[1] == build_c3_query(0x01)


async def test_query_sensors_uses_short_command_for_kjrh120l():
    """KJRH-120L (sn8 17100003) must send the short ``ffff020202ff`` sensors query."""
    client = _make_client()
    body = bytearray(32)
    body[1] = 0x07
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(bytes(body)),
    ) as mock_send:
        await client.async_query_sensors("APPL1", get_adapter(KJRH120L_SN8).plan_sensors_read())

    assert mock_send.call_args.args[1] == "ffff020202ff"


async def test_query_sensors_uses_long_command_for_standard_sn8():
    """An unknown/None sn8 must keep sending the legacy long C3 sensors query."""
    client = _make_client()
    body = bytearray(32)
    body[1] = 0x07
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(bytes(body)),
    ) as mock_send:
        await client.async_query_sensors("APPL1", _std_sensors_plan())

    assert mock_send.call_args.args[1] == build_c3_query(0x02)


async def test_status_flag_zero_and_no_frequency_keeps_compressor_off():
    """A genuinely idle unit (flag 0, comp_frq 0) must not report running."""
    client = _make_client()
    # 50-byte body so comp_frq is decoded (needs body_len > d+48); all zeros
    # after the subtype leave both the flag byte and comp_frq at 0.
    body = bytes([0x01]) + bytes(49)
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=_c3_frame(body)
    ):
        status = await client.async_query_status("APPL1", _std_status_plan())

    assert status.comp_frq == 0
    assert status.comp_running is False


def test_debug_log_raw_response_redacts_or_omits_hex(caplog):
    """Without a redactor, DEBUG logs emit only byte length; with one, redacted hex."""
    import logging

    raw_hex = _c3_frame(bytes([0x0A]) + bytes(20))
    plain_client = _make_client()
    with caplog.at_level(logging.DEBUG, logger="custom_components.iletcomfort.api"):
        plain_client._debug_log_raw_response("probe", raw_hex)
    assert "bytes>" in caplog.text
    assert raw_hex.lower() not in caplog.text

    caplog.clear()
    redacting_client = ILetComfortClient(
        api_base="https://example.test",
        log_redactor=redact_frame_hex_for_log,
    )
    with caplog.at_level(logging.DEBUG, logger="custom_components.iletcomfort.api"):
        redacting_client._debug_log_raw_response("probe", raw_hex)
    assert f"probe raw response: {redact_frame_hex_for_log(raw_hex)}" in caplog.text


def test_its_status_type_hints_resolve_at_runtime():
    """ITSStatus has no forward references to dialect modules; get_type_hints works."""
    import typing

    hints = typing.get_type_hints(ITSStatus)
    assert "dialect_status" in hints


# --- App client certificate issuance (MQTT push, issue #55) --------------------

def test_create_app_cert_returns_bundle_from_data():
    client = _make_client()
    client.access_token = "TOKEN"
    resp = {
        "code": 0,
        "data": {
            "privateKey": "-----BEGIN RSA PRIVATE KEY-----\nAAA\n-----END RSA PRIVATE KEY-----",
            "certificatePem": "-----BEGIN CERTIFICATE-----\nBBB\n-----END CERTIFICATE-----",
            "endpoint": "a39t91kk7ictzi-ats.iot.us-west-2.amazonaws.com",
            "port": "8883",
        },
    }
    with patch.object(client, "_post_sync", return_value=resp) as mock_req:
        cert = client.create_app_cert()

    # iot-key signing + the accessToken header are what this endpoint requires.
    req = mock_req.call_args.args[0]
    assert req.url.endswith("/v1/certificate/create/app/cert")
    assert req.headers["accessToken"] == "TOKEN"
    assert cert.private_key.startswith("-----BEGIN RSA PRIVATE KEY-----")
    assert cert.certificate_pem.startswith("-----BEGIN CERTIFICATE-----")
    assert cert.endpoint == "a39t91kk7ictzi-ats.iot.us-west-2.amazonaws.com"
    assert cert.port == 8883


def test_create_app_cert_repr_does_not_leak_key_material():
    """A cert bundle must never render its private key in logs/reprs."""
    client = _make_client()
    client.access_token = "TOKEN"
    resp = {"code": 0, "data": {
        "privateKey": "-----BEGIN RSA PRIVATE KEY-----\nSECRETKEYBYTES\n-----END RSA PRIVATE KEY-----",
        "certificatePem": "-----BEGIN CERTIFICATE-----\nCERTBYTES\n-----END CERTIFICATE-----",
        "endpoint": "broker.invalid", "port": "8883"}}
    with patch.object(client, "_post_sync", return_value=resp):
        cert = client.create_app_cert()

    assert "SECRETKEYBYTES" not in repr(cert)
    assert "CERTBYTES" not in repr(cert)


def test_create_app_cert_raises_api_error_on_failure():
    client = _make_client()
    client.access_token = "TOKEN"
    with patch.object(client, "_post_sync", return_value={"code": 5, "msg": "No login credential"}):
        with pytest.raises(ApiError) as exc:
            client.create_app_cert()
    assert "5" in str(exc.value)


# Pinned from DollinCloudClient._v1_request before build_v1_headers existed
# (origin/main 06ce319), with the clock and random values frozen as in
# _freeze_v1_clock. A change inside build_v1_headers must fail this test.
_FROZEN_V1_COMMON = [
    ("random", "202311142213204242"),
    ("src", "20"),
    ("appid", "8010"),
    ("language", "en_US"),
    ("clienttype", "2"),
    ("appvnum", "1.6.4"),
    ("stamp", "20231114221320"),
    ("deviceid", "2C24D7A681F6214A512153AA970B5A0C"),
]
_FROZEN_V1_REQID = ("reqid", "235cd2d91011fd5517819929a8d5da6c")
_FROZEN_APP_SIGN = "2516ed39fea0a52128bc78b7c1187d0f9384e13a13f6744f2b26ba9d2a1f0549"
_FROZEN_IOT_SIGN = "e8f80fd15ed2a48df902b3d8ed7b0615aed3fa5180a4a12679622edb5beb1278"


def _freeze_v1_clock(monkeypatch) -> None:
    import time as real_time
    import types

    from custom_components.iletcomfort import dollin_protocol

    frozen = 1_700_000_000.5
    monkeypatch.setattr(dollin_protocol, "time", types.SimpleNamespace(
        time=lambda: frozen,
        localtime=lambda t=None: real_time.gmtime(frozen if t is None else t),
        strftime=lambda fmt, t=None: real_time.strftime(
            fmt, real_time.gmtime(frozen) if t is None else t,
        ),
    ))
    monkeypatch.setattr(dollin_protocol, "random_module", types.SimpleNamespace(
        randint=lambda _a, _b: 4242, random=lambda: 0.25,
    ))


@pytest.mark.parametrize(
    ("kwargs", "expected_tail"),
    [
        (
            {"use_iot_key": False},
            [
                ("sign", _FROZEN_APP_SIGN),
                _FROZEN_V1_REQID,
                ("Content-Type", "application/json"),
            ],
        ),
        (
            {"use_iot_key": True},
            [
                ("sign", _FROZEN_IOT_SIGN),
                _FROZEN_V1_REQID,
                ("Content-Type", "application/json"),
            ],
        ),
        (
            {"use_iot_key": True, "include_access_token": True, "access_token": "TOKENVALUE"},
            [
                ("sign", _FROZEN_IOT_SIGN),
                _FROZEN_V1_REQID,
                ("Content-Type", "application/json"),
                ("accessToken", "TOKENVALUE"),
            ],
        ),
    ],
)
def test_v1_request_headers_are_pinned_with_a_frozen_clock(
    monkeypatch, kwargs, expected_tail,
) -> None:
    from custom_components.iletcomfort.dollin_protocol import (
        APP_USER_AGENT,
        build_v1_request,
    )

    _freeze_v1_clock(monkeypatch)
    req = build_v1_request("https://us.dollin.net", "/x", {"a": 1}, **kwargs)

    assert req.body == '{"a":1}'
    assert "TOKENVALUE" not in repr(req)
    assert '{"a":1}' not in repr(req)
    headers = dict(req.headers)
    assert headers.pop("User-Agent") == APP_USER_AGENT
    assert list(headers.items()) == _FROZEN_V1_COMMON + expected_tail


@pytest.mark.parametrize(
    ("raw_code", "expected_code"),
    [
        (1214, 1214),
        (9999, 9999),
        ("not-an-int", None),
        (True, None),
        (None, None),
    ],
)
def test_dollin_parsers_populate_structured_api_error_code(
    raw_code: object, expected_code: int | None
) -> None:
    """All Dollin response parsers set structured ApiError.code (excluding bool) (#516)."""
    from custom_components.iletcomfort.dollin_protocol import (
        parse_create_app_cert_response,
        parse_list_appliances_response,
        parse_login_response,
        parse_send_hex_response,
    )

    # parse_login_response: code != 0 -> ApiError
    with pytest.raises(ApiError) as exc_login:
        parse_login_response({"code": raw_code, "msg": "fail"})
    assert exc_login.value.code == expected_code

    # parse_list_appliances_response: code != 0 -> ApiError
    with pytest.raises(ApiError) as exc_list:
        parse_list_appliances_response({"code": raw_code, "msg": "fail"})
    assert exc_list.value.code == expected_code

    # parse_send_hex_response: code != 0 -> ApiError
    with pytest.raises(ApiError) as exc_hex:
        parse_send_hex_response({"code": raw_code, "msg": "fail"})
    assert exc_hex.value.code == expected_code

    # parse_create_app_cert_response: code != 0 -> ApiError
    with pytest.raises(ApiError) as exc_cert:
        parse_create_app_cert_response({"code": raw_code, "msg": "fail"})
    assert exc_cert.value.code == expected_code
