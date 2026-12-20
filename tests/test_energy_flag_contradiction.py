"""Contradiction-based stale 0x04 operating flags in combined mode (#385).

Drives ``AcquisitionHealthStateMachine`` with the real #129 Hyundai ``171H120F``
frames to verify that dropped MQTT 0x04 shutdown notifications are detected
after ``ENERGY_FLAG_CONTRADICTION_THRESHOLD`` consecutive fresh polls showing
all heating zones OFF while 0x04 still reports Heating Active, without false
positives during normal shutdown lag, internal compressor pauses, or DHW
disinfection.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.const import OPERATION_MODE_HA_PRIMARY
from custom_components.iletcomfort.health import (
    ENERGY_FLAG_CONTRADICTION_THRESHOLD,
    AcquisitionHealthStateMachine,
    AcquisitionTransition,
)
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
_T0 = datetime(2026, 12, 5, 17, 40, tzinfo=UTC)
_TEMPLATE_0x02 = bytes.fromhex(
    "02" + "0003280000000003280000000003280000000003280000000003280000000003280000"
)


def _frame(subtype: str) -> bytes:
    return bytes.fromhex(_CASE["frames"][subtype].replace(",", ""))


def _status_body(*, zone1: bool = False, zone2: bool = False, dhw: bool = False) -> bytes:
    body = bytearray(_frame("0x01"))
    power = (0x01 if zone1 else 0) | (0x02 if zone2 else 0) | (0x04 if dhw else 0)
    body[1] = (body[1] & ~0x07) | power
    return bytes(body)


def _energy(flags: int) -> bytes:
    body = bytearray(_frame("0x04"))
    body[1] = flags
    return bytes(body)


def _machine(*, primary_push: bool = True) -> AcquisitionHealthStateMachine:
    return AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY,
        initial_sn8=ATW_SN8,
        primary_push=primary_push,
    )


def _poll(
    machine: AcquisitionHealthStateMachine,
    *,
    zone1: bool = False,
    zone2: bool = False,
    dhw: bool = False,
    fresh: bool = True,
    step: int = 0,
) -> AcquisitionTransition:
    raw_01 = _status_body(zone1=zone1, zone2=zone2, dhw=dhw)
    status = get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=raw_01))
    return machine.on_poll_complete(
        sn8=ATW_SN8,
        status=status,
        sensors=ITSSensors(raw_body=_TEMPLATE_0x02),
        raw_frames={0x01: raw_01, 0x02: _TEMPLATE_0x02},
        status_received_at=_T0 + timedelta(minutes=step) if fresh else None,
        probe_outcomes={0x10: ProbeOutcome(supported=False, requested=True)},
    )


def _live_energy(
    machine: AcquisitionHealthStateMachine,
    cached: HeatPumpState,
    flags: int,
    *,
    step: int = 0,
) -> HeatPumpState:
    transition = machine.on_push_energy(
        _energy(flags),
        sn8=ATW_SN8,
        now=10.0 + step,
        cached_state=cached,
        received_at=_T0 + timedelta(seconds=5 + step),
    )
    assert transition.state is not None
    return transition.state


def _retained_energy(
    machine: AcquisitionHealthStateMachine,
    cached: HeatPumpState,
    flags: int,
) -> HeatPumpState:
    transition = machine.on_push_energy(
        _energy(flags),
        sn8=ATW_SN8,
        now=99.0,
        cached_state=cached,
        received_at=None,
        retained=True,
    )
    assert transition.state is not None
    return transition.state


def _heating_active_session(
    *, flags: int = 0x11
) -> tuple[AcquisitionHealthStateMachine, HeatPumpState]:
    machine = _machine()
    initial = _poll(machine, zone1=True, step=0).state
    assert initial is not None
    state = _live_energy(machine, initial, flags, step=0)
    assert state.heating_active is True
    return machine, state


def test_sustained_contradiction_marks_flags_unknown_and_preserves_counters() -> None:
    """After threshold consecutive fresh OFF polls, 0x04 flags become unknown; counters stay."""
    machine, active_state = _heating_active_session(flags=0x19)
    assert active_state.ibh_running is True
    assert active_state.tbh_running is True
    expected_kwh = active_state.status.total_kwh
    expected_thermal = active_state.status.total_thermal_kwh
    expected_t4 = active_state.sensors.t4_temp

    # Polls within the grace window keep the flags intact.
    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD):
        tr = _poll(machine, zone1=False, step=i)
        assert tr.state is not None
        assert machine.merge_snapshot.energy_flags_stale is False
        assert tr.state.heating_active is True
        assert tr.state.ibh_running is True
        assert tr.state.tbh_running is True
        assert tr.log_events == ()

    # The threshold-th consecutive fresh OFF poll marks 0x04 flags stale.
    tr = _poll(machine, zone1=False, step=ENERGY_FLAG_CONTRADICTION_THRESHOLD)
    assert tr.state is not None
    assert machine.merge_snapshot.energy_flags_stale is True
    assert tr.state.heating_active is None
    assert tr.state.ibh_running is None
    assert tr.state.dhw_active is None
    assert tr.state.tbh_running is None
    from custom_components.iletcomfort.protocols.atw import atw_dialect_status

    assert atw_dialect_status(tr.state.status).features is None
    # Cumulative energy counters and t4 stay intact.
    assert tr.state.status.total_kwh == expected_kwh
    assert tr.state.status.total_thermal_kwh == expected_thermal
    assert tr.state.sensors.t4_temp == expected_t4
    assert any(level == logging.INFO and "contradicted" in msg for level, msg in tr.log_events)


def test_live_0x04_recovers_from_contradiction_stale_retained_does_not() -> None:
    """Retained replay keeps flags unknown; next live 0x04 clears energy_flags_stale."""
    machine, _ = _heating_active_session(flags=0x01)
    state: HeatPumpState | None = None
    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD + 1):
        state = _poll(machine, zone1=False, step=i).state
    assert state is not None
    assert machine.merge_snapshot.energy_flags_stale is True
    assert state.heating_active is None

    # Retained replay does not clear stale flags.
    state = _retained_energy(machine, state, 0x01)
    assert machine.merge_snapshot.energy_flags_stale is True
    assert state.heating_active is None

    # Next live 0x04 (e.g. periodic top-of-hour 0x00) restores flags.
    state = _live_energy(machine, state, 0x00, step=20)
    assert machine.merge_snapshot.energy_flags_stale is False
    assert state.heating_active is False


def test_zone1_back_on_before_threshold_resets_contradiction_streak() -> None:
    machine, _ = _heating_active_session(flags=0x01)

    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD):
        _poll(machine, zone1=False, step=i)
    # Zone-1 turns back ON: resets the streak.
    _poll(machine, zone1=True, step=10)
    assert machine.merge_snapshot.energy_flags_stale is False

    # Starting OFF again requires the full threshold from scratch.
    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD):
        tr = _poll(machine, zone1=False, step=10 + i)
        assert tr.state is not None
        assert machine.merge_snapshot.energy_flags_stale is False
        assert tr.state.heating_active is True


def test_cached_poll_does_not_advance_contradiction_streak() -> None:
    machine, _ = _heating_active_session(flags=0x01)

    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD):
        _poll(machine, zone1=False, step=i)
    # Several cache-fallback polls must not trip the guard.
    for i in range(5):
        tr = _poll(machine, zone1=False, fresh=False, step=10 + i)
        assert tr.state is not None
        assert machine.merge_snapshot.energy_flags_stale is False
        assert tr.state.heating_active is True


def test_zone2_on_is_not_a_contradiction() -> None:
    machine, _ = _heating_active_session(flags=0x01)

    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD + 3):
        tr = _poll(machine, zone1=False, zone2=True, step=i)
        assert tr.state is not None
        assert machine.merge_snapshot.energy_flags_stale is False
        assert tr.state.heating_active is True


def test_internal_compressor_pause_is_not_a_contradiction() -> None:
    """Heating demand ON (zone1=True) with Heating Active OFF (0x00) is legitimate (#129)."""
    machine, state = _heating_active_session(flags=0x01)
    _live_energy(machine, state, 0x00, step=1)

    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD + 3):
        tr = _poll(machine, zone1=True, step=i)
        assert tr.state is not None
        assert machine.merge_snapshot.energy_flags_stale is False
        assert tr.state.heating_active is False


def test_dhw_disinfection_with_dhw_power_off_is_not_a_contradiction() -> None:
    """Scheduled DHW disinfection runs with dhw_power=False and flags=0x14/0x1c (#129, #190)."""
    machine = _machine()
    initial = _poll(machine, zone1=False, dhw=False, step=0).state
    assert initial is not None
    state = _live_energy(machine, initial, 0x1C, step=0)  # DHW + TBH + IBH, heating bit OFF
    assert state.ibh_running is True
    assert state.tbh_running is True
    assert state.heating_active is False

    for i in range(1, ENERGY_FLAG_CONTRADICTION_THRESHOLD + 3):
        tr = _poll(machine, zone1=False, dhw=False, step=i)
        assert tr.state is not None
        assert machine.merge_snapshot.energy_flags_stale is False
        assert tr.state.ibh_running is True
        assert tr.state.tbh_running is True


def test_burst_of_0x01_pushes_does_not_trip_poll_threshold() -> None:
    """Rapid MQTT 0x01 pushes must not advance the poll-based contradiction counter."""
    machine, state = _heating_active_session(flags=0x01)
    raw_off = _status_body(zone1=False)
    for i in range(5):
        tr, _ = machine.on_push_status(
            ITSStatus(raw_body=raw_off),
            sn8=ATW_SN8,
            now=20.0 + i,
            cached_state=state,
            received_at=_T0 + timedelta(seconds=20 + i),
        )
        assert tr.state is not None
        state = tr.state
    assert machine.merge_snapshot.energy_flags_stale is False
    assert state.heating_active is True
