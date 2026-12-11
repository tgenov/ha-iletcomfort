"""Poll/push merge state in diagnostics (#345, epic #343).

The diagnostics ``coordinator.merge`` block explains combined-mode behaviour
(HA-primary mode with MQTT push, #314/#315) for a hardware test such as #129:
the energy counter source, its latch and the decision counters, the reused
optional subtypes, the 0x04 flags state after an outage, and the push link
state. It holds no identifier.

The scenarios run through the real coordinator poll and push paths with real
``171H120F`` corpus frames, so the redaction assert also covers the
production 0x10 serial masking.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.iletcomfort.api import ApiError, ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_HA_PRIMARY_PUSH,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
    REGION_US,
)
from custom_components.iletcomfort.coordinator import (
    PUSH_OUTAGE_GRACE_SECONDS,
    ILetComfortCoordinator,
)
from custom_components.iletcomfort.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.iletcomfort.health import (
    AcquisitionHealthStateMachine,
    MergeSnapshot,
)
from custom_components.iletcomfort.protocols import ProbeOutcome, get_adapter
from custom_components.iletcomfort.protocols.atw import mask_atw_unit_params_serial
from tests.probe_helpers import bind_optional_probes
from tests.push_helpers import push_energy, push_link, start_fake_push

ATW_SN8 = "171H120F"
APPLIANCE_CODE = "153931629126443"
SECRETS = ("user@example.com", "secret-password", APPLIANCE_CODE, "SECRET-SN", "Owner Name")
_CORPUS = {
    case["id"]: case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
}
NORDIS = "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132"
HYUNDAI = "atw_hyundai_25byte_e8_fault_push_issue129"
_TELEMETRY_0x02 = bytes([0x02, *range(1, 60)])  # not a placeholder: no 0x10 probe


def _frame(case_id: str, subtype: str) -> bytes:
    return bytes.fromhex(_CORPUS[case_id]["frames"][subtype].replace(",", ""))


# The #129 corpus case has no 0x02 frame. The Hyundai unit sends the 38-byte
# 03,28 schedule template, the same form as Rotenso #124, so the ATW dialect
# asks for 0x10.
_HYUNDAI_0x02 = _frame("atw_rotenso_25byte_issue124", "0x02")


def _hex(raw: bytes) -> str:
    return ",".join(f"{b:02x}" for b in raw)


def _status(raw: bytes) -> ITSStatus:
    return get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=raw))


def _coordinator(
    hass: HomeAssistant, case_id: str, *, mode: str = OPERATION_MODE_HA_PRIMARY,
    push: bool = True,
) -> tuple[ILetComfortCoordinator, MagicMock, MockConfigEntry]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:{APPLIANCE_CODE}:{case_id}:{mode}:{push}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret-password",
            CONF_APPLIANCE_CODE: APPLIANCE_CODE,
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: mode, CONF_HA_PRIMARY_PUSH: push},
        version=2,
    )
    entry.add_to_hass(hass)
    meta = {
        "applianceCode": APPLIANCE_CODE,
        "applianceType": "0xC3",
        "modelNumber": "0",
        "sn8": ATW_SN8,
        "sn": "SECRET-SN",
        "owner": "Owner Name",
        "name": "Owner Name",
    }
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = dict(meta)
    client = cls.return_value
    client.list_appliances.return_value = [dict(meta)]
    client.async_query_status = AsyncMock(return_value=_status(_frame(case_id, "0x01")))
    if case_id == HYUNDAI:
        client.async_query_sensors = AsyncMock(return_value=ITSSensors(raw_body=_HYUNDAI_0x02))
        # The #129 unit rejects 0x10 (code 1214).
        bind_optional_probes(client, {0x10: ApiError("code=1214 System error")})
    else:
        client.async_query_sensors = AsyncMock(
            return_value=ITSSensors(raw_body=_frame(case_id, "0x02"))
        )
        bind_optional_probes(
            client,
            {0x10: _frame(case_id, "0x10"), 0x0A: _frame(case_id, "0x0a")},
        )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return coordinator, client, entry


async def _refresh(coordinator: ILetComfortCoordinator) -> None:
    with (
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch.object(coordinator.push_supervisor, "schedule_sync"),
    ):
        state = await coordinator._async_update_data()
    coordinator.async_set_updated_data(state)


async def _merge(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[dict[str, Any], str]:
    """Return the ``coordinator.merge`` block and the whole JSON dump."""
    result = await async_get_config_entry_diagnostics(hass, entry)
    dumped = json.dumps(result)
    return json.loads(dumped)["coordinator"]["merge"], dumped


def _assert_block(merge: dict[str, Any], expected: dict[str, Any]) -> None:
    """Assert the exact block, with the value types (``0 == False`` in Python)."""
    assert merge == expected
    assert {key: type(value) for key, value in merge.items()} == {
        key: type(value) for key, value in expected.items()
    }


def _block(**changes: Any) -> dict[str, Any]:
    """Return the default merge block with ``changes``, in the block key order."""
    block: dict[str, Any] = {
        "counter_source": None,
        "counter_source_latched": False,
        "counter_source_final": False,
        "undecided_polls": 0,
        "live_energy_seen": False,
        "reused_subtypes": [],
        "energy_flags_stale": False,
        "push_live": True,
        "push_outage_exceeded": False,
    }
    assert set(changes) <= set(block)
    block.update(changes)
    return block


def _assert_redacted(dumped: str) -> None:
    for secret in SECRETS:
        assert secret not in dumped


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _set_link(coordinator: ILetComfortCoordinator, *, connected: bool) -> None:
    """Run a fake push client, with the MQTT link up or down."""
    if not coordinator.push_supervisor.running:
        await start_fake_push(coordinator)
    push_link(coordinator, connected)


async def test_rejected_0x10_latches_push_and_a_long_outage_marks_the_flags_stale(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """#129 unit: rejected 0x10, final latched push, then an outage > 60 s."""
    coordinator, _client, entry = _coordinator(hass, HYUNDAI)
    await _refresh(coordinator)
    await _set_link(coordinator, connected=True)
    push_energy(coordinator, _frame(HYUNDAI, "0x04"))  # live

    merge, dumped = await _merge(hass, entry)
    assert merge == {
        "counter_source": "push",
        "counter_source_latched": True,
        "counter_source_final": True,
        "undecided_polls": 0,
        "live_energy_seen": True,
        "reused_subtypes": [],
        "energy_flags_stale": False,
        "push_live": True,
        "push_outage_exceeded": False,
    }
    _assert_redacted(dumped)

    # The link goes down for longer than the grace period.
    push_link(coordinator, False)
    await _tick(hass, freezer, PUSH_OUTAGE_GRACE_SECONDS + 30)
    merge, dumped = await _merge(hass, entry)
    assert merge["push_live"] is False
    assert merge["push_outage_exceeded"] is True
    assert merge["energy_flags_stale"] is False
    _assert_redacted(dumped)

    # The link is up again: the flags stay unknown until the next live 0x04.
    push_link(coordinator, True)
    merge, dumped = await _merge(hass, entry)
    assert merge == {
        "counter_source": "push",
        "counter_source_latched": True,
        "counter_source_final": True,
        "undecided_polls": 0,
        "live_energy_seen": True,
        "reused_subtypes": [],
        "energy_flags_stale": True,
        "push_live": True,
        "push_outage_exceeded": False,
    }
    _assert_redacted(dumped)

    push_energy(coordinator, _frame(HYUNDAI, "0x04"))  # the next live frame
    merge, _ = await _merge(hass, entry)
    assert merge["energy_flags_stale"] is False


async def test_a_confirmed_0x10_that_a_poll_skips_shows_the_reused_subtypes(
    hass: HomeAssistant,
) -> None:
    """NØRDIS #120: confirmed 0x10 latches poll; a skipped probe reuses 0x10/0x0A."""
    coordinator, client, entry = _coordinator(hass, NORDIS)
    await _refresh(coordinator)
    client.async_query_sensors = AsyncMock(return_value=ITSSensors(raw_body=_TELEMETRY_0x02))
    client.async_query_optional_probe.reset_mock()
    await _refresh(coordinator)
    assert all(
        call.args[1].subtype != 0x10
        for call in client.async_query_optional_probe.call_args_list
    )  # the probe was skipped

    merge, dumped = await _merge(hass, entry)
    assert merge == {
        "counter_source": "poll",
        "counter_source_latched": True,
        "counter_source_final": True,
        "undecided_polls": 0,
        "live_energy_seen": False,
        "reused_subtypes": ["0x0a", "0x10"],
        "energy_flags_stale": False,
        "push_live": True,
        "push_outage_exceeded": False,
    }
    _assert_redacted(dumped)
    # The reused 0x10 frame is in raw_frames in its stored, serial-masked
    # form (#327). The corpus frame is already masked, so this pins the form
    # only; the masking itself is tested in test_atw_serial_redaction.py.
    assert _hex(mask_atw_unit_params_serial(_frame(NORDIS, "0x10"))) in dumped


async def test_phone_app_mode_shows_the_natural_values(hass: HomeAssistant) -> None:
    coordinator, _client, entry = _coordinator(
        hass, HYUNDAI, mode=OPERATION_MODE_PHONE_APP
    )
    await _refresh(coordinator)

    merge, dumped = await _merge(hass, entry)
    assert merge == {
        "counter_source": None,
        "counter_source_latched": False,
        "counter_source_final": False,
        "undecided_polls": 0,
        "live_energy_seen": False,
        "reused_subtypes": [],
        "energy_flags_stale": False,
        "push_live": True,
        "push_outage_exceeded": False,
    }
    _assert_redacted(dumped)


async def test_plain_ha_primary_shows_the_natural_values(hass: HomeAssistant) -> None:
    """HA-primary mode without push decides no counter source (#347)."""
    coordinator, _client, entry = _coordinator(hass, HYUNDAI, push=False)
    await _refresh(coordinator)

    merge, dumped = await _merge(hass, entry)
    assert merge == {
        "counter_source": None,
        "counter_source_latched": False,
        "counter_source_final": False,
        "undecided_polls": 0,
        "live_energy_seen": False,
        "reused_subtypes": [],
        "energy_flags_stale": False,
        "push_live": True,
        "push_outage_exceeded": False,
    }
    _assert_redacted(dumped)


def test_merge_snapshot_is_reset_by_a_dialect_change() -> None:
    machine = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY, initial_sn8=ATW_SN8, primary_push=True
    )
    assert machine.merge_snapshot == MergeSnapshot()
    machine.on_poll_complete(
        sn8=ATW_SN8,
        status=_status(_frame(HYUNDAI, "0x01")),
        sensors=ITSSensors(raw_body=_HYUNDAI_0x02),
        raw_frames={0x01: _frame(HYUNDAI, "0x01"), 0x02: _HYUNDAI_0x02},
        probe_outcomes={0x10: ProbeOutcome(supported=False, requested=True)},
        reused_subtypes=frozenset({0x10}),
    )
    before = machine.merge_snapshot
    assert before.counter_source == "push"
    assert before.counter_source_latched is True
    assert before.counter_source_final is True
    assert before.reused_subtypes == (0x10,)

    machine.on_profile_check(None)

    assert machine.merge_snapshot == MergeSnapshot()


async def test_a_push_candidate_latches_from_a_live_0x04_and_is_not_final(
    hass: HomeAssistant,
) -> None:
    """0x10 not asked (the 0x02 is not a template): "push", latched only by live 0x04."""
    coordinator, client, entry = _coordinator(hass, NORDIS)
    client.async_query_sensors = AsyncMock(return_value=ITSSensors(raw_body=_TELEMETRY_0x02))
    await _refresh(coordinator)
    assert all(
        call.args[1].subtype != 0x10
        for call in client.async_query_optional_probe.call_args_list
    )

    merge, dumped = await _merge(hass, entry)
    _assert_block(merge, _block(counter_source="push"))
    _assert_redacted(dumped)

    push_energy(coordinator, _frame(HYUNDAI, "0x04"))  # live
    merge, dumped = await _merge(hass, entry)
    _assert_block(
        merge,
        _block(counter_source="push", counter_source_latched=True, live_energy_seen=True),
    )
    _assert_redacted(dumped)


async def test_undecided_polls_count_up_then_push_latches_after_the_third(
    hass: HomeAssistant,
) -> None:
    """A 0x10 probe that keeps timing out stays undecided; live 0x04 then wins."""
    coordinator, client, entry = _coordinator(hass, HYUNDAI)
    bind_optional_probes(client, {0x10: TimeoutError("timed out")})

    await _refresh(coordinator)
    merge, _ = await _merge(hass, entry)
    _assert_block(merge, _block(counter_source="undecided", undecided_polls=1))

    push_energy(coordinator, _frame(HYUNDAI, "0x04"))  # live
    merge, _ = await _merge(hass, entry)
    _assert_block(
        merge,
        _block(counter_source="undecided", undecided_polls=1, live_energy_seen=True),
    )

    await _refresh(coordinator)
    merge, _ = await _merge(hass, entry)
    _assert_block(
        merge,
        _block(counter_source="undecided", undecided_polls=2, live_energy_seen=True),
    )

    await _refresh(coordinator)
    merge, dumped = await _merge(hass, entry)
    _assert_block(
        merge,
        _block(
            counter_source="push",
            counter_source_latched=True,
            undecided_polls=3,
            live_energy_seen=True,
        ),
    )
    _assert_redacted(dumped)
