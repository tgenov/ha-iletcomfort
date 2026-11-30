"""The latched counter source is kept in entry.data (#347, epic #343).

In HA-primary mode with MQTT push (combined mode, #314) a restart must not
pick the other source and lower a TOTAL_INCREASING counter. The latched
source is therefore stored per appliance in ``entry.data``
(``CONF_COUNTER_SOURCE``), like the KJRH-120L Zone 1 latch, and restored as
latched on the next setup. A dialect change, a change of the push option or
of the operation mode clears it. Phone app mode never stores it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort import _async_update_listener
from custom_components.iletcomfort.api import ApiError, ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_COUNTER_SOURCE,
    CONF_HA_PRIMARY_PUSH,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
    REGION_US,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.health import Latched
from custom_components.iletcomfort.protocols import HeatPumpState, get_adapter

ATW_SN8 = "171H120F"
APPLIANCE_CODE = "APPL1"
_CORPUS = {
    case["id"]: case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
}
NORDIS = "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132"
HYUNDAI = "atw_hyundai_25byte_e8_fault_push_issue129"
NORDIS_0x10_COUNTERS = (6463, 24312)
_TELEMETRY_0x02 = bytes([0x02, *range(1, 60)])  # not a placeholder: no 0x10 probe


def _frame(case_id: str, subtype: str) -> bytes:
    return bytes.fromhex(_CORPUS[case_id]["frames"][subtype].replace(",", ""))


_HYUNDAI_0x02 = _frame("atw_rotenso_25byte_issue124", "0x02")


def _energy(total_kwh: int, thermal_kwh: int) -> bytes:
    body = bytearray(_frame(HYUNDAI, "0x04"))
    body[2:6] = total_kwh.to_bytes(4, "big")
    body[6:10] = thermal_kwh.to_bytes(4, "big")
    return bytes(body)


def _record(source: str, final: bool, dialect: str = "atw") -> dict[str, Any]:
    return {"source": source, "final": final, "dialect": dialect}


def _coordinator(
    hass: HomeAssistant,
    case_id: str,
    *,
    mode: str = OPERATION_MODE_HA_PRIMARY,
    push: bool = True,
    stored: dict[str, Any] | None = None,
    sn8: str | None = ATW_SN8,
    uid: str = "",
) -> tuple[ILetComfortCoordinator, MagicMock, MockConfigEntry]:
    data: dict[str, Any] = {
        CONF_EMAIL: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_APPLIANCE_CODE: APPLIANCE_CODE,
        CONF_REGION: REGION_US,
    }
    if stored is not None:
        data[CONF_COUNTER_SOURCE] = stored
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:{APPLIANCE_CODE}:{case_id}:{mode}:{push}:{uid}",
        data=data,
        options={CONF_OPERATION_MODE: mode, CONF_HA_PRIMARY_PUSH: push},
        version=2,
    )
    entry.add_to_hass(hass)
    meta = {"applianceCode": APPLIANCE_CODE, "sn8": sn8}
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = dict(meta) if sn8 is not None else None
    client = cls.return_value
    client.list_appliances.return_value = [dict(meta)] if sn8 is not None else []
    client.query_status.return_value = get_adapter(ATW_SN8).decode_status(
        ITSStatus(raw_body=_frame(case_id, "0x01"))
    )
    if case_id == HYUNDAI:
        client.query_sensors.return_value = ITSSensors(raw_body=_HYUNDAI_0x02)
        client.query_atw_unit_params.side_effect = ApiError("code=1214 System error")
    else:
        client.query_sensors.return_value = ITSSensors(raw_body=_frame(case_id, "0x02"))
        client.query_atw_unit_params.return_value = _frame(case_id, "0x10")
        client.query_atw_hmi_params.return_value = _frame(case_id, "0x0a")
    client.query_atw_silent.return_value = b""
    client.query_atw_eco.return_value = b""
    return coordinator, client, entry


async def _refresh(coordinator: ILetComfortCoordinator) -> HeatPumpState:
    with (
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch.object(coordinator, "schedule_push_sync"),
    ):
        state = await coordinator._async_update_data()
    coordinator.async_set_updated_data(state)
    return state


def _counters(state: HeatPumpState) -> tuple[float | None, float | None]:
    return state.status.total_kwh, state.status.total_thermal_kwh


async def test_a_latched_source_is_stored_in_entry_data(hass: HomeAssistant) -> None:
    """#129: a rejected 0x10 latches a final "push" on the first poll."""
    coordinator, _, entry = _coordinator(hass, HYUNDAI)
    await _refresh(coordinator)

    assert entry.data[CONF_COUNTER_SOURCE] == _record("push", True)


async def test_a_push_latched_by_a_live_0x04_is_stored(hass: HomeAssistant) -> None:
    coordinator, client, entry = _coordinator(hass, NORDIS)
    client.query_sensors.return_value = ITSSensors(raw_body=_TELEMETRY_0x02)
    await _refresh(coordinator)
    assert CONF_COUNTER_SOURCE not in entry.data  # "push" waits for a live frame

    coordinator._apply_push_energy(_energy(7000, 30000))

    assert entry.data[CONF_COUNTER_SOURCE] == _record("push", False)


async def test_a_confirmed_0x10_is_stored_as_poll(hass: HomeAssistant) -> None:
    coordinator, _, entry = _coordinator(hass, NORDIS)
    await _refresh(coordinator)

    assert entry.data[CONF_COUNTER_SOURCE] == _record("poll", True)


async def test_a_restart_keeps_the_stored_push_source(hass: HomeAssistant) -> None:
    """The stored "push" stays when 0x10 answers after the restart: no switch."""
    coordinator, _, entry = _coordinator(hass, NORDIS, stored=_record("push", False))
    seen = [_counters(await _refresh(coordinator))]
    coordinator._apply_push_energy(_energy(7000, 30000))
    seen.append(_counters(coordinator.data))
    seen.append(_counters(await _refresh(coordinator)))

    assert coordinator.health_machine.counter_source_state == Latched(
        source="push", final=False, live_seen=True
    )
    # The confirmed 0x10 counters are never published.
    assert seen == [(None, None), (7000, 30000), (7000, 30000)]
    assert entry.data[CONF_COUNTER_SOURCE] == _record("push", False)


async def test_a_restart_keeps_the_stored_poll_source(hass: HomeAssistant) -> None:
    """The stored "poll" stays when 0x10 is not asked after the restart."""
    coordinator, client, _ = _coordinator(hass, NORDIS, stored=_record("poll", True))
    client.query_sensors.return_value = ITSSensors(raw_body=_TELEMETRY_0x02)
    await _refresh(coordinator)
    coordinator._apply_push_energy(_energy(7000, 30000))

    assert coordinator.health_machine.counter_source_state == Latched(
        source="poll", final=True, live_seen=True
    )
    assert _counters(coordinator.data) == (None, None)  # never the 0x04 counters


async def test_a_dialect_change_clears_the_stored_source(hass: HomeAssistant) -> None:
    coordinator, _, entry = _coordinator(
        hass, HYUNDAI, stored=_record("push", True), sn8="ZZZZZZZZ"
    )
    await _refresh(coordinator)

    assert CONF_COUNTER_SOURCE not in entry.data
    assert not isinstance(coordinator.health_machine.counter_source_state, Latched)


async def test_an_unknown_model_code_keeps_the_stored_source(hass: HomeAssistant) -> None:
    """Metadata not there yet (STANDARD default): no proof of a dialect change."""
    coordinator, _, entry = _coordinator(
        hass, HYUNDAI, stored=_record("push", True), sn8=None
    )
    await _refresh(coordinator)

    assert entry.data[CONF_COUNTER_SOURCE] == _record("push", True)


async def test_a_stored_source_is_restored_when_the_model_code_arrives_late(
    hass: HomeAssistant,
) -> None:
    coordinator, client, entry = _coordinator(
        hass, NORDIS, stored=_record("push", False), sn8=None
    )
    await _refresh(coordinator)
    meta = {"applianceCode": APPLIANCE_CODE, "sn8": ATW_SN8}
    client.list_appliances.return_value = [meta]
    await _refresh(coordinator)

    assert coordinator.health_machine.counter_source_state == Latched(
        source="push", final=False
    )
    assert entry.data[CONF_COUNTER_SOURCE] == _record("push", False)


async def test_turning_the_push_option_off_clears_the_stored_source(
    hass: HomeAssistant,
) -> None:
    _, _, entry = _coordinator(hass, HYUNDAI, push=False, stored=_record("push", True))

    assert CONF_COUNTER_SOURCE not in entry.data


async def test_phone_app_mode_clears_and_never_stores_a_source(hass: HomeAssistant) -> None:
    coordinator, _, entry = _coordinator(
        hass, HYUNDAI, mode=OPERATION_MODE_PHONE_APP, stored=_record("push", True)
    )
    assert CONF_COUNTER_SOURCE not in entry.data

    await _refresh(coordinator)
    coordinator._apply_push_energy(_energy(7000, 30000))

    assert CONF_COUNTER_SOURCE not in entry.data


async def test_plain_ha_primary_never_stores_a_source(hass: HomeAssistant) -> None:
    coordinator, _, entry = _coordinator(hass, HYUNDAI, push=False)
    await _refresh(coordinator)

    assert CONF_COUNTER_SOURCE not in entry.data


async def test_a_stored_record_that_is_not_valid_is_cleared(hass: HomeAssistant) -> None:
    coordinator, _, entry = _coordinator(
        hass, NORDIS, stored={"source": "undecided", "final": True, "dialect": "atw"}
    )
    await _refresh(coordinator)

    # Not restored: the confirmed 0x10 latches and replaces the bad record.
    assert entry.data[CONF_COUNTER_SOURCE] == _record("poll", True)


async def test_storing_the_source_does_not_reload_the_entry(hass: HomeAssistant) -> None:
    coordinator, _, entry = _coordinator(hass, HYUNDAI)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    with patch.object(hass.config_entries, "async_reload") as reload:
        await _refresh(coordinator)
        await hass.async_block_till_done()

    assert entry.data[CONF_COUNTER_SOURCE] == _record("push", True)
    reload.assert_not_called()
