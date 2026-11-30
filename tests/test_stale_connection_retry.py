"""A read retries once on a stale keep-alive connection; a write never does (#306)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock, patch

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
    run_write_plan,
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


def test_status_and_sensor_queries_use_the_retrying_read():
    client = _client()
    with patch.object(
        DollinCloudClient, "send_hex_command", side_effect=[STALE, "x", STALE, "y"]
    ) as send, patch(
        "custom_components.iletcomfort.protocols.run_read_plan",
        side_effect=lambda plan, fn: fn("cmd"),
    ):
        assert client.query_status("APPL1") == "x"
        assert client.query_sensors("APPL1") == "y"
    assert send.call_count == 4


def test_extended_subtype_query_uses_the_retrying_read():
    client = _client()
    body = bytes([0x0A]) + bytes(20)
    frame = "aa,1f,c3,00,00,00,00,00,00,03," + ",".join(f"{b:02x}" for b in body)
    with patch.object(
        DollinCloudClient, "send_hex_command", side_effect=[STALE, frame]
    ) as send:
        client._query_c3_subtype(
            "APPL1", 0x0A, expected_types=(0x0A,), min_len=1, label="probe"
        )
    assert send.call_count == 2


def test_call_with_stale_retry_passes_other_errors_through():
    action = MagicMock(side_effect=requests.HTTPError("502"))
    with pytest.raises(requests.HTTPError):
        call_with_stale_retry(action)
    assert action.call_count == 1


def test_write_plan_retries_the_fresh_read_but_not_the_set():
    sent: list[str] = []

    def send(command: str) -> str:
        sent.append(command)
        raise STALE

    reads: list[str] = []

    def read(command: str) -> str:
        reads.append(command)
        if len(reads) == 1:
            raise STALE
        return "aa,23,c3,00,00,00,00,00,00,03,01,01,75"

    plan = WritePlan.read_modify_write(
        FreshRead(command="query", subtype=0x01, require_echo=False),
        encode=lambda body: "set",
        description="test",
    )
    with pytest.raises(requests.ConnectionError):
        run_write_plan(plan, send, read=lambda c: call_with_stale_retry(lambda: read(c)))
    assert reads == ["query", "query"]
    assert sent == ["set"]


async def test_reauth_log_names_the_vendor_code(caplog):
    client = MagicMock(spec=DollinCloudClient)
    client.access_token = "old"

    def _login(email: str, password: str) -> dict[str, str]:
        client.access_token = "new"
        return {"accessToken": "new"}

    client.login.side_effect = _login
    session = DollinSessionManager(
        client, email="u@example.com", password="pw", token_store=MemoryTokenStore("old")
    )
    action = MagicMock(side_effect=[AuthError("rejected", code=14005), "ok"])
    with caplog.at_level(logging.INFO, logger="custom_components.iletcomfort.session"):
        await session.async_run_authenticated(action, reason="poll")
    assert "Auth error during poll (code=14005), re-authenticating" in caplog.text
    assert "old" not in caplog.text and "new" not in caplog.text

    caplog.clear()
    action = MagicMock(side_effect=[AuthError("no code"), "ok"])
    with caplog.at_level(logging.INFO, logger="custom_components.iletcomfort.session"):
        await session.async_run_authenticated(action, reason="poll")
    assert "Auth error during poll, re-authenticating" in caplog.text


def test_v2_token_rejection_carries_the_code():
    client = _client()
    with (
        patch.object(client._session, "post", return_value=_Resp({"code": 14005})),
        pytest.raises(AuthError) as err,
    ):
        client.send_hex_command("APPL1", "aa")
    assert err.value.code == 14005
