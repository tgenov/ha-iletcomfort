"""Tests for the signed energy-statistics cloud client (``energy_cloud.py``, #277).

No test sends a real request: the transport is a fake session, and an autouse
guard makes ``HTTPAdapter.send`` fail.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import subprocess
import sys
import textwrap
import traceback
from datetime import date, datetime
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from custom_components.iletcomfort import cloud, dollin_protocol, energy_cloud
from custom_components.iletcomfort.const import REGION_EU, REGION_US
from custom_components.iletcomfort.energy_cloud import (
    EnergyApiError,
    EnergyAuthError,
    EnergyCloudClient,
    EnergyCloudError,
    EnergyEndpoint,
    EnergyPeriod,
    EnergyQuery,
    EnergyRegionError,
    EnergyResponse,
    EnergyResponseError,
    EnergySignatureError,
    EnergyTokenMissingError,
    EnergyTransportError,
    build_headers,
    build_request,
    energy_hosts,
    parse_envelope,
)
from custom_components.iletcomfort.session import AuthError

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "custom_components" / "iletcomfort"

SERIAL = "0000C3110171H120F00000AB12345678"
TOKEN = "SECRET-TOKEN-0123456789abcdef"
ENERGY_VALUE = "123456.789"

US_HOST = "https://us.ibuildinghvac.com"
EU_HOST_1 = "https://eu.ibuildinghvac.com"
EU_HOST_2 = "https://hbtapp-prod.mideaibp.com"

V1_HEADER_NAMES = {
    "random", "src", "appid", "language", "clienttype", "appvnum",
    "stamp", "deviceid", "sign", "reqid",
}
ENERGY_HEADER_NAMES = V1_HEADER_NAMES | {"accessToken", "Content-Type", "User-Agent"}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _envelope(code: int = 200, *, success: bool | None = None, data: Any = None) -> dict:
    return {
        "success": (code == 200) if success is None else success,
        "errorCode": code,
        "errorMsg": None if code == 200 else f"failed for {SERIAL}",
        "args": None,
        "data": data,
    }


class _FakeContent:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response

    async def iter_chunked(self, n: int):
        async for chunk in self._response._iter_chunks(n):
            yield chunk


class FakeResponse:
    """A streamed aiohttp-like response: async context manager + ``content.iter_chunked``."""

    def __init__(
        self,
        payload: Any = None,
        *,
        status: int = 200,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        chunk_size: int = 1024,
    ) -> None:
        if content is None:
            content = json.dumps(payload).encode("utf-8")
        self.content_bytes = content
        self.status = status
        self.headers = headers or {}
        self.closed = False
        self._chunk = chunk_size
        self.content = _FakeContent(self)

    async def _iter_chunks(self, _chunk_size: int = 1):
        for i in range(0, len(self.content_bytes), self._chunk):
            yield self.content_bytes[i:i + self._chunk]

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.closed = True


class FakeSession:
    """Records each POST. ``routes`` maps a host to a list of results (FIFO)."""

    def __init__(self, routes: dict[str, list[Any]] | None = None) -> None:
        self.routes: dict[str, list[Any]] = routes or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responses: list[FakeResponse] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((url, kwargs))
        host = next(h for h in self.routes if url.startswith(h))
        queue = self.routes[host]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, FakeResponse):
            self.responses.append(item)
            return item
        response = FakeResponse(item)
        self.responses.append(response)
        return response

    def hosts_called(self) -> list[str]:
        return [next(h for h in self.routes if url.startswith(h)) for url, _ in self.calls]


def _client(session: FakeSession, region: str = REGION_EU, token: Any = TOKEN, **kwargs):
    provider = token if callable(token) else (lambda: token)
    return EnergyCloudClient(
        region, provider, websession=session, **kwargs  # type: ignore[arg-type]
    )


def _v1_sign(prefix: str, body: str, random_value: str) -> str:
    return hmac.new(
        cloud.APP_SECRET.encode("ascii"),
        (prefix + body + random_value).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

DAY = date(2026, 11, 27)
START = date(2026, 10, 29)

ENDPOINT_CASES = [
    (EnergyQuery.energy_latest(SERIAL), "/api/apps-oem/v3/energy/getEnergyLatest",
     {"sn": SERIAL, "app": "iLetComfort"}),
    (EnergyQuery.total_detail(SERIAL), "/api/apps-oem/v3/energy/getTotalDetail",
     {"sn": SERIAL, "app": "iLetComfort"}),
    (EnergyQuery.summary_detail(SERIAL), "/api/apps-oem/v3/energy/getSummaryDetail",
     {"sn": SERIAL, "app": "iLetComfort"}),
    (EnergyQuery.hour_info(SERIAL, DAY), "/api/apps-oem/v3/energy/getHourInfoList",
     {"sn": SERIAL, "day": "2026-11-27", "app": "iLetComfort"}),
    (EnergyQuery.all_info(SERIAL, EnergyPeriod.DAY, START, DAY),
     "/api/apps-oem/v3/energy/getAllInfoList",
     {"sn": SERIAL, "type": "DAY", "startTime": "2026-10-29", "endTime": "2026-11-27",
      "app": "iLetComfort"}),
    (EnergyQuery.start_date(SERIAL),
     "/api/apps-oem/energyStatistics/check/getStartDateForSn",
     {"sn": SERIAL, "nid": SERIAL, "app": "iLetComfort"}),
]


@pytest.mark.parametrize(("query", "path", "body"), ENDPOINT_CASES)
def test_build_request_path_and_compact_body(query, path, body) -> None:
    got_path, text = build_request(query)

    assert got_path == path
    assert json.loads(text) == body
    assert list(json.loads(text)) == list(body)  # key order as in the app
    assert text == json.dumps(body, separators=(",", ":"))


def test_every_endpoint_has_a_case() -> None:
    assert {case[0].endpoint for case in ENDPOINT_CASES} == set(EnergyEndpoint)


@pytest.mark.parametrize("period", list(EnergyPeriod))
def test_all_info_period_values(period) -> None:
    _, text = build_request(EnergyQuery.all_info(SERIAL, period, START, DAY))

    assert json.loads(text)["type"] == period.value
    assert period.value in {"DAY", "WEEK", "MONTH", "YEAR"}


@pytest.mark.parametrize(
    "factory",
    [
        lambda: EnergyQuery.energy_latest(""),
        lambda: EnergyQuery.energy_latest("  "),
        lambda: EnergyQuery.energy_latest(123),  # type: ignore[arg-type]
        lambda: EnergyQuery.hour_info(SERIAL, "2026-11-27"),  # type: ignore[arg-type]
        lambda: EnergyQuery.hour_info(SERIAL, datetime(2026, 11, 27, 1)),
        lambda: EnergyQuery.all_info(SERIAL, "DAY", START, DAY),  # type: ignore[arg-type]
        lambda: EnergyQuery.all_info(SERIAL, EnergyPeriod.DAY, DAY, START),
        lambda: EnergyQuery.all_info(SERIAL, EnergyPeriod.DAY, None, DAY),  # type: ignore[arg-type]
        lambda: EnergyQuery(EnergyEndpoint.HOUR_INFO_LIST, SERIAL),
        lambda: EnergyQuery(EnergyEndpoint.ENERGY_LATEST, SERIAL, day=DAY),
        lambda: EnergyQuery(EnergyEndpoint.ALL_INFO_LIST, SERIAL, start=START, end=DAY),
    ],
)
def test_query_validation_rejects_bad_params(factory) -> None:
    with pytest.raises(ValueError):
        factory()


def test_query_repr_and_validation_errors_hide_the_serial() -> None:
    query = EnergyQuery.hour_info(SERIAL, DAY)

    assert SERIAL not in repr(query)
    with pytest.raises(ValueError) as err:
        EnergyQuery.all_info(SERIAL, EnergyPeriod.DAY, DAY, START)
    assert SERIAL not in str(err.value)


def test_energy_hosts_per_region() -> None:
    assert energy_hosts(REGION_US) == (US_HOST,)
    assert energy_hosts(REGION_EU) == (EU_HOST_1, EU_HOST_2)
    with pytest.raises(ValueError):
        energy_hosts("cn")


# ---------------------------------------------------------------------------
# Headers and signing
# ---------------------------------------------------------------------------

def test_headers_are_the_v1_set_with_token_content_type_and_user_agent() -> None:
    headers = build_headers('{"sn":"x","app":"iLetComfort"}', TOKEN)

    assert set(headers) == ENERGY_HEADER_NAMES
    assert headers["accessToken"] == TOKEN
    assert headers["Content-Type"] == "application/json"
    assert headers["User-Agent"] == cloud.APP_USER_AGENT
    assert headers["appid"] == cloud.APP_ID
    assert len(headers["stamp"]) == 14 and headers["stamp"].isdigit()
    assert len(headers["deviceid"]) == 32
    assert len(headers["reqid"]) == 32


def test_headers_sign_with_the_app_key_not_the_iot_key() -> None:
    body = '{"sn":"x","app":"iLetComfort"}'
    headers = build_headers(body, TOKEN)

    assert headers["sign"] == _v1_sign(cloud.APP_KEY, body, headers["random"])
    assert headers["sign"] != _v1_sign(cloud.IOT_KEY, body, headers["random"])


def test_headers_use_the_shared_sign_v1_at_call_time(monkeypatch) -> None:
    seen: list = []

    def spy(json_body, *, use_iot_key=False):
        seen.append((json_body, use_iot_key))
        return "SIG", "RND"

    monkeypatch.setattr(dollin_protocol, "sign_v1", spy)
    headers = build_headers("{}", TOKEN)

    assert seen == [("{}", False)]
    assert headers["sign"] == "SIG"
    assert headers["random"] == "RND"


def test_headers_clock_and_random_are_injectable() -> None:
    signer = lambda _b, *, use_iot_key=False: ("S", "R")  # noqa: E731
    first = build_headers("{}", TOKEN, signer=signer, now=1_700_000_000.0, rand=0.5)
    second = build_headers("{}", TOKEN, signer=signer, now=1_700_000_000.0, rand=0.5)

    assert first == second
    assert first == {
        **cloud.build_v1_headers("S", "R", now=1_700_000_000.0, rand=0.5),
        "accessToken": TOKEN,
        "Content-Type": "application/json",
        "User-Agent": cloud.APP_USER_AGENT,
    }


async def test_headers_match_the_integration_v1_request() -> None:
    """Drift guard against dollin_protocol.build_v1_request (what goes on the wire)."""
    theirs_req = dollin_protocol.build_v1_request(
        "https://x.invalid", "/p", {}, include_access_token=True, access_token=TOKEN
    )
    session = FakeSession({US_HOST: [_envelope(data={})]})
    await _client(session, REGION_US).async_fetch(EnergyQuery.energy_latest(SERIAL))

    theirs = {k.lower(): v for k, v in theirs_req.headers.items()}
    ours = {k.lower(): v for k, v in session.calls[0][1]["headers"].items()}
    assert set(ours) == set(theirs)
    dynamic = {"random", "stamp", "deviceid", "sign", "reqid"}
    for name in set(ours) - dynamic:
        assert ours[name] == theirs[name], name
    assert ours["user-agent"] == cloud.APP_USER_AGENT


async def test_sent_bytes_are_the_signed_text() -> None:
    session = FakeSession({US_HOST: [_envelope(data={"ok": 1})]})
    client = _client(session, REGION_US)

    for query, path, _body in ENDPOINT_CASES:
        await client.async_fetch(query)
        url, kwargs = session.calls[-1]
        data = kwargs["data"]
        assert url == US_HOST + path
        assert type(data) is bytes
        _, text = build_request(query)
        assert data == text.encode("utf-8")
        headers = kwargs["headers"]
        assert set(headers) == ENERGY_HEADER_NAMES
        assert headers["sign"] == _v1_sign(cloud.APP_KEY, text, headers["random"])
        assert kwargs["allow_redirects"] is False
        assert 0 < kwargs["timeout"].total <= 60


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------

def _raw(payload: Any) -> bytes:
    return json.dumps(payload).encode("utf-8")


def test_envelope_ok_returns_raw_data() -> None:
    data = {"list": [{"statisticalTime": "2026-11-27", "value": ENERGY_VALUE}]}

    response = parse_envelope(200, _raw(_envelope(data=data)))

    assert response == EnergyResponse(data=data)
    assert ENERGY_VALUE not in repr(response)


@pytest.mark.parametrize("data", [None, [], [1, 2]])
def test_envelope_ok_with_null_or_list_data_is_not_an_error(data) -> None:
    assert parse_envelope(200, _raw(_envelope(data=data))).data == data


def test_envelope_ok_without_data_key_is_none() -> None:
    assert parse_envelope(200, _raw({"success": True, "errorCode": 200})).data is None


@pytest.mark.parametrize(
    ("code", "exc_type"),
    [
        (3014, EnergySignatureError),
        (3010, EnergyTokenMissingError),
        (3114016, EnergyRegionError),
        (500, EnergyApiError),
        (14005, EnergyAuthError),
        (12001, EnergyAuthError),
        (9999, EnergyApiError),
    ],
)
def test_envelope_error_codes(code, exc_type) -> None:
    with pytest.raises(exc_type) as err:
        parse_envelope(200, _raw(_envelope(code)))

    assert err.value.code == code
    assert isinstance(err.value, EnergyCloudError)
    assert SERIAL not in str(err.value)  # errorMsg echoes the serial; never shown


def test_only_token_rejected_codes_are_auth_errors() -> None:
    for code in (3010, 3014, 3114016, 500):
        with pytest.raises(EnergyCloudError) as err:
            parse_envelope(200, _raw(_envelope(code)))
        assert not isinstance(err.value, AuthError), code
    with pytest.raises(AuthError):
        parse_envelope(200, _raw(_envelope(14005)))


def test_success_false_with_code_200_is_an_error() -> None:
    with pytest.raises(EnergyApiError) as err:
        parse_envelope(200, _raw(_envelope(200, success=False)))
    assert err.value.code == 200


def test_success_true_with_other_code_is_an_error() -> None:
    with pytest.raises(EnergyApiError):
        parse_envelope(200, _raw(_envelope(500, success=True)))


def test_numeric_string_error_code_is_accepted() -> None:
    payload = _envelope(data=None) | {"errorCode": "200"}
    assert parse_envelope(200, _raw(payload)).data is None
    with pytest.raises(EnergySignatureError):
        parse_envelope(200, _raw(_envelope(3014) | {"errorCode": "3014"}))


@pytest.mark.parametrize(
    "body",
    [
        b"<html>gateway</html>",
        b"\xff\xfe",
        b"[1, 2]",
        b'"text"',
        _raw({"success": True}),
        _raw({"success": "true", "errorCode": 200}),
        _raw({"success": True, "errorCode": True}),
        b"[" * 100_000,
    ],
)
def test_malformed_bodies_are_response_errors(body) -> None:
    with pytest.raises(EnergyResponseError):
        parse_envelope(200, body)


@pytest.mark.parametrize("status", [301, 302, 400, 403, 500, 502])
def test_non_2xx_status_is_a_response_error(status) -> None:
    with pytest.raises(EnergyResponseError) as err:
        parse_envelope(status, _raw(_envelope(data={})))
    assert err.value.http_status == status


def test_parse_envelope_caps_the_body_size() -> None:
    with pytest.raises(EnergyResponseError):
        parse_envelope(200, b" " * 11 + b"{}", max_bytes=10)


# ---------------------------------------------------------------------------
# Client: host fallback
# ---------------------------------------------------------------------------

async def test_us_uses_the_single_us_host() -> None:
    session = FakeSession({US_HOST: [_envelope(data={"a": 1})]})
    client = _client(session, REGION_US)

    assert await client.async_get_energy_latest(SERIAL) == {"a": 1}
    assert session.hosts_called() == [US_HOST]
    assert client.active_host == US_HOST
    assert client.hosts == (US_HOST,)


async def test_us_wrong_region_is_a_region_error_without_retry() -> None:
    session = FakeSession({US_HOST: [_envelope(3114016)]})
    client = _client(session, REGION_US)

    with pytest.raises(EnergyRegionError):
        await client.async_get_energy_latest(SERIAL)
    assert session.hosts_called() == [US_HOST]
    assert client.active_host is None


async def test_eu_tries_hosts_in_order_and_remembers_the_working_host() -> None:
    session = FakeSession({
        EU_HOST_1: [_envelope(3114016)],
        EU_HOST_2: [_envelope(data={"b": 2})],
    })
    client = _client(session, REGION_EU)

    assert await client.async_get_total_detail(SERIAL) == {"b": 2}
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2]
    assert client.active_host == EU_HOST_2

    assert await client.async_get_summary_detail(SERIAL) == {"b": 2}
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2, EU_HOST_2]


async def test_eu_first_host_success_stays_on_the_first_host() -> None:
    session = FakeSession({EU_HOST_1: [_envelope(data=None)], EU_HOST_2: [_envelope(data={})]})
    client = _client(session, REGION_EU)

    assert await client.async_get_start_date(SERIAL) is None
    assert await client.async_get_start_date(SERIAL) is None
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_1]
    assert client.active_host == EU_HOST_1


@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientConnectionError("down"),
        aiohttp.ServerDisconnectedError("closed"),
        TimeoutError("t"),
    ],
)
async def test_connection_errors_move_to_the_next_host(error) -> None:
    session = FakeSession({EU_HOST_1: [error], EU_HOST_2: [_envelope(data={"c": 3})]})
    client = _client(session, REGION_EU)

    assert await client.async_get_hour_info_list(SERIAL, DAY) == {"c": 3}
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2]
    assert client.active_host == EU_HOST_2


async def test_remembered_host_failure_falls_back_in_one_pass() -> None:
    session = FakeSession({
        EU_HOST_1: [_envelope(3114016), _envelope(data={"d": 4})],
        EU_HOST_2: [_envelope(data={"c": 3}), aiohttp.ClientConnectionError("down")],
    })
    client = _client(session, REGION_EU)
    await client.async_get_energy_latest(SERIAL)  # EU_HOST_2 is remembered

    assert await client.async_get_energy_latest(SERIAL) == {"d": 4}
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2, EU_HOST_2, EU_HOST_1]
    assert client.active_host == EU_HOST_1


async def test_all_hosts_wrong_region_is_a_region_error_with_no_loop() -> None:
    session = FakeSession({EU_HOST_1: [_envelope(3114016)], EU_HOST_2: [_envelope(3114016)]})
    client = _client(session, REGION_EU)

    with pytest.raises(EnergyRegionError) as err:
        await client.async_get_energy_latest(SERIAL)
    assert err.value.code == 3114016
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2]
    assert client.active_host is None


async def test_all_hosts_unreachable_is_a_transport_error_with_no_loop() -> None:
    session = FakeSession({
        EU_HOST_1: [aiohttp.ClientConnectionError("a")],
        EU_HOST_2: [TimeoutError("b")],
    })
    client = _client(session, REGION_EU)

    with pytest.raises(EnergyTransportError):
        await client.async_get_energy_latest(SERIAL)
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2]


async def test_mixed_region_and_transport_failure_is_a_transport_error() -> None:
    session = FakeSession({
        EU_HOST_1: [_envelope(3114016)],
        EU_HOST_2: [aiohttp.ClientConnectionError("b")],
    })
    with pytest.raises(EnergyTransportError):
        await _client(session, REGION_EU).async_get_energy_latest(SERIAL)


@pytest.mark.parametrize(
    ("first", "exc_type"),
    [
        (_envelope(3014), EnergySignatureError),
        (_envelope(3010), EnergyTokenMissingError),
        (_envelope(500), EnergyApiError),
        (_envelope(14005), EnergyAuthError),
        (FakeResponse(content=b"not json"), EnergyResponseError),
        (FakeResponse(_envelope(data={}), status=502), EnergyResponseError),
        (FakeResponse(_envelope(data={}), status=302), EnergyResponseError),
        (aiohttp.ClientError("r"), EnergyTransportError),
    ],
)
async def test_other_failures_do_not_fall_back(first, exc_type) -> None:
    session = FakeSession({EU_HOST_1: [first], EU_HOST_2: [_envelope(data={})]})
    client = _client(session, REGION_EU)

    with pytest.raises(exc_type):
        await client.async_get_energy_latest(SERIAL)
    assert session.hosts_called() == [EU_HOST_1]
    assert client.active_host is None


def test_unknown_region_is_rejected() -> None:
    with pytest.raises(ValueError):
        _client(FakeSession(), "cn")


async def test_async_fetch_explicit_host_does_not_mutate_active_host() -> None:
    session = FakeSession({
        EU_HOST_1: [_envelope(data={"host": 1})],
        EU_HOST_2: [_envelope(data={"host": 2})],
    })
    client = _client(session, REGION_EU)
    await client.async_get_energy_latest(SERIAL)
    assert client.active_host == EU_HOST_1

    resp = await client.async_fetch(EnergyQuery.energy_latest(SERIAL), host=EU_HOST_2)
    assert resp.data == {"host": 2}
    assert client.active_host == EU_HOST_1
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2]


async def test_async_fetch_rejects_unconfigured_host() -> None:
    client = _client(FakeSession(), REGION_EU)
    with pytest.raises(ValueError, match="not configured"):
        await client.async_fetch(EnergyQuery.energy_latest(SERIAL), host="https://evil.example")


async def test_async_fetch_explicit_host_does_not_fall_back_on_error() -> None:
    session = FakeSession({
        EU_HOST_1: [_envelope(3114016)],
        EU_HOST_2: [_envelope(data={"ok": True})],
    })
    client = _client(session, REGION_EU)
    with pytest.raises(EnergyRegionError):
        await client.async_fetch(EnergyQuery.energy_latest(SERIAL), host=EU_HOST_1)
    assert session.hosts_called() == [EU_HOST_1]
    assert client.active_host is None


# ---------------------------------------------------------------------------
# Client: token handling and auth
# ---------------------------------------------------------------------------

async def test_token_rejected_raises_the_integration_auth_error() -> None:
    session = FakeSession({US_HOST: [_envelope(12001)]})

    with pytest.raises(AuthError) as err:
        await _client(session, REGION_US).async_get_energy_latest(SERIAL)
    assert isinstance(err.value, EnergyAuthError)


@pytest.mark.parametrize("token", [None, ""])
async def test_empty_token_raises_auth_error_before_any_request(token) -> None:
    session = FakeSession({US_HOST: [_envelope(data={})]})

    with pytest.raises(EnergyAuthError):
        await _client(session, REGION_US, token=lambda: token).async_get_energy_latest(SERIAL)
    assert session.calls == []


async def test_token_provider_is_called_for_every_attempt() -> None:
    tokens = iter(["TOKEN-A", "TOKEN-B", "TOKEN-C"])
    session = FakeSession({
        EU_HOST_1: [_envelope(3114016)],
        EU_HOST_2: [_envelope(data={})],
    })
    client = _client(session, REGION_EU, token=lambda: next(tokens))

    await client.async_get_energy_latest(SERIAL)
    await client.async_get_energy_latest(SERIAL)

    sent = [kwargs["headers"]["accessToken"] for _url, kwargs in session.calls]
    assert sent == ["TOKEN-A", "TOKEN-B", "TOKEN-C"]


# ---------------------------------------------------------------------------
# Client: transport limits
# ---------------------------------------------------------------------------

async def test_custom_timeout_is_used() -> None:
    session = FakeSession({US_HOST: [_envelope(data={})]})
    await _client(session, REGION_US, timeout=7.5).async_get_energy_latest(SERIAL)

    assert session.calls[0][1]["timeout"].total == 7.5


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout_is_rejected(timeout) -> None:
    with pytest.raises(ValueError):
        _client(FakeSession(), REGION_US, timeout=timeout)


async def test_oversized_streamed_body_is_rejected_and_closed() -> None:
    big = FakeResponse(content=b" " * 5000 + _raw(_envelope(data={})), chunk_size=512)
    session = FakeSession({US_HOST: [big]})

    with pytest.raises(EnergyResponseError):
        await _client(session, REGION_US, max_response_bytes=4096).async_get_energy_latest(SERIAL)
    assert big.closed


async def test_oversized_content_length_is_rejected_before_reading() -> None:
    response = FakeResponse(_envelope(data={}), headers={"Content-Length": str(10**9)})
    response._iter_chunks = None  # type: ignore[assignment]  # must not be read
    session = FakeSession({US_HOST: [response]})

    with pytest.raises(EnergyResponseError):
        await _client(session, REGION_US).async_get_energy_latest(SERIAL)
    assert response.closed


def test_default_size_cap_is_five_mebibytes() -> None:
    assert energy_cloud.MAX_RESPONSE_BYTES == 5 * 1024 * 1024


def _broken_response(error: Exception) -> FakeResponse:
    class Broken(FakeResponse):
        async def _iter_chunks(self, _chunk_size: int = 1):
            yield b'{"success":'
            raise error

    return Broken(_envelope(data={}))


READ_FAILURES = [
    aiohttp.ClientPayloadError("cut"),
    aiohttp.ClientConnectionError("reset"),
    TimeoutError("slow"),
]


@pytest.mark.parametrize("error", READ_FAILURES)
async def test_read_failure_moves_to_the_next_host(error) -> None:
    response = _broken_response(error)
    session = FakeSession({EU_HOST_1: [response], EU_HOST_2: [_envelope(data={"e": 5})]})
    client = _client(session, REGION_EU)

    assert await client.async_get_energy_latest(SERIAL) == {"e": 5}
    assert session.hosts_called() == [EU_HOST_1, EU_HOST_2]
    assert client.active_host == EU_HOST_2
    assert response.closed


@pytest.mark.parametrize("error", READ_FAILURES)
async def test_read_failure_on_the_last_host_is_a_transport_error(error) -> None:
    response = _broken_response(error)
    session = FakeSession({US_HOST: [response]})

    with pytest.raises(EnergyTransportError):
        await _client(session, REGION_US).async_get_energy_latest(SERIAL)
    assert session.hosts_called() == [US_HOST]
    assert response.closed


async def test_non_retryable_client_error_during_read_does_not_fall_back() -> None:
    response = _broken_response(aiohttp.ClientError("decode"))
    session = FakeSession({EU_HOST_1: [response], EU_HOST_2: [_envelope(data={})]})

    with pytest.raises(EnergyTransportError):
        await _client(session, REGION_EU).async_get_energy_latest(SERIAL)
    assert session.hosts_called() == [EU_HOST_1]


async def test_successful_response_is_closed() -> None:
    session = FakeSession({US_HOST: [_envelope(data={})]})
    await _client(session, REGION_US).async_get_energy_latest(SERIAL)

    assert all(r.closed for r in session.responses)


async def test_typed_methods_send_the_expected_queries() -> None:
    session = FakeSession({US_HOST: [_envelope(data={})]})
    client = _client(session, REGION_US)

    await client.async_get_energy_latest(SERIAL)
    await client.async_get_total_detail(SERIAL)
    await client.async_get_summary_detail(SERIAL)
    await client.async_get_hour_info_list(SERIAL, DAY)
    await client.async_get_all_info_list(SERIAL, EnergyPeriod.DAY, START, DAY)
    await client.async_get_start_date(SERIAL)

    sent = [(url, kwargs["data"]) for url, kwargs in session.calls]
    expected = [
        (US_HOST + path, build_request(query)[1].encode("utf-8"))
        for query, path, _ in ENDPOINT_CASES
    ]
    assert sent == expected


# ---------------------------------------------------------------------------
# Thermal analysis fallback endpoint (#529)
# ---------------------------------------------------------------------------

THERMAL_HOST = "https://hbtapp-prod.midea.com"


def test_build_thermal_analysis_request_format_and_validation() -> None:
    from custom_components.iletcomfort.energy_cloud import (
        THERMAL_ANALYSIS_URLS,
        build_thermal_analysis_request,
    )

    assert THERMAL_ANALYSIS_URLS[REGION_EU] == f"{THERMAL_HOST}/thermal/analysis/result"
    assert REGION_US not in THERMAL_ANALYSIS_URLS

    body = build_thermal_analysis_request(SERIAL, DAY)
    assert json.loads(body) == {
        "sn": SERIAL,
        "reportTimeType": "DAY",
        "startTime": f"{DAY.isoformat()} 00:00:00",
        "endTime": f"{DAY.isoformat()} 23:59:59",
        "deviceNumber": 0,
    }
    with pytest.raises(ValueError):
        build_thermal_analysis_request("", DAY)
    with pytest.raises(ValueError):
        build_thermal_analysis_request(SERIAL, datetime(2026, 6, 15))  # type: ignore[arg-type]


async def test_async_get_thermal_analysis_eu_success_and_us_noop() -> None:
    payload = {"totalPowerReport": {"powerReportList": []}}
    eu_session = FakeSession({THERMAL_HOST: [FakeResponse(200, content=json.dumps(payload).encode())]})
    eu_client = _client(eu_session, REGION_EU)
    assert eu_client.supports_thermal_analysis is True

    result = await eu_client.async_get_thermal_analysis(SERIAL, DAY)

    assert result == payload
    assert len(eu_session.calls) == 1
    url, kwargs = eu_session.calls[0]
    assert url == f"{THERMAL_HOST}/thermal/analysis/result"
    assert kwargs["headers"] == {"Content-Type": "application/json"}
    assert "accessToken" not in kwargs["headers"]
    assert json.loads(kwargs["data"].decode("utf-8"))["reportTimeType"] == "DAY"

    us_session = FakeSession({})
    us_client = _client(us_session, REGION_US)
    assert us_client.supports_thermal_analysis is False
    assert await us_client.async_get_thermal_analysis(SERIAL, DAY) is None
    assert us_session.calls == []


async def test_async_get_thermal_analysis_errors_do_not_leak_secrets() -> None:
    for response in (
        FakeResponse(502, content=f"bad gateway {SERIAL}".encode()),
        FakeResponse(200, content=b"not json"),
        FakeResponse(200, content=b"[1, 2, 3]"),
        FakeResponse(200, content=b"x" * 2048, headers={"Content-Length": "2048"}),
    ):
        session = FakeSession({THERMAL_HOST: [response]})
        client = _client(session, REGION_EU, max_response_bytes=1024)
        with pytest.raises(EnergyResponseError) as exc_info:
            await client.async_get_thermal_analysis(SERIAL, DAY)
        assert SERIAL not in str(exc_info.value)

    net_session = FakeSession({THERMAL_HOST: [aiohttp.ClientConnectionError(SERIAL)]})
    with pytest.raises(EnergyTransportError) as net_exc:
        await _client(net_session, REGION_EU).async_get_thermal_analysis(SERIAL, DAY)
    assert SERIAL not in str(net_exc.value)


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

async def test_logs_and_errors_never_contain_secrets(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    cases: list[dict[str, list[Any]]] = [
        {EU_HOST_1: [_envelope(3114016)], EU_HOST_2: [_envelope(data={"v": ENERGY_VALUE})]},
        {EU_HOST_1: [_envelope(3014)], EU_HOST_2: [_envelope(data={})]},
        {EU_HOST_1: [_envelope(14005)], EU_HOST_2: [_envelope(data={})]},
        {EU_HOST_1: [_envelope(3114016)], EU_HOST_2: [_envelope(3114016)]},
        {EU_HOST_1: [aiohttp.ClientConnectionError(f"{SERIAL} {TOKEN}")],
         EU_HOST_2: [FakeResponse(content=f"bad {SERIAL}".encode())]},
        {EU_HOST_1: [aiohttp.ClientConnectionError(f"{SERIAL} {TOKEN}")],
         EU_HOST_2: [TimeoutError(f"{SERIAL} {TOKEN}")]},
        {EU_HOST_1: [aiohttp.ClientError(f"{SERIAL} {TOKEN}")],
         EU_HOST_2: [_envelope(data={})]},
        {EU_HOST_1: [_broken_response(aiohttp.ClientConnectionError(f"{SERIAL} {TOKEN}"))],
         EU_HOST_2: [_broken_response(aiohttp.ClientError(f"{SERIAL} {TOKEN}"))]},
    ]
    texts: list[str] = []
    signatures: list[str] = []
    for routes in cases:
        session = FakeSession(routes)
        try:
            await _client(session, REGION_EU).async_fetch(EnergyQuery.hour_info(SERIAL, DAY))
        except EnergyCloudError as err:
            texts.extend([str(err), repr(err), "".join(traceback.format_exception(err))])
        signatures.extend(kwargs["headers"]["sign"] for _u, kwargs in session.calls)

    texts.append(caplog.text)
    assert caplog.records  # the client logs something at DEBUG
    for text in texts:
        assert SERIAL not in text
        assert TOKEN not in text
        assert ENERGY_VALUE not in text
        for signature in signatures:
            assert signature not in text


# ---------------------------------------------------------------------------
# No Home Assistant
# ---------------------------------------------------------------------------

def test_module_imports_without_home_assistant() -> None:
    """Load energy_cloud.py through a stub package with ``homeassistant`` blocked.

    The run is in a subprocess: in this process the test plugin has already
    imported Home Assistant, and the package ``__init__.py`` imports it too.
    """
    script = textwrap.dedent(
        f"""
        import importlib, sys, types

        class Block:
            def find_spec(self, name, path=None, target=None):
                if name == "homeassistant" or name.startswith("homeassistant."):
                    raise ImportError("blocked: " + name)
                return None

        sys.meta_path.insert(0, Block())
        shim = types.ModuleType("_energy_shim")
        shim.__path__ = [{str(PACKAGE_DIR)!r}]
        shim.__package__ = "_energy_shim"
        sys.modules["_energy_shim"] = shim
        module = importlib.import_module("_energy_shim.energy_cloud")
        assert module.EnergyCloudClient
        loaded = sorted(n for n in sys.modules if n.split(".")[0] == "homeassistant")
        assert not loaded, loaded
        print("ok")
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
