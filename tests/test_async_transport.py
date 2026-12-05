"""Tests for native async aiohttp websession transport (Platinum IQS)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest

from custom_components.iletcomfort.api import ILetComfortClient
from custom_components.iletcomfort.cloud import ApiError, DollinCloudClient
from custom_components.iletcomfort.const import REGION_EU
from custom_components.iletcomfort.energy_cloud import (
    EnergyCloudClient,
    EnergyQuery,
)
from custom_components.iletcomfort.session import (
    AuthError,
    DollinSessionManager,
    MemoryTokenStore,
)


class _FakeAiohttpContent:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, _size: int):
        if self._body:
            yield self._body


class _FakeAiohttpResponse:
    def __init__(
        self,
        payload: dict[str, Any] | bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        if isinstance(payload, bytes):
            self._body = payload
            self._json = None
        else:
            self._json = payload
            self._body = json.dumps(payload).encode("utf-8")
        self.content = _FakeAiohttpContent(self._body)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=self.status,
            )

    async def json(self, **_kwargs: Any) -> Any:
        if self._json is not None:
            return self._json
        return json.loads(self._body.decode("utf-8"))

    async def __aenter__(self) -> _FakeAiohttpResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeWebSession:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeAiohttpResponse:
        self.calls.append({"url": url, **kwargs})
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


async def test_dollin_client_with_websession_creates_no_requests_session() -> None:
    """Injecting aiohttp.ClientSession avoids instantiating requests.Session."""
    ws = _FakeWebSession([
        _FakeAiohttpResponse({"code": 0, "data": {"accessToken": "tok-async"}}),
        _FakeAiohttpResponse({"code": 0, "data": [{"applianceCode": "APPL1"}]}),
    ])
    client = ILetComfortClient(
        api_base="https://eu.dollin.net",
        websession=ws,  # type: ignore[arg-type]
    )
    assert client.uses_async_transport is True
    assert client._session is None

    session = DollinSessionManager(
        client,
        email="user@example.com",
        password="secret",
        token_store=MemoryTokenStore(),
    )
    login_data = await session.async_login()
    assert login_data["accessToken"] == "tok-async"
    assert client.access_token == "tok-async"

    appliances = await session.async_discover_appliances()
    assert appliances == [{"applianceCode": "APPL1"}]
    assert client._session is None
    assert len(ws.calls) == 2


async def test_dollin_client_async_query_retries_once_on_stale_connection() -> None:
    """Read-only async_query_hex_command retries once on ServerDisconnectedError."""
    ws = _FakeWebSession([
        aiohttp.ServerDisconnectedError("stale keep-alive"),
        _FakeAiohttpResponse({"code": 0, "data": "aa0bc300000000000003012e"}),
    ])
    client = DollinCloudClient(
        api_base="https://eu.dollin.net",
        access_token="tok",
        websession=ws,  # type: ignore[arg-type]
    )
    reply = await client.async_query_hex_command("APPL1", "aa0bc3")
    assert reply == "aa0bc300000000000003012e"
    assert len(ws.calls) == 2


async def test_dollin_client_async_send_never_retries() -> None:
    """Write async_send_hex_command never retries on disconnect."""
    ws = _FakeWebSession([
        aiohttp.ServerDisconnectedError("stale"),
    ])
    client = DollinCloudClient(
        api_base="https://eu.dollin.net",
        access_token="tok",
        websession=ws,  # type: ignore[arg-type]
    )
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await client.async_send_hex_command("APPL1", "aa0bc3")
    assert len(ws.calls) == 1


async def test_dollin_client_async_v2_raises_auth_error_on_14005() -> None:
    ws = _FakeWebSession([
        _FakeAiohttpResponse({"code": 14005, "msg": "token expired"}),
    ])
    client = DollinCloudClient(
        api_base="https://eu.dollin.net",
        access_token="tok",
        websession=ws,  # type: ignore[arg-type]
    )
    with pytest.raises(AuthError) as exc_info:
        await client.async_list_appliances()
    assert exc_info.value.code == 14005


async def test_dollin_client_async_api_error_on_nonzero_code() -> None:
    ws = _FakeWebSession([
        _FakeAiohttpResponse({"code": 1214, "msg": "System error"}),
    ])
    client = DollinCloudClient(
        api_base="https://eu.dollin.net",
        access_token="tok",
        websession=ws,  # type: ignore[arg-type]
    )
    with pytest.raises(ApiError, match="1214"):
        await client.async_send_hex_command("APPL1", "aa0bc3")


async def test_energy_cloud_async_fetch_uses_websession_and_host_fallback() -> None:
    """EnergyCloudClient.async_fetch uses injected websession and falls back on region mismatch."""
    ws = _FakeWebSession([
        _FakeAiohttpResponse({"success": False, "errorCode": 3114016}),
        _FakeAiohttpResponse({"success": True, "errorCode": 200, "data": {"ok": True}}),
    ])
    client = EnergyCloudClient(
        None,
        REGION_EU,
        token_provider=lambda: "tok",
        websession=ws,  # type: ignore[arg-type]
    )
    assert client.uses_async_transport is True
    assert client._session is None

    resp = await client.async_fetch(EnergyQuery.energy_latest("SN1234567890"))
    assert resp.data == {"ok": True}
    assert client.active_host == "https://hbtapp-prod.mideaibp.com"
    assert client._session is None
    assert len(ws.calls) == 2
