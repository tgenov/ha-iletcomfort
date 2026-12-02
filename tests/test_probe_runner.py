"""OptionalProbeRunner: the optional subtype probes of one poll (#348).

Pure: no Home Assistant. The client is a fake with the method names the
dialect's probes name, and blocking calls run inline.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from custom_components.iletcomfort.api import ApiError, AuthError, ITSStatus
from custom_components.iletcomfort.capabilities import DeviceCapabilities
from custom_components.iletcomfort.probe_runner import OptionalProbeRunner, ProbeRound
from custom_components.iletcomfort.protocols import ProbeOutcome, get_adapter
from custom_components.iletcomfort.protocols.atw import mask_atw_unit_params_serial

ATW_SN8 = "171H120F"
NORDIS = "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132"
_CORPUS = {
    case["id"]: case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
}


def _frame(subtype: str) -> bytes:
    return bytes.fromhex(_CORPUS[NORDIS]["frames"][subtype].replace(",", ""))


class _Client:
    """Fake client: each fetcher returns its reply or raises it."""

    def __init__(self, **replies: Any) -> None:
        self.replies = replies
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("query_"):
            raise AttributeError(name)

        def fetch(_code: str) -> bytes:
            self.calls.append(name)
            reply = self.replies[name]
            if isinstance(reply, BaseException):
                raise reply
            return reply  # type: ignore[no-any-return]

        return fetch


async def _inline(func: Any, *args: Any) -> Any:
    return func(*args)


def _runner() -> tuple[OptionalProbeRunner, DeviceCapabilities]:
    capabilities = DeviceCapabilities()
    return OptionalProbeRunner(capabilities, run_blocking=_inline), capabilities


def _status() -> ITSStatus:
    return get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=_frame("0x01")))


def _ok_client() -> _Client:
    return _Client(
        query_atw_unit_params=_frame("0x10"),
        query_atw_hmi_params=_frame("0x0a"),
        query_atw_silent=b"",
        query_atw_eco=b"",
    )


async def _run(
    runner: OptionalProbeRunner,
    client: _Client,
    *,
    template: bool,
    regular_polling: bool = True,
) -> ProbeRound:
    frames = {0x01: _frame("0x01")}
    if template:
        frames[0x02] = _frame("0x02")
    return await runner.async_run(
        get_adapter(ATW_SN8),
        _status(),
        frames,
        client=client,
        appliance_code="APPL1",
        regular_polling=regular_polling,
        zone1_latched=False,
    )


async def test_a_confirmed_probe_is_stored_masked_and_reported() -> None:
    runner, capabilities = _runner()
    client = _ok_client()
    round_ = await _run(runner, client, template=True)

    assert client.calls[:2] == ["query_atw_unit_params", "query_atw_hmi_params"]
    assert round_.raw_frames[0x10] == mask_atw_unit_params_serial(_frame("0x10"))
    assert runner.last_frames[0x10] == round_.raw_frames[0x10]
    assert round_.reused == frozenset()
    assert round_.outcomes[0x10] == ProbeOutcome(supported=True, requested=True)
    # An empty 0x05/0x07 reply before any valid one disables the probe.
    assert round_.outcomes[0x05] == ProbeOutcome(supported=False, requested=True)
    assert capabilities.probe("atw_unit_params").supported is True
    assert set(round_.outcomes) == {0x10, 0x0A, 0x05, 0x07}


async def test_a_confirmed_probe_not_asked_is_reused_in_ha_primary_mode_only() -> None:
    runner, _ = _runner()
    client = _ok_client()
    await _run(runner, client, template=True)
    client.calls.clear()

    reused = await _run(runner, client, template=False)
    assert client.calls == []  # 0x05/0x07 are disabled, 0x10 is not asked
    assert reused.reused == frozenset({0x10, 0x0A})
    assert list(reused.raw_frames) == [0x01, 0x10, 0x0A]
    assert reused.outcomes[0x10] == ProbeOutcome(supported=True, requested=False)

    phone_app = await _run(runner, client, template=False, regular_polling=False)
    assert phone_app.reused == frozenset()
    assert 0x10 not in phone_app.raw_frames


async def test_a_first_api_error_disables_and_a_later_one_falls_back() -> None:
    runner, capabilities = _runner()
    rejected = _ok_client()
    rejected.replies["query_atw_unit_params"] = ApiError("code=1214")
    round_ = await _run(runner, rejected, template=True)
    assert capabilities.probe("atw_unit_params").supported is False
    assert 0x10 not in round_.raw_frames
    assert "query_atw_hmi_params" not in rejected.calls  # requires 0x10

    runner, capabilities = _runner()
    client = _ok_client()
    first = await _run(runner, client, template=True)
    client.replies["query_atw_unit_params"] = ApiError("blip")
    second = await _run(runner, client, template=True)
    assert capabilities.probe("atw_unit_params").supported is True
    assert second.raw_frames[0x10] == first.raw_frames[0x10]
    assert second.reused == frozenset()


async def test_auth_errors_propagate_and_reset_forgets_everything() -> None:
    runner, capabilities = _runner()
    client = _ok_client()
    await _run(runner, client, template=True)
    runner.reset()
    assert runner.last_frames == {}
    assert capabilities.probe("atw_unit_params").supported is None

    client.replies["query_atw_unit_params"] = AuthError("token")
    with pytest.raises(AuthError):
        await _run(runner, client, template=True)


async def test_a_dialect_without_probes_gives_an_empty_round() -> None:
    runner, _ = _runner()
    client = _ok_client()
    round_ = await runner.async_run(
        get_adapter(None),
        ITSStatus(raw_body=b"\x01"),
        {0x01: b"\x01"},
        client=client,
        appliance_code="APPL1",
        regular_polling=True,
        zone1_latched=False,
    )
    assert client.calls == []
    assert round_ == ProbeRound(raw_frames={0x01: b"\x01"}, outcomes={}, reused=frozenset())
