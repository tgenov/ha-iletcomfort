"""Tests for typed semantic command intents and coordinator dispatch (#113)."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import (
    MODE_COOL,
    ITSSensors,
    build_c3_query,
)
from custom_components.iletcomfort.commands import (
    SetDhwTargetCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetSilentModeCommand,
    SetTargetTemperatureCommand,
    SetZoneCurveCommand,
    SetZonePowerCommand,
    SetZoneRunModeCommand,
)
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_REGION,
    DOMAIN,
    REGION_EU,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.protocols import get_adapter
from custom_components.iletcomfort.protocols.atw import decode_atw_status
from custom_components.iletcomfort.protocols.kjrh120l import decode_kjrh120l_status
from custom_components.iletcomfort.protocols.profile import ATW_SN8, KJRH120L_SN8
from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A
from tests.snapshot_helpers import make_state
from tests.test_api import ISSUE_11_STATUS_BODY
from tests.test_c3_basic import (
    KAISAI_DUAL_ZONE,
)

Q01 = build_c3_query(0x01)
Q05 = build_c3_query(0x05)
Q07 = build_c3_query(0x07)


def _reply(body: bytes) -> str:
    return (bytes([0xAA, 0x00, 0xC3, 0, 0, 0, 0, 0, 0, 0x03]) + body + b"\x00").hex()


ISSUE_11_REPLY = _reply(ISSUE_11_STATUS_BODY)


def _make_coordinator(
    hass: HomeAssistant,
    *,
    sn8: str | None = None,
    c3_basic_control: bool = False,
) -> ILetComfortCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "u@example.com",
            CONF_PASSWORD: "p",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_EU,
        },
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient"):
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": sn8} if sn8 else None
    coord._c3_basic_control = c3_basic_control
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    return coord


def test_command_validation_rejects_invalid_and_contradictory_intents() -> None:
    with pytest.raises(ValueError, match="HVAC mode"):
        SetHvacModeCommand("auto")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="finite"):
        SetTargetTemperatureCommand(math.nan)
    with pytest.raises(ValueError, match="finite"):
        SetDhwTargetCommand(math.inf)
    with pytest.raises(ValueError, match="finite"):
        SetTargetTemperatureCommand(True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="either level or enabled"):
        SetSilentModeCommand()
    with pytest.raises(ValueError, match="both level and enabled"):
        SetSilentModeCommand(level=1, enabled=True)
    with pytest.raises(ValueError, match="Silent level"):
        SetSilentModeCommand(level=3)
    with pytest.raises(ValueError, match="Silent level"):
        SetSilentModeCommand(level=True)
    with pytest.raises(ValueError, match="Silent level"):
        SetSilentModeCommand(level=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Silent enabled"):
        SetSilentModeCommand(enabled="off")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Zone must be 1 or 2"):
        SetZonePowerCommand(zone=3, on=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Zone must be 1 or 2"):
        SetZonePowerCommand(zone=1.0, on=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Zone must be 1 or 2"):
        SetZonePowerCommand(zone=True, on=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Zone must be 1 or 2"):
        SetZoneCurveCommand(zone=0, enabled=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Zone 1"):
        SetZoneRunModeCommand(zone=2, mode="heat")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Zone run mode"):
        SetZoneRunModeCommand(zone=1, mode="dry")  # type: ignore[arg-type]


class _Transport:
    """Fake cloud transport: records every hex command, answers fresh reads."""

    def __init__(self, replies: dict[str, str] | None = None) -> None:
        self.replies = replies or {}
        self.sent: list[str] = []

    async def __call__(self, _appliance_code: str, command_hex: str) -> str:
        self.sent.append(command_hex)
        return self.replies.get(command_hex, "ack")

    def pop(self) -> list[str]:
        sent, self.sent = self.sent, []
        return sent


def _wire(coord: ILetComfortCoordinator, replies: dict[str, str] | None = None) -> _Transport:
    transport = _Transport(replies)
    coord.client.async_send_hex_command = transport  # type: ignore[method-assign]
    return transport


async def test_async_send_command_wires_standard_last_on_state(
    hass: HomeAssistant,
) -> None:
    """Coordinator forwards _last_on_state into WriteContext for STANDARD power-on."""
    coord = _make_coordinator(hass)
    transport = _wire(coord, {Q01: ISSUE_11_REPLY})

    coord._last_on_state = (MODE_COOL, 22)
    await coord.async_send_command(SetPowerCommand(on=True))
    sent = transport.pop()
    assert len(sent) == 2 and sent[0] == Q01
    frame = bytes.fromhex(sent[1])
    assert (frame[12], frame[13] - 35) == (MODE_COOL, 22)


async def test_async_send_command_wires_atw_c3_basic_opt_in(
    hass: HomeAssistant,
) -> None:
    """Coordinator forwards c3_basic_control and wraps WriteRefused as HomeAssistantError."""
    coord = _make_coordinator(hass, sn8=ATW_SN8, c3_basic_control=True)
    coord.data = make_state(decode_atw_status(KAISAI_DUAL_ZONE), ITSSensors(), sn8=coord.sn8)
    transport = _wire(coord, {Q01: _reply(KAISAI_DUAL_ZONE)})

    await coord.async_send_command(SetHvacModeCommand("heat"))
    sent = transport.pop()
    assert len(sent) == 2 and sent[0] == Q01
    assert bytes.fromhex(sent[1])[11:18] == bytes.fromhex("070323192c3003")

    # Cool mode switches mode byte 0x03 -> 0x02 and clamps Zone 1/2 targets into cool range.
    await coord.async_send_command(SetHvacModeCommand("cool"))
    sent = transport.pop()
    assert len(sent) == 2 and sent[0] == Q01
    cool_frame = bytes.fromhex(sent[1])
    assert cool_frame[12] == 0x02
    assert cool_frame[13] == 25  # Zone 1 clamped 35 -> 25 °C (cool max)
    assert cool_frame[14] == 25  # Zone 2 stays 25 °C (within 5-25 °C)

    # Cool mode on a unit without cap_cool raises HomeAssistantError without sending a SET.
    no_cool = bytearray(KAISAI_DUAL_ZONE)
    no_cool[2] &= ~0x02
    no_cool_transport = _wire(coord, {Q01: _reply(bytes(no_cool))})
    with pytest.raises(HomeAssistantError, match="Cool mode is not supported"):
        await coord.async_send_command(SetHvacModeCommand("cool"))
    assert no_cool_transport.pop() == [Q01]


async def test_async_send_command_atw_without_opt_in_sends_nothing(
    hass: HomeAssistant,
) -> None:
    coord = _make_coordinator(hass, sn8=ATW_SN8, c3_basic_control=False)
    coord.data = make_state(decode_atw_status(KAISAI_DUAL_ZONE), ITSSensors(), sn8=coord.sn8)
    transport = _wire(coord)

    with pytest.raises(HomeAssistantError, match="C3 basic control is not enabled"):
        await coord.async_send_command(SetDhwTargetCommand(50.0))
    with pytest.raises(HomeAssistantError, match="Heat pump command failed.*171H120F"):
        await coord.async_send_command(SetTargetTemperatureCommand(30.0))
    assert transport.sent == []
    coord.async_request_refresh.assert_not_awaited()  # type: ignore[attr-defined]


async def test_async_send_command_wires_kjrh120l_warm_up_and_status_context(
    hass: HomeAssistant,
) -> None:
    """Static KJRH-120L plans send one warm-up read (#306) and use coordinator status."""
    coord = _make_coordinator(hass, sn8=KJRH120L_SN8)
    coord.data = make_state(decode_kjrh120l_status(KJRH120L_SNAPSHOT_A), ITSSensors(), sn8=coord.sn8)
    transport = _wire(coord)

    await coord.async_send_command(SetZoneRunModeCommand(zone=1, mode="cool"))

    warm = get_adapter(KJRH120L_SN8).plan_status_read().commands[0]
    assert transport.sent == [warm, "00030102ff00040119ff"]
