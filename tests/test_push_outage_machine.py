"""The HA-primary push outage rules in the pure health machine (#315, #347).

The coordinator owns only the grace timer (``async_call_later``) and forwards
the events; the machine owns "outage exceeded" and "flags stale". These tests
drive the machine with the real #129 Hyundai ``171H120F`` frames.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
)
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.protocols import (
    HeatPumpState,
    ProbeOutcome,
    get_adapter,
)

ATW_SN8 = "171H120F"
HYUNDAI = "atw_hyundai_25byte_e8_fault_push_issue129"
_CASE = next(
    case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
    if case["id"] == HYUNDAI
)
_T0 = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)
_TEMPLATE_0x02 = bytes.fromhex(
    "02" + "0003280000000003280000000003280000000003280000000003280000000003280000"
)


def _frame(subtype: str) -> bytes:
    return bytes.fromhex(_CASE["frames"][subtype].replace(",", ""))


def _energy(flags: int) -> bytes:
    body = bytearray(_frame("0x04"))
    body[1] = flags
    return bytes(body)


def _machine(mode: str = OPERATION_MODE_HA_PRIMARY) -> AcquisitionHealthStateMachine:
    return AcquisitionHealthStateMachine(
        operation_mode=mode, initial_sn8=ATW_SN8, primary_push=True
    )


def _poll(machine: AcquisitionHealthStateMachine) -> HeatPumpState:
    status = get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=_frame("0x01")))
    transition = machine.on_poll_complete(
        sn8=ATW_SN8,
        status=status,
        sensors=ITSSensors(raw_body=_TEMPLATE_0x02),
        raw_frames={0x01: _frame("0x01"), 0x02: _TEMPLATE_0x02},
        status_received_at=_T0,
        probe_outcomes={0x10: ProbeOutcome(supported=False, requested=True)},
    )
    assert transition.state is not None
    return transition.state


def _live(
    machine: AcquisitionHealthStateMachine, cached: HeatPumpState, flags: int
) -> HeatPumpState:
    transition = machine.on_push_energy(
        _energy(flags), sn8=ATW_SN8, now=1.0, cached_state=cached,
        received_at=_T0 + timedelta(seconds=5),
    )
    assert transition.state is not None
    return transition.state


def _retained(
    machine: AcquisitionHealthStateMachine, cached: HeatPumpState, flags: int
) -> HeatPumpState:
    transition = machine.on_push_energy(
        _energy(flags), sn8=ATW_SN8, now=2.0, cached_state=cached,
        received_at=None, retained=True,
    )
    assert transition.state is not None
    return transition.state


def _state_with_ibh_on() -> tuple[AcquisitionHealthStateMachine, HeatPumpState]:
    machine = _machine()
    state = _live(machine, _poll(machine), 0x11)
    assert state.ibh_running is True
    return machine, state


def test_grace_exceeded_makes_push_data_not_live() -> None:
    machine, _ = _state_with_ibh_on()
    assert machine.push_data_live is True

    transition = machine.on_link_outage_exceeded()

    assert machine.push_outage_exceeded is True
    assert machine.push_data_live is False
    assert transition.publish_state is False
    # The flags are not stale yet: that starts with the reconnect.
    assert machine.merge_snapshot.energy_flags_stale is False


def test_reconnect_after_an_exceeded_outage_marks_the_flags_stale() -> None:
    machine, state = _state_with_ibh_on()
    machine.on_link_outage_exceeded()

    transition = machine.on_link_restored(sn8=ATW_SN8, cached_state=state)

    assert machine.push_outage_exceeded is False
    assert machine.push_data_live is True
    assert machine.merge_snapshot.energy_flags_stale is True
    assert transition.publish_state is True
    assert transition.state is not None
    assert transition.state.ibh_running is None
    # The counters keep their value.
    assert transition.state.status.total_kwh == state.status.total_kwh


def test_a_retained_replay_does_not_end_the_stale_flags_and_a_live_frame_does() -> None:
    machine, state = _state_with_ibh_on()
    machine.on_link_outage_exceeded()
    restored = machine.on_link_restored(sn8=ATW_SN8, cached_state=state).state
    assert restored is not None

    state = _retained(machine, restored, 0x11)
    assert machine.merge_snapshot.energy_flags_stale is True
    assert state.ibh_running is None

    state = _live(machine, state, 0x10)
    assert machine.merge_snapshot.energy_flags_stale is False
    assert state.ibh_running is True


def test_a_poll_keeps_the_flags_stale() -> None:
    machine, state = _state_with_ibh_on()
    machine.on_link_outage_exceeded()
    machine.on_link_restored(sn8=ATW_SN8, cached_state=state)

    state = _poll(machine)

    assert machine.merge_snapshot.energy_flags_stale is True
    assert state.ibh_running is None


def test_a_reconnect_within_the_grace_changes_nothing() -> None:
    machine, state = _state_with_ibh_on()

    transition = machine.on_link_restored(sn8=ATW_SN8, cached_state=state)

    assert transition.publish_state is False
    assert machine.merge_snapshot.energy_flags_stale is False
    assert machine.push_data_live is True


def test_push_that_no_longer_applies_ends_the_outage_without_stale_flags() -> None:
    machine, _ = _state_with_ibh_on()
    machine.on_link_outage_exceeded()

    machine.on_link_outage_cleared()

    assert machine.push_outage_exceeded is False
    assert machine.push_data_live is True
    assert machine.merge_snapshot.energy_flags_stale is False


def test_phone_app_mode_has_no_ha_primary_outage() -> None:
    machine = _machine(OPERATION_MODE_PHONE_APP)

    machine.on_link_outage_exceeded()

    assert machine.push_outage_exceeded is False
    assert machine.push_data_live is True
