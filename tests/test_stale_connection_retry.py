"""A read retries once on a stale keep-alive connection; a write never does (#306)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

from custom_components.iletcomfort.api import ILetComfortClient
from custom_components.iletcomfort.cloud import (
    DollinCloudClient,
    call_with_stale_retry,
)
from custom_components.iletcomfort.protocols.write import (
    FreshRead,
    WritePlan,
    async_run_write_plan,
)
from custom_components.iletcomfort.session import (
    AuthError,
    DollinSessionManager,
    MemoryTokenStore,
)

STALE = requests.ConnectionError(
    "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"
)


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None: ...

    def json(self) -> dict[str, Any]:
        return self._payload


def _client() -> ILetComfortClient:
    client = ILetComfortClient(api_base="https://us.dollin.net")
    client.access_token = "TOKEN"
    return client


def test_query_hex_command_retries_once_after_stale_connection(caplog):
    client = _client()
    post = MagicMock(side_effect=[STALE, _Resp({"code": 0, "data": "aa,bb"})])
    with (
        patch.object(client._session, "post", post),
        caplog.at_level(logging.DEBUG, logger="custom_components.iletcomfort.cloud"),
    ):
        assert client.query_hex_command("APPL1", "aa01") == "aa,bb"
    assert post.call_count == 2
    retry_lines = [r.getMessage() for r in caplog.records if "retry" in r.getMessage()]
    assert retry_lines == ["Stale connection on a read (ConnectionError), retrying once"]
    assert "TOKEN" not in caplog.text
    assert "APPL1" not in caplog.text


def test_query_hex_command_raises_after_second_stale_connection():
    client = _client()
    post = MagicMock(side_effect=[STALE, STALE])
    with (
        patch.object(client._session, "post", post),
        pytest.raises(requests.ConnectionError),
    ):
        client.query_hex_command("APPL1", "aa01")
    assert post.call_count == 2


def test_query_hex_command_does_not_retry_a_timeout():
    client = _client()
    post = MagicMock(side_effect=requests.ConnectTimeout("timed out"))
    with (
        patch.object(client._session, "post", post),
        pytest.raises(requests.Timeout),
    ):
        client.query_hex_command("APPL1", "aa01")
    assert post.call_count == 1


def test_send_hex_command_never_retries():
    client = _client()
    post = MagicMock(side_effect=[STALE, _Resp({"code": 0, "data": "aa"})])
    with (
        patch.object(client._session, "post", post),
        pytest.raises(requests.ConnectionError),
    ):
        client.send_hex_command("APPL1", "aa02")
    assert post.call_count == 1


async def test_status_and_sensor_queries_use_the_retrying_read():
    import aiohttp

    from custom_components.iletcomfort.protocols import ReadPlan

    client = _client()
    plan: ReadPlan[str] = ReadPlan(commands=("cmd",), decode=lambda replies: replies[0])
    stale_async = aiohttp.ServerDisconnectedError("closed")
    with patch.object(
        DollinCloudClient,
        "async_send_hex_command",
        new_callable=AsyncMock,
        side_effect=[stale_async, "x", stale_async, "y"],
    ) as send:
        assert await client.async_query_status("APPL1", plan) == "x"  # type: ignore[arg-type]
        assert await client.async_query_sensors("APPL1", plan) == "y"  # type: ignore[arg-type]
    assert send.call_count == 4


async def test_extended_subtype_query_uses_the_retrying_read():
    import aiohttp

    client = _client()
    body = bytes([0x0A]) + bytes(20)
    frame = "aa,1f,c3,00,00,00,00,00,00,03," + ",".join(f"{b:02x}" for b in body)
    stale_async = aiohttp.ServerDisconnectedError("closed")
    with patch.object(
        DollinCloudClient,
        "async_send_hex_command",
        new_callable=AsyncMock,
        side_effect=[stale_async, frame],
    ) as send:
        await client._async_query_c3_subtype(
            "APPL1", 0x0A, expected_types=(0x0A,), min_len=1, label="probe"
        )
    assert send.call_count == 2


def test_call_with_stale_retry_passes_other_errors_through():
    action = MagicMock(side_effect=requests.HTTPError("502"))
    with pytest.raises(requests.HTTPError):
        call_with_stale_retry(action)
    assert action.call_count == 1


async def test_write_plan_retries_the_fresh_read_but_not_the_set():
    import aiohttp

    from custom_components.iletcomfort.cloud import async_call_with_stale_retry

    stale_async = aiohttp.ServerDisconnectedError("closed")
    sent: list[str] = []

    async def send(command: str) -> str:
        sent.append(command)
        raise stale_async

    reads: list[str] = []

    async def read(command: str) -> str:
        reads.append(command)
        if len(reads) == 1:
            raise stale_async
        return "aa,23,c3,00,00,00,00,00,00,03,01,01,75"

    plan = WritePlan.read_modify_write(
        FreshRead(command="query", subtype=0x01, require_echo=False),
        encode=lambda body: "set",
        description="test",
    )
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await async_run_write_plan(
            plan, send, read=lambda c: async_call_with_stale_retry(lambda: read(c))
        )
    assert reads == ["query", "query"]
    assert sent == ["set"]


async def test_reauth_log_names_the_vendor_code(caplog):
    client = MagicMock(spec=DollinCloudClient)
    client.access_token = "old"

    async def _login(email: str, password: str) -> dict[str, str]:
        client.access_token = "new"
        return {"accessToken": "new"}

    client.async_login = AsyncMock(side_effect=_login)
    session = DollinSessionManager(
        client, email="u@example.com", password="pw", token_store=MemoryTokenStore("old")
    )
    action = AsyncMock(side_effect=[AuthError("rejected", code=14005), "ok"])
    with caplog.at_level(logging.INFO, logger="custom_components.iletcomfort.session"):
        await session.async_run_authenticated_coro(action, reason="poll")
    assert "Auth error during poll (code=14005), re-authenticating" in caplog.text
    assert "old" not in caplog.text and "new" not in caplog.text

    caplog.clear()
    action = AsyncMock(side_effect=[AuthError("no code"), "ok"])
    with caplog.at_level(logging.INFO, logger="custom_components.iletcomfort.session"):
        await session.async_run_authenticated_coro(action, reason="poll")
    assert "Auth error during poll, re-authenticating" in caplog.text


def test_v2_token_rejection_carries_the_code():
    client = _client()
    with (
        patch.object(client._session, "post", return_value=_Resp({"code": 14005})),
        pytest.raises(AuthError) as err,
    ):
        client.send_hex_command("APPL1", "aa")
    assert err.value.code == 14005


# --- Coordinator write transport (#306 review) -------------------------------

import aiohttp  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components.iletcomfort.const import REGION_US  # noqa: E402
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator  # noqa: E402
from custom_components.iletcomfort.protocols import get_adapter  # noqa: E402
from tests.test_coordinator import _entry  # noqa: E402

STATUS_REPLY = "aa,23,c3,00,00,00,00,00,00,03,01,01,75"
ASYNC_STALE = aiohttp.ServerDisconnectedError("Remote end closed connection")


def _coordinator(hass: HomeAssistant, sn8: str = "17100003"):
    entry = _entry(REGION_US)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": sn8}
    coord.async_request_refresh = AsyncMock()
    return coord, cls.return_value


async def test_rmw_plan_retries_the_fresh_read_and_sends_the_set_once(hass):
    coord, client = _coordinator(hass)
    plan = WritePlan.read_modify_write(
        FreshRead(command="QUERY", subtype=0x01, require_echo=False),
        encode=lambda body: "SET",
        description="rmw",
    )
    client.async_send_hex_command = AsyncMock(side_effect=[ASYNC_STALE, STATUS_REPLY, "ok"])
    await coord.async_execute_plan(plan)
    sent = [c.args[1] for c in client.async_send_hex_command.call_args_list]
    assert sent == ["QUERY", "QUERY", "SET"]


async def test_static_plan_warms_the_connection_with_a_retried_status_read(hass):
    coord, client = _coordinator(hass)
    warm_up = get_adapter("17100003").plan_status_read().commands[0]
    plan = WritePlan.static("SET", description="static")
    client.async_send_hex_command = AsyncMock(side_effect=[ASYNC_STALE, STATUS_REPLY, "ok"])
    await coord.async_execute_plan(plan)
    sent = [c.args[1] for c in client.async_send_hex_command.call_args_list]
    assert sent == [warm_up, warm_up, "SET"]


async def test_static_plan_fails_without_a_set_when_the_warm_up_read_fails(hass):
    coord, client = _coordinator(hass)
    plan = WritePlan.static("SET", description="static")
    client.async_send_hex_command = AsyncMock(side_effect=[ASYNC_STALE, ASYNC_STALE])
    with pytest.raises(HomeAssistantError, match="Heat pump command failed"):
        await coord.async_execute_plan(plan)
    sent = [c.args[1] for c in client.async_send_hex_command.call_args_list]
    assert "SET" not in sent
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize("static", [True, False])
async def test_a_set_that_raises_connection_error_is_not_retried(hass, static):
    coord, client = _coordinator(hass)
    if static:
        plan = WritePlan.static("SET", description="static")
    else:
        plan = WritePlan.read_modify_write(
            FreshRead(command="QUERY", subtype=0x01, require_echo=False),
            encode=lambda body: "SET",
            description="rmw",
        )
    client.async_send_hex_command = AsyncMock(side_effect=[STATUS_REPLY, ASYNC_STALE, "ok"])
    with pytest.raises(HomeAssistantError, match="Heat pump command failed"):
        await coord.async_execute_plan(plan)
    sent = [c.args[1] for c in client.async_send_hex_command.call_args_list]
    assert sent.count("SET") == 1


def test_list_appliances_retries_once_after_stale_connection():
    client = _client()
    post = MagicMock(side_effect=[STALE, _Resp({"code": 0, "data": [{"id": 1}]})])
    with patch.object(client._session, "post", post):
        assert client.list_appliances() == [{"id": 1}]
    assert post.call_count == 2
