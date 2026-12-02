"""Poll/push merge rules in HA-primary mode with MQTT push (#314, epic #312).

In HA-primary mode, push frames reach the health machine only when the owner
turned on "Also receive MQTT push" (combined mode, #313). These tests drive
the pure ``AcquisitionHealthStateMachine`` with real ``171H120F`` frames:

- NØRDIS #120/#132 (corpus ``atw_nordis_27byte_with_0x10_and_0x0a_issue120_132``):
  a unit that answers ``0x10``.
- Hyundai HPSI-Split #129 (corpus ``atw_hyundai_25byte_e8_fault_push_issue129``):
  a unit that rejects ``0x10`` and gets its counters from the ``0x04`` push.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import functools
import random
import json
from pathlib import Path

from unittest.mock import AsyncMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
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
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.counter_source import UNDECIDED_POLLS_BEFORE_PUSH
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.protocols import (
    HeatPumpState,
    ProbeOutcome,
    get_adapter,
)
from custom_components.iletcomfort.protocols.atw import mask_atw_unit_params_serial
from tests.snapshot_helpers import make_state
from tests.push_helpers import push_energy, push_status

ATW_SN8 = "171H120F"
_CORPUS = {
    case["id"]: case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
}
_T0 = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)


def _frame(case_id: str, subtype: str) -> bytes:
    return bytes.fromhex(_CORPUS[case_id]["frames"][subtype].replace(",", ""))


NORDIS = "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132"
HYUNDAI = "atw_hyundai_25byte_e8_fault_push_issue129"
NORDIS_0x10_TOTAL_KWH = 6463  # corpus expected_status.total_kwh

# Galmet #38 placeholder 0x02 so the ATW dialect treats the sensors frame as a
# non-telemetry template (the Hyundai unit sends the 38-byte 03,28 form).
_HYUNDAI_0x02 = bytes.fromhex(
    "02" + "0003280000000003280000000003280000000003280000000003280000000003280000"
)


def _energy_frame(*, total_kwh: int, thermal_kwh: int, flags: int, outdoor: int) -> bytes:
    """Return a 0x04 frame built on the real #129 frame with new fields."""
    body = bytearray(_frame(HYUNDAI, "0x04"))
    body[1] = flags
    body[2:6] = total_kwh.to_bytes(4, "big")
    body[6:10] = thermal_kwh.to_bytes(4, "big")
    body[10] = outdoor & 0xFF
    return bytes(body)


def _status(raw: bytes) -> ITSStatus:
    return get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=raw))


def _mono(at: datetime) -> float:
    """The monotonic clock of these tests: seconds since ``_T0``."""
    return (at - _T0).total_seconds()


# A poll starts this long before its status reply (#347: a pending push is
# compared with the poll start).
_POLL_DURATION = 0.5


def _poll(
    sm: AcquisitionHealthStateMachine,
    case_id: str,
    *,
    status_raw: bytes | None = None,
    received_at: datetime | None,
    with_0x10: bool,
    unit_params: ProbeOutcome | None = None,
    unit_params_frame: bytes | None = None,
    sensors: ITSSensors | None = None,
    reused: bool = False,
) -> HeatPumpState:
    """Complete one poll. ``unit_params`` is the 0x10 session probe outcome.

    By default a poll with a 0x10 frame has a confirmed probe and one without
    a rejected probe, as the coordinator reports them. The poll starts
    ``_POLL_DURATION`` before its status reply ``received_at``.
    """
    frames = _CORPUS[case_id]["frames"]
    status = _status(status_raw if status_raw is not None else _frame(case_id, "0x01"))
    sensors_raw = _frame(case_id, "0x02") if "0x02" in frames else _HYUNDAI_0x02
    raw_frames: dict[int, bytes] = {0x01: bytes(status.raw_body), 0x02: sensors_raw}
    if with_0x10:
        raw_frames[0x10] = unit_params_frame or _frame(case_id, "0x10")
        raw_frames[0x0A] = _frame(case_id, "0x0a")
    if unit_params is None:
        unit_params = ProbeOutcome(supported=with_0x10, requested=True)
    if sensors is not None:
        raw_frames[0x02] = bytes(sensors.raw_body)
    transition = sm.on_poll_complete(
        sn8=ATW_SN8,
        status=status,
        sensors=sensors if sensors is not None else ITSSensors(raw_body=sensors_raw),
        raw_frames=raw_frames,
        status_received_at=received_at,
        probe_outcomes={0x10: unit_params},
        reused_subtypes=frozenset({0x10, 0x0A}) if reused else frozenset(),
        poll_started_at=(
            _mono(received_at) - _POLL_DURATION if received_at is not None else None
        ),
    )
    assert transition.state is not None
    return transition.state


def _push_energy(
    sm: AcquisitionHealthStateMachine, cached: HeatPumpState, body: bytes, at: datetime
) -> HeatPumpState:
    transition = sm.on_push_energy(
        body, sn8=ATW_SN8, now=0.0, cached_state=cached, received_at=at
    )
    assert transition.state is not None
    return transition.state


def _push_status(
    sm: AcquisitionHealthStateMachine, cached: HeatPumpState, raw: bytes, at: datetime
) -> HeatPumpState:
    transition, _ = sm.on_push_status(
        ITSStatus(raw_body=raw), sn8=ATW_SN8, now=_mono(at), cached_state=cached,
        received_at=at,
    )
    assert transition.state is not None
    return transition.state


def _machine(mode: str = OPERATION_MODE_HA_PRIMARY) -> AcquisitionHealthStateMachine:
    # Combined mode: "Also receive MQTT push" is on (#347; phone app mode
    # ignores the flag).
    return AcquisitionHealthStateMachine(
        operation_mode=mode, initial_sn8=ATW_SN8, primary_push=True
    )


# -- 1. the 0x04 state survives a poll -----------------------------------------


def test_poll_keeps_the_0x04_flags_and_frame_in_ha_primary_mode() -> None:
    sm = _machine()
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    energy = _energy_frame(total_kwh=14230, thermal_kwh=32454, flags=0x11, outdoor=-6)
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=10))
    assert state.ibh_running is True

    state = _poll(sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False)

    assert state.ibh_running is True
    assert state.status.atw is not None
    assert state.status.atw.dhw_active is False
    assert state.status.atw.operation_flags == 0x11
    assert state.sensors is not None and state.sensors.t4_temp == -6.0
    assert state.raw_frames[0x04] == energy
    assert state.energy_received_at == _T0 + timedelta(seconds=10)


def test_phone_app_poll_still_clears_the_0x04_state() -> None:
    sm = _machine(OPERATION_MODE_PHONE_APP)
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    energy = _energy_frame(total_kwh=14230, thermal_kwh=32454, flags=0x11, outdoor=-6)
    _push_energy(sm, state, energy, _T0 + timedelta(seconds=10))

    state = _poll(sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False)

    assert sm.atw_energy_notify is None
    assert 0x04 not in state.raw_frames
    assert state.ibh_running is None


# -- 2. one counter source for each unit -----------------------------------------


def test_unit_without_0x10_takes_its_counters_from_0x04_across_polls() -> None:
    sm = _machine()
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    assert state.status.total_kwh is None
    energy = _energy_frame(total_kwh=14230, thermal_kwh=32454, flags=0x01, outdoor=-6)
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=10))
    assert state.status.total_kwh == 14230

    state = _poll(sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False)

    assert state.status.total_kwh == 14230
    assert state.status.total_thermal_kwh == 32454


def test_unit_with_0x10_never_takes_0x04_counters_and_never_decreases() -> None:
    sm = _machine()
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    t4_from_0x10 = state.sensors.t4_temp if state.sensors is not None else None

    # 0x04 frames on both sides of the 0x10 value, alternating with polls.
    seen: list[int | None] = [state.status.total_kwh]
    at = _T0
    for kwh in (NORDIS_0x10_TOTAL_KWH - 10, NORDIS_0x10_TOTAL_KWH + 10, 1):
        at += timedelta(seconds=20)
        energy = _energy_frame(total_kwh=kwh, thermal_kwh=kwh * 2, flags=0x10, outdoor=-20)
        state = _push_energy(sm, state, energy, at)
        seen.append(state.status.total_kwh)
        assert state.ibh_running is True  # the 0x04 flags still apply
        at += timedelta(seconds=40)
        state = _poll(sm, NORDIS, received_at=at, with_0x10=True)
        seen.append(state.status.total_kwh)
        assert state.ibh_running is True

    assert seen == [NORDIS_0x10_TOTAL_KWH] * len(seen)
    # The 0x10 outdoor temperature is fresh each poll; a 0x04 t4 (sent only on
    # a change, possibly hours old) must not replace it.
    assert state.sensors is not None and state.sensors.t4_temp == t4_from_0x10


def test_phone_app_mode_keeps_0x04_counters_winning_over_retained_0x10() -> None:
    sm = _machine(OPERATION_MODE_PHONE_APP)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)
    energy = _energy_frame(
        total_kwh=NORDIS_0x10_TOTAL_KWH + 5, thermal_kwh=99, flags=0x00, outdoor=3
    )
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=10))

    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH + 5
    assert state.sensors is not None and state.sensors.t4_temp == 3.0


# -- 3. live 0x10 telemetry between polls ----------------------------------------


def test_push_status_keeps_the_polled_0x10_telemetry_in_ha_primary_mode() -> None:
    sm = _machine()
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)
    expected = (state.status.pressure_h, state.status.exv_drg, state.status.comp_frq)
    assert expected == (1220, 480, 0)

    state = _push_status(sm, state, _frame(NORDIS, "0x01"), _T0 + timedelta(seconds=20))

    assert (state.status.pressure_h, state.status.exv_drg, state.status.comp_frq) == expected
    assert state.status.comp_running is False


def test_phone_app_push_status_still_drops_the_retained_0x10_telemetry() -> None:
    sm = _machine(OPERATION_MODE_PHONE_APP)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)

    state = _push_status(sm, state, _frame(NORDIS, "0x01"), _T0 + timedelta(seconds=20))

    assert state.status.pressure_h is None
    assert state.status.comp_frq is None
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


# -- 4. a poll must not overwrite a newer push ------------------------------------


def _zone1_off(raw: bytes) -> bytes:
    body = bytearray(raw)
    body[1] &= ~0x01
    return bytes(body)


def test_poll_answered_before_a_push_does_not_overwrite_it() -> None:
    sm = _machine()
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    assert state.status.mode_name == "Heat"

    # The next poll's status query answers at t0+60 (Zone 1 on); a push at
    # t0+61 (Zone 1 off) arrives before the poll completes.
    pushed = _push_status(
        sm, state, _zone1_off(_frame(HYUNDAI, "0x01")), _T0 + timedelta(seconds=61)
    )
    assert pushed.status.mode_name == "Off"
    state = _poll(sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False)

    assert state.status.mode_name == "Off"
    assert state.raw_frames[0x01] == _zone1_off(_frame(HYUNDAI, "0x01"))
    assert state.status_received_at == _T0 + timedelta(seconds=61)
    assert state.status_source == "push"


def test_poll_answered_after_a_push_wins() -> None:
    sm = _machine()
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    state = _push_status(
        sm, state, _zone1_off(_frame(HYUNDAI, "0x01")), _T0 + timedelta(seconds=30)
    )

    state = _poll(sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False)

    assert state.status.mode_name == "Heat"
    assert state.status_received_at == _T0 + timedelta(seconds=60)
    assert state.status_source == "poll"


def test_cache_fallback_poll_keeps_a_push_that_arrived_during_the_poll() -> None:
    sm = _machine()
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    cached_at_poll_start = state
    _push_status(
        sm, state, _zone1_off(_frame(HYUNDAI, "0x01")), _T0 + timedelta(seconds=61)
    )

    # The status query failed: the coordinator passes the status it cached
    # when the poll started, which is older than the push.
    transition = sm.on_poll_complete(
        sn8=ATW_SN8,
        status=cached_at_poll_start.status,
        sensors=ITSSensors(raw_body=_HYUNDAI_0x02),
        raw_frames={0x01: _frame(HYUNDAI, "0x01"), 0x02: _HYUNDAI_0x02},
        status_received_at=None,
    )

    assert transition.state is not None
    assert transition.state.status.mode_name == "Off"
    assert transition.state.status_received_at == _T0 + timedelta(seconds=61)
    assert transition.state.status_source == "push"


def test_status_time_never_moves_back_over_repeated_polls() -> None:
    sm = _machine()
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False)
    state = _push_status(sm, state, _frame(HYUNDAI, "0x01"), _T0 + timedelta(seconds=61))
    times = [state.status_received_at]
    for offset in (60, 90, 150):  # the first poll answered before the push
        state = _poll(
            sm, HYUNDAI, received_at=_T0 + timedelta(seconds=offset), with_0x10=False
        )
        times.append(state.status_received_at)
    assert times == sorted(times)
    assert times[-1] == _T0 + timedelta(seconds=150)


# -- 4b. the same through the coordinator's real poll ------------------------------


async def test_coordinator_poll_keeps_a_push_that_arrives_mid_poll(
    hass: HomeAssistant,
) -> None:
    """A 0x01 push during ``_poll`` (here: in the 2 s gap) survives the poll."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id="user@example.com:APPL1:mid-poll",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={
            CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY,
            CONF_HA_PRIMARY_PUSH: True,
        },
        version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
    ):
        coordinator = ILetComfortCoordinator(hass, entry)
        coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
        on = _status(_frame(HYUNDAI, "0x01"))
        coordinator.async_set_updated_data(
            make_state(on, ITSSensors(raw_body=_HYUNDAI_0x02), sn8=ATW_SN8)
        )
        client = cls.return_value
        client.list_appliances.return_value = [{"applianceCode": "APPL1", "sn8": ATW_SN8}]
        client.query_status.return_value = on
        client.query_sensors.return_value = ITSSensors(raw_body=_HYUNDAI_0x02)
        client.query_atw_unit_params.return_value = b""
        client.query_atw_hmi_params.return_value = b""
        client.query_atw_silent.return_value = b""
        client.query_atw_eco.return_value = b""

        async def _push_during_gap(_seconds: float) -> None:
            push_status(coordinator,
                ITSStatus(raw_body=_zone1_off(_frame(HYUNDAI, "0x01")))
            )

        with (
            patch(
                "custom_components.iletcomfort.coordinator.asyncio.sleep",
                new=AsyncMock(side_effect=_push_during_gap),
            ),
            patch.object(coordinator, "schedule_push_sync"),
        ):
            state = await coordinator._async_update_data()

    assert state.status.mode_name == "Off"
    assert state.status_source == "push"


# -- review findings: session-level counter source (#314) -------------------------


def test_undecided_0x10_probe_takes_no_counters_from_0x04_then_0x10_wins() -> None:
    """A first 0x10 probe that failed with a non-ApiError is undecided."""
    sm = _machine()
    undecided = ProbeOutcome(supported=None, requested=True)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=undecided)
    seen = [state.status.total_kwh]

    # A broker replay of an older 0x04 frame with a lower counter.
    energy = _energy_frame(
        total_kwh=NORDIS_0x10_TOTAL_KWH - 50, thermal_kwh=1, flags=0x10, outdoor=2
    )
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=5))
    seen.append(state.status.total_kwh)
    assert state.ibh_running is True  # the flags still apply
    state = _poll(
        sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=undecided,
    )
    seen.append(state.status.total_kwh)
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=120), with_0x10=True)
    seen.append(state.status.total_kwh)

    assert seen == [None, None, None, NORDIS_0x10_TOTAL_KWH]


def test_never_probed_unit_takes_its_counters_from_0x04() -> None:
    """0x02 was never a placeholder, so 0x10 was never asked: 0x04 is the source."""
    sm = _machine()
    not_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False, unit_params=not_asked)
    energy = _energy_frame(total_kwh=14230, thermal_kwh=32454, flags=0x00, outdoor=-6)
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=5))
    assert state.status.total_kwh == 14230
    state = _poll(
        sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=not_asked,
    )
    assert state.status.total_kwh == 14230


def test_confirmed_0x10_poll_that_reuses_the_frame_keeps_the_0x10_counters() -> None:
    """The coordinator reuses the last (sanitised) 0x10 frame, counters only."""
    sm = _machine()
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)
    energy = _energy_frame(
        total_kwh=NORDIS_0x10_TOTAL_KWH - 50, thermal_kwh=1, flags=0x00, outdoor=2
    )
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=5))
    state = _poll(
        sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=True,
        unit_params=ProbeOutcome(supported=True, requested=False),
        unit_params_frame=mask_atw_unit_params_serial(_frame(NORDIS, "0x10")),
        reused=True,
    )
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


_REAL_0x02 = bytes([0x02, *range(1, 60)])  # not a schedule template


def test_reused_0x10_gives_only_counters_never_stale_telemetry() -> None:
    sm = _machine()
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)
    assert state.status.pressure_h == 1220
    assert state.sensors is not None and state.sensors.twin_temp == 24.0

    fresh = ITSSensors(raw_body=_REAL_0x02, twin_temp=30.0, t4_temp=5.0)
    state = _poll(
        sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=True,
        unit_params=ProbeOutcome(supported=True, requested=False),
        sensors=fresh, reused=True,
    )

    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    assert state.status.comp_total_run_hours is not None  # 0x0A reused
    assert state.status.pressure_h is None  # not the stale 0x10 value
    assert state.status.comp_frq is None
    assert state.sensors is not None
    assert state.sensors.twin_temp == 30.0
    assert state.sensors.t4_temp == 5.0
    assert state.sensors.raw_body == _REAL_0x02


# -- the counter source is latched for the session ---------------------------------


def test_latched_push_source_stays_when_0x10_is_confirmed_later() -> None:
    sm = _machine()
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=never_asked)
    energy = _energy_frame(total_kwh=7000, thermal_kwh=9000, flags=0x00, outdoor=2)
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=5))
    seen = [state.status.total_kwh]
    # The 0x02 frame is a template now and 0x10 answers (6463 < 7000).
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=True)
    seen.append(state.status.total_kwh)
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=7001, thermal_kwh=9001, flags=0, outdoor=2),
        _T0 + timedelta(seconds=90),
    )
    seen.append(state.status.total_kwh)

    assert seen == [7000, 7000, 7001]


def test_undecided_then_a_poll_without_the_probe_latches_push() -> None:
    sm = _machine()
    undecided = ProbeOutcome(supported=None, requested=True)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=undecided)
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=7000, thermal_kwh=9000, flags=0, outdoor=2),
        _T0 + timedelta(seconds=5),
    )
    assert state.status.total_kwh is None  # undecided: no 0x04 counters
    state = _poll(
        sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=ProbeOutcome(supported=None, requested=False),
    )
    assert state.status.total_kwh == 7000  # latched "push", counters appear
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=120), with_0x10=True)
    assert state.status.total_kwh == 7000  # stays latched


def test_ha_primary_without_push_takes_0x10_counters_once_confirmed() -> None:
    """No 0x04 frame ever arrives, so "push" never latches (plain HA-primary)."""
    sm = _machine()
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=never_asked)
    assert state.status.total_kwh is None
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=True)
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


def test_push_status_without_cached_sensors_keeps_the_0x10_counters() -> None:
    sm = _machine()
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True)
    no_sensors = HeatPumpState(
        profile=state.profile,
        variant=state.variant,
        status=state.status,
        sensors=None,
        raw_frames=state.raw_frames,
    )
    state = _push_status(sm, no_sensors, _frame(NORDIS, "0x01"), _T0 + timedelta(seconds=5))
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


def test_0x04_outdoor_fills_in_when_the_0x10_outdoor_is_absent() -> None:
    sm = _machine()
    unit = bytearray(_frame(NORDIS, "0x10"))
    unit[8] = 0x7F  # the 0x10 t4 byte: "absent"
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True, unit_params_frame=bytes(unit))
    energy = _energy_frame(total_kwh=1, thermal_kwh=1, flags=0x00, outdoor=-4)
    state = _push_energy(sm, state, energy, _T0 + timedelta(seconds=5))
    assert state.sensors is not None and state.sensors.t4_temp == -4.0
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


async def test_coordinator_readds_the_confirmed_0x10_frame_on_a_skipped_probe(
    hass: HomeAssistant,
) -> None:
    """A poll whose 0x02 is not a placeholder skips the 0x10 probe (#314)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id="user@example.com:APPL1:skip-probe",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: True},
        version=2,
    )
    entry.add_to_hass(hass)
    telemetry_0x02 = bytes([0x02, *range(1, 60)])
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
    ):
        coordinator = ILetComfortCoordinator(hass, entry)
        coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
        client = cls.return_value
        client.list_appliances.return_value = [{"applianceCode": "APPL1", "sn8": ATW_SN8}]
        client.query_status.return_value = _status(_frame(NORDIS, "0x01"))
        client.query_sensors.return_value = ITSSensors(raw_body=_frame(NORDIS, "0x02"))
        client.query_atw_unit_params.return_value = _frame(NORDIS, "0x10")
        client.query_atw_hmi_params.return_value = _frame(NORDIS, "0x0a")
        client.query_atw_silent.return_value = b""
        client.query_atw_eco.return_value = b""
        with (
            patch(
                "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
            ),
            patch.object(coordinator, "schedule_push_sync"),
        ):
            first = await coordinator._async_update_data()
            coordinator.async_set_updated_data(first)
            push_energy(coordinator,
                _energy_frame(
                    total_kwh=NORDIS_0x10_TOTAL_KWH - 50, thermal_kwh=1, flags=0, outdoor=2
                )
            )
            client.query_sensors.return_value = ITSSensors(
                raw_body=telemetry_0x02, twin_temp=30.0
            )
            client.query_atw_unit_params.reset_mock()
            second = await coordinator._async_update_data()

    assert first.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    client.query_atw_unit_params.assert_not_called()  # the probe was skipped
    assert second.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    assert second.status.comp_total_run_hours == first.status.comp_total_run_hours
    assert second.status.comp_total_run_hours is not None
    # Counters only: the fresh 0x02 values stay, not the stale 0x10 ones.
    assert second.sensors is not None and second.sensors.twin_temp == 30.0
    assert second.status.pressure_h is None
    # The reused frame is the stored, serial-masked form (#327).
    assert second.raw_frames[0x10] == mask_atw_unit_params_serial(_frame(NORDIS, "0x10"))


# -- final review round (#314) ------------------------------------------------------


def _make_coordinator(hass: HomeAssistant, mode: str, uid: str, *, push: bool = True):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:APPL1:{uid}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: mode, CONF_HA_PRIMARY_PUSH: push},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
    client = cls.return_value
    client.list_appliances.return_value = [{"applianceCode": "APPL1", "sn8": ATW_SN8}]
    client.query_status.return_value = _status(_frame(NORDIS, "0x01"))
    client.query_sensors.return_value = ITSSensors(raw_body=_frame(NORDIS, "0x02"))
    client.query_atw_unit_params.return_value = _frame(NORDIS, "0x10")
    client.query_atw_hmi_params.return_value = _frame(NORDIS, "0x0a")
    client.query_atw_silent.return_value = b""
    client.query_atw_eco.return_value = b""
    return coordinator, client


async def _refresh(coordinator: ILetComfortCoordinator) -> HeatPumpState:
    with (
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch.object(coordinator, "schedule_push_sync"),
    ):
        state = await coordinator._async_update_data()
    coordinator.async_set_updated_data(state)
    return state


async def test_an_invalid_first_0x10_reply_disables_the_probe(hass: HomeAssistant) -> None:
    """AGENTS.md §4: the first ApiError *or invalid frame* disables 0x10."""
    coordinator, client = _make_coordinator(hass, OPERATION_MODE_HA_PRIMARY, "short")
    client.query_atw_unit_params.return_value = b"\x10\x00"  # short
    await _refresh(coordinator)
    assert coordinator.capabilities.probe("atw_unit_params").supported is False

    client.query_atw_unit_params.reset_mock()
    await _refresh(coordinator)
    client.query_atw_unit_params.assert_not_called()


async def test_phone_app_poll_never_reuses_a_stale_0x10_frame(hass: HomeAssistant) -> None:
    coordinator, client = _make_coordinator(hass, OPERATION_MODE_PHONE_APP, "pa-reuse")
    first = await _refresh(coordinator)
    assert 0x10 in first.raw_frames
    client.query_sensors.return_value = ITSSensors(raw_body=_REAL_0x02, twin_temp=30.0)
    second = await _refresh(coordinator)

    assert 0x10 not in second.raw_frames
    assert second.status.pressure_h is None
    assert second.sensors is not None and second.sensors.twin_temp == 30.0


def test_three_undecided_polls_with_live_0x04_latch_push() -> None:
    sm = _machine()
    undecided = ProbeOutcome(supported=None, requested=True)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=undecided)
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=7000, thermal_kwh=9000, flags=0, outdoor=2),
        _T0 + timedelta(seconds=5),
    )
    seen = []
    for n in (1, 2):
        state = _poll(
            sm, NORDIS, received_at=_T0 + timedelta(seconds=60 * n), with_0x10=False,
            unit_params=undecided,
        )
        seen.append(state.status.total_kwh)
    # Three undecided polls in a row: push becomes the source and latches.
    assert seen == [None, 7000]
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=180), with_0x10=True)
    assert state.status.total_kwh == 7000


def _push_retained(
    sm: AcquisitionHealthStateMachine, cached: HeatPumpState, body: bytes
) -> HeatPumpState:
    """Apply a retained 0x04 broker replay (the coordinator passes no time)."""
    transition = sm.on_push_energy(
        body, sn8=ATW_SN8, now=0.0, cached_state=cached, received_at=None, retained=True
    )
    assert transition.state is not None
    return transition.state


def _counters(state: HeatPumpState) -> tuple[float | None, float | None]:
    return state.status.total_kwh, state.status.total_thermal_kwh


def test_a_retained_0x04_replay_never_latches_push() -> None:
    """Every published counter value, not only the last one (#344)."""
    sm = _machine()
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=never_asked)
    seen = [_counters(state)]
    replay = _energy_frame(total_kwh=7000, thermal_kwh=30000, flags=0x10, outdoor=2)
    state = _push_retained(sm, state, replay)
    seen.append(_counters(state))
    assert state.ibh_running is True  # the replay's flags still apply
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=True)
    seen.append(_counters(state))
    # Not latched by the replay: the confirmed 0x10 becomes the source, and the
    # unlatched "push" candidate never published the replay's counters.
    assert seen == [(None, None), (None, None), (NORDIS_0x10_TOTAL_KWH, 24312)]

    undecided = ProbeOutcome(supported=None, requested=True)
    sm2 = _machine()
    state = _poll(sm2, NORDIS, received_at=_T0, with_0x10=False, unit_params=undecided)
    seen = [_counters(state)]
    state = _push_retained(sm2, state, replay)
    seen.append(_counters(state))
    for n in (1, 2, 3):
        state = _poll(
            sm2, NORDIS, received_at=_T0 + timedelta(seconds=60 * n), with_0x10=False,
            unit_params=undecided,
        )
        seen.append(_counters(state))
    assert seen == [(None, None)] * 5  # a replay does not count as live


# -- #344: only a latched counter source reaches the overlay ------------------------


def test_unlatched_push_candidate_publishes_no_counters_before_0x10_is_confirmed() -> None:
    """The #344 sequence: a not-asked poll, a replay, then a confirmed 0x10."""
    sm = _machine()
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=never_asked)
    seen = [_counters(state)]
    replay = _energy_frame(total_kwh=7000, thermal_kwh=30000, flags=0, outdoor=2)
    state = _push_retained(sm, state, replay)
    seen.append(_counters(state))
    state = _push_status(sm, state, _frame(NORDIS, "0x01"), _T0 + timedelta(seconds=20))
    seen.append(_counters(state))
    # A cache-fallback poll (no status answer) that again did not ask for 0x10.
    state = _poll(sm, NORDIS, received_at=None, with_0x10=False, unit_params=never_asked)
    seen.append(_counters(state))
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=120), with_0x10=True)
    seen.append(_counters(state))
    state = _push_status(sm, state, _frame(NORDIS, "0x01"), _T0 + timedelta(seconds=130))
    seen.append(_counters(state))

    assert seen == [(None, None)] * 4 + [(NORDIS_0x10_TOTAL_KWH, 24312)] * 2


def test_a_pushed_status_that_wins_the_poll_uses_only_the_latched_source() -> None:
    """The pending-push win path builds with the same (latched) context."""
    sm = _machine()
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=never_asked)
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=7000, thermal_kwh=30000, flags=0, outdoor=2)
    )
    seen = [_counters(state)]
    # A push newer than the next poll's status answer wins in on_poll_complete.
    state = _push_status(sm, state, _frame(NORDIS, "0x01"), _T0 + timedelta(seconds=61))
    seen.append(_counters(state))
    state = _poll(
        sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=never_asked,
    )
    assert state.status_source == "push"
    seen.append(_counters(state))
    assert seen == [(None, None)] * 3


def test_undecided_source_latches_push_after_live_frames_and_never_drops() -> None:
    sm = _machine()
    undecided = ProbeOutcome(supported=None, requested=True)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=undecided)
    seen = [_counters(state)]
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=6990, thermal_kwh=29990, flags=0, outdoor=2)
    )
    seen.append(_counters(state))
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=7000, thermal_kwh=30000, flags=0, outdoor=2),
        _T0 + timedelta(seconds=5),
    )
    seen.append(_counters(state))
    for n in (1, 2):
        state = _poll(
            sm, NORDIS, received_at=_T0 + timedelta(seconds=60 * n), with_0x10=False,
            unit_params=undecided,
        )
        seen.append(_counters(state))
    # Latched "push" on the third undecided poll. A later replay of the older
    # frame is guarded, a live frame raises the counters, and a confirmed
    # 0x10 never takes over.
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=6990, thermal_kwh=29990, flags=0, outdoor=2)
    )
    seen.append(_counters(state))
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=7002, thermal_kwh=30005, flags=0, outdoor=2),
        _T0 + timedelta(seconds=150),
    )
    seen.append(_counters(state))
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=180), with_0x10=True)
    seen.append(_counters(state))

    assert seen == [
        (None, None),
        (None, None),
        (None, None),
        (None, None),
        (7000, 30000),
        (7000, 30000),
        (7002, 30005),
        (7002, 30005),
    ]


def test_never_asked_unit_shows_its_counters_from_the_first_live_0x04() -> None:
    """Counters appear when "push" latches: on the first live frame."""
    sm = _machine()
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False, unit_params=never_asked)
    seen = [_counters(state)]
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=14151, thermal_kwh=32260, flags=0, outdoor=-6)
    )
    seen.append(_counters(state))
    state = _push_status(sm, state, _frame(HYUNDAI, "0x01"), _T0 + timedelta(seconds=10))
    seen.append(_counters(state))
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=14154, thermal_kwh=32267, flags=0x01, outdoor=-6),
        _T0 + timedelta(seconds=20),
    )
    seen.append(_counters(state))
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=14151, thermal_kwh=32260, flags=0, outdoor=-6)
    )
    seen.append(_counters(state))
    state = _poll(
        sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=never_asked,
    )
    seen.append(_counters(state))

    assert seen == [(None, None)] * 3 + [(14154, 32267)] * 3


def test_a_live_0x04_before_the_first_poll_publishes_no_counters() -> None:
    """In HA-primary mode the overlay never sees the pre-#314 (None) rule."""
    sm = _machine()
    cached = make_state(
        _status(_frame(NORDIS, "0x01")), ITSSensors(raw_body=_frame(NORDIS, "0x02")),
        sn8=ATW_SN8,
    )
    state = _push_energy(
        sm, cached, _energy_frame(total_kwh=7000, thermal_kwh=30000, flags=0, outdoor=2),
        _T0,
    )
    seen = [_counters(state)]
    state = _poll(sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=True)
    seen.append(_counters(state))
    assert seen == [(None, None), (NORDIS_0x10_TOTAL_KWH, 24312)]


_0x10_COUNTERS = (NORDIS_0x10_TOTAL_KWH, 24312)  # corpus NØRDIS 0x10 frame


def _random_session(seed: int) -> list[tuple[str, float | None, float | None]]:
    """Drive one random HA-primary push session; return every published counter.

    The probe model follows the coordinator. ``requested`` means the dialect
    asked for 0x10 this poll (the 0x02 frame was a schedule template); it does
    not depend on the probe state, so it stays True after a rejection. The
    probe state is sticky: a confirmed 0x10 stays confirmed (reused,
    serial-masked, when not asked), a rejected one stays rejected, and a
    transient failure stays undecided.

    Live 0x04 counters only rise. Half of the sessions start them above the
    corpus 0x10 counters and half below, so a switch between the sources in
    either direction is visible. A retained 0x04 frame replays an earlier
    live value or a value from before the session. Every third seed follows
    the #129 pattern: 0x02 is a template on every poll, the first poll gets
    the final 0x10 answer, and the broker replays a retained 0x04 frame on
    subscribe.
    """
    rng = random.Random(seed)
    sm = _machine()
    supports_0x10 = rng.random() < 0.5
    probe: bool | None = None
    restart_pattern = seed % 3 == 0
    template_rate = 1.0 if restart_pattern else rng.choice((0.3, 0.7))
    below_0x10 = rng.random() < 0.5
    live_kwh = (5000 if below_0x10 else 7000) + rng.randrange(100)
    live_thermal = (20000 if below_0x10 else 30000) + rng.randrange(100)
    history: list[tuple[int, int]] = [
        (live_kwh - rng.randrange(1, 50), live_thermal - rng.randrange(1, 50))
    ]
    at = _T0
    published: list[tuple[str, float | None, float | None]] = []

    def poll(first: bool = False) -> HeatPumpState:
        nonlocal probe
        requested = rng.random() < template_rate
        if requested and probe is None and (
            (first and restart_pattern) or rng.random() < 0.5
        ):
            probe = supports_0x10
        outcome = ProbeOutcome(supported=probe, requested=requested)
        cache_fallback = rng.random() < 0.2
        reused = probe is True and not requested
        return _poll(
            sm, NORDIS, received_at=None if cache_fallback else at,
            with_0x10=probe is True, unit_params=outcome,
            unit_params_frame=(
                mask_atw_unit_params_serial(_frame(NORDIS, "0x10")) if reused else None
            ),
            reused=reused,
        )

    state = poll(first=True)
    published.append(("poll", *_counters(state)))
    if restart_pattern:
        kwh, thermal = rng.choice(history)
        state = _push_retained(
            sm, state,
            _energy_frame(total_kwh=kwh, thermal_kwh=thermal, flags=0, outdoor=2),
        )
        published.append(("retained", *_counters(state)))
    for _ in range(40):
        at += timedelta(seconds=rng.randrange(1, 60))
        action = rng.choice(("poll", "live", "retained", "status"))
        if action == "poll":
            state = poll()
        elif action == "live":
            live_kwh += rng.randrange(0, 3)
            live_thermal += rng.randrange(0, 5)
            history.append((live_kwh, live_thermal))
            state = _push_energy(
                sm, state,
                _energy_frame(
                    total_kwh=live_kwh, thermal_kwh=live_thermal, flags=0, outdoor=2
                ),
                at,
            )
        elif action == "retained":
            kwh, thermal = rng.choice(history)
            state = _push_retained(
                sm, state,
                _energy_frame(total_kwh=kwh, thermal_kwh=thermal, flags=0, outdoor=2),
            )
        else:
            state = _push_status(sm, state, _frame(NORDIS, "0x01"), at)
        published.append((action, *_counters(state)))
    return published


def test_published_counters_never_decrease_in_random_sessions() -> None:
    """Property-style check (#344): seeded random poll/push/replay sequences."""
    failing = [seed for seed in range(300) if not _monotonic(_random_session(seed))]
    assert failing == []


def test_the_counter_source_never_changes_in_random_sessions() -> None:
    """Once counters are published, they come from one source for the session."""
    failing = [seed for seed in range(300) if not _one_source(_random_session(seed))]
    assert failing == []


def _monotonic(published: list[tuple[str, float | None, float | None]]) -> bool:
    """True when each counter never decreases and never goes back to unknown."""
    for index in (1, 2):
        values = [step[index] for step in published]
        known = [value for value in values if value is not None]
        if known != sorted(known):
            return False
        if known and None in values[values.index(known[0]):]:
            return False
    return True


def _one_source(published: list[tuple[str, float | None, float | None]]) -> bool:
    """True when all published counters come from one source (0x10 or 0x04).

    The 0x10 frame always carries the corpus counters, and the 0x04 values
    never equal them, so the value pair tags its source.
    """
    sources = {
        "poll" if (kwh, thermal) == _0x10_COUNTERS else "push"
        for _, kwh, thermal in published
        if kwh is not None or thermal is not None
    }
    return len(sources) <= 1


def test_live_0x04_keeps_updating_t4_when_the_0x10_t4_is_absent() -> None:
    sm = _machine()
    unit = bytearray(_frame(NORDIS, "0x10"))
    unit[8] = 0x7F
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=True, unit_params_frame=bytes(unit))
    for at, outdoor in ((5, -4), (10, -6), (15, -1)):
        state = _push_energy(
            sm, state, _energy_frame(total_kwh=1, thermal_kwh=1, flags=0, outdoor=outdoor),
            _T0 + timedelta(seconds=at),
        )
        assert state.sensors is not None and state.sensors.t4_temp == float(outdoor)
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


AIRWELL = "atw_airwell_split_silent_eco_issue139"


def test_a_winning_pushed_0x01_reconciles_silent_with_the_polled_0x05() -> None:
    """The Airwell 0x01 has Silent off (body[3]=0x90); its 0x05 says on."""
    status_raw = _frame(AIRWELL, "0x01")
    frames = {
        0x01: status_raw,
        0x05: _frame(AIRWELL, "0x05"),
        0x07: _frame(AIRWELL, "0x07"),
    }

    def poll(sm: AcquisitionHealthStateMachine, at: datetime) -> HeatPumpState:
        transition = sm.on_poll_complete(
            sn8=ATW_SN8,
            status=_status(status_raw),
            sensors=ITSSensors(),
            raw_frames=dict(frames),
            status_received_at=at,
            probe_outcomes={0x10: ProbeOutcome(supported=False, requested=False)},
            poll_started_at=_mono(at) - _POLL_DURATION,
        )
        assert transition.state is not None
        return transition.state

    plain = poll(_machine(), _T0)
    assert plain.status.atw is not None and plain.status.atw.silent_mode is True

    sm = _machine()
    state = poll(sm, _T0)
    _push_status(sm, state, status_raw, _T0 + timedelta(seconds=61))
    state = poll(sm, _T0 + timedelta(seconds=60))  # answered before the push

    assert state.status_source == "push"
    assert state.status.atw is not None
    assert state.status.atw.silent_mode is False  # follows the pushed 0x01 bit
    assert state.status.atw.eco_mode is True


# -- #344 refinement: a rejected 0x10 latches "push" at once -------------------------


def test_rejected_0x10_latches_push_at_once_so_a_replay_on_subscribe_publishes() -> None:
    """Hyundai #129: the 0x10 probe is rejected on the first poll after a restart.

    The rejection disables the probe for the session, so 0x10 can never be
    confirmed later and no source switch is possible: "push" latches on that
    poll. The retained replay on subscribe then publishes its counters, an
    older replay is guarded, and live frames raise them.
    """
    sm = _machine()
    rejected = ProbeOutcome(supported=False, requested=True)
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False, unit_params=rejected)
    seen = [_counters(state)]
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=14154, thermal_kwh=32267, flags=0, outdoor=-6)
    )
    seen.append(_counters(state))
    # An older frame replayed again (the #129 drop: 14154 -> 14151).
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=14151, thermal_kwh=32260, flags=0, outdoor=-6)
    )
    seen.append(_counters(state))
    state = _poll(
        sm, HYUNDAI, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=ProbeOutcome(supported=False, requested=False),
    )
    seen.append(_counters(state))
    state = _push_status(sm, state, _frame(HYUNDAI, "0x01"), _T0 + timedelta(seconds=70))
    seen.append(_counters(state))
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=14157, thermal_kwh=32275, flags=0x11, outdoor=-6),
        _T0 + timedelta(seconds=80),
    )
    seen.append(_counters(state))
    state = _poll(
        sm, HYUNDAI, received_at=_T0 + timedelta(seconds=120), with_0x10=False,
        unit_params=ProbeOutcome(supported=False, requested=False),
    )
    seen.append(_counters(state))

    assert seen == [
        (None, None),
        (14154, 32267),
        (14154, 32267),
        (14154, 32267),
        (14154, 32267),
        (14157, 32275),
        (14157, 32275),
    ]
    assert sm.energy_counter_guard is not None
    assert sm.energy_counter_guard[0] == ("total_kwh", "total_thermal_kwh")


def test_never_asked_and_undecided_still_wait_for_a_live_0x04() -> None:
    """Only a rejection is final; the other "push" candidates wait as before."""
    for outcome in (
        ProbeOutcome(supported=None, requested=False),
        ProbeOutcome(supported=None, requested=True),
    ):
        sm = _machine()
        state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False, unit_params=outcome)
        state = _push_retained(
            sm, state,
            _energy_frame(total_kwh=14154, thermal_kwh=32267, flags=0, outdoor=-6),
        )
        assert _counters(state) == (None, None), outcome


def test_undecided_replay_below_the_live_value_is_guarded_before_push_latches() -> None:
    """While unlatched, the guard compares against the merged live counters too."""
    sm = _machine()
    undecided = ProbeOutcome(supported=None, requested=True)
    state = _poll(sm, NORDIS, received_at=_T0, with_0x10=False, unit_params=undecided)
    seen = [_counters(state)]
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=7000, thermal_kwh=30000, flags=0, outdoor=2),
        _T0 + timedelta(seconds=5),
    )
    seen.append(_counters(state))
    state = _push_retained(
        sm, state, _energy_frame(total_kwh=6990, thermal_kwh=29990, flags=0, outdoor=2)
    )
    seen.append(_counters(state))
    assert sm.energy_counter_guard is not None
    assert sm.energy_counter_guard[0] == ("total_kwh", "total_thermal_kwh")
    # The next poll does not ask for 0x10: "push" latches (a live frame arrived).
    state = _poll(
        sm, NORDIS, received_at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=ProbeOutcome(supported=None, requested=False),
    )
    seen.append(_counters(state))

    assert seen == [(None, None), (None, None), (None, None), (7000, 30000)]


# -- #347: the 0x04 merge rules run only with push requested -------------------------


async def test_plain_ha_primary_keeps_the_0x10_counters_on_a_skipped_probe(
    hass: HomeAssistant,
) -> None:
    """#331 must not regress: without push the confirmed 0x10 is still reused."""
    coordinator, client = _make_coordinator(
        hass, OPERATION_MODE_HA_PRIMARY, "plain-reuse", push=False
    )
    first = await _refresh(coordinator)
    client.query_sensors.return_value = ITSSensors(raw_body=_REAL_0x02, twin_temp=30.0)
    client.query_atw_unit_params.reset_mock()
    second = await _refresh(coordinator)

    client.query_atw_unit_params.assert_not_called()  # the probe was skipped
    assert first.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    assert _counters(second) == _counters(first)
    assert second.status.comp_total_run_hours == first.status.comp_total_run_hours
    assert second.status.comp_total_run_hours is not None
    # Counters only: never the stale 0x10 telemetry.
    assert second.status.pressure_h is None
    assert second.sensors is not None and second.sensors.twin_temp == 30.0
    assert coordinator.merge_snapshot.reused_subtypes == (0x0A, 0x10)


async def test_plain_ha_primary_never_latches_or_stores_a_source(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id="user@example.com:APPL1:plain-latch",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: False},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
    client = cls.return_value
    client.list_appliances.return_value = [{"applianceCode": "APPL1", "sn8": ATW_SN8}]
    client.query_status.return_value = _status(_frame(NORDIS, "0x01"))
    client.query_sensors.return_value = ITSSensors(raw_body=_frame(NORDIS, "0x02"))
    client.query_atw_unit_params.return_value = _frame(NORDIS, "0x10")
    client.query_atw_hmi_params.return_value = _frame(NORDIS, "0x0a")
    client.query_atw_silent.return_value = b""
    client.query_atw_eco.return_value = b""

    state = await _refresh(coordinator)  # a confirmed 0x10 would latch "poll"

    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    merge = coordinator.merge_snapshot
    assert (merge.counter_source, merge.counter_source_latched) == (None, False)
    assert "counter_source" not in entry.data


def test_plain_ha_primary_machine_never_takes_0x04_counters() -> None:
    """No 0x04 frame reaches plain HA-primary mode; if one did, no counters."""
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY, initial_sn8=ATW_SN8
    )
    rejected = ProbeOutcome(supported=False, requested=True)
    state = _poll(sm, HYUNDAI, received_at=_T0, with_0x10=False, unit_params=rejected)
    state = _push_energy(
        sm, state, _energy_frame(total_kwh=14154, thermal_kwh=32267, flags=0, outdoor=-6),
        _T0 + timedelta(seconds=5),
    )

    assert _counters(state) == (None, None)
    assert sm.merge_snapshot.counter_source is None


# -- #347: a pending push is compared with the poll start (#314 decision) -----------


def _poll_from(
    sm: AcquisitionHealthStateMachine, *, started: float, answered: datetime
) -> HeatPumpState:
    transition = sm.on_poll_complete(
        sn8=ATW_SN8,
        status=_status(_frame(HYUNDAI, "0x01")),
        sensors=ITSSensors(raw_body=_HYUNDAI_0x02),
        raw_frames={0x01: _frame(HYUNDAI, "0x01"), 0x02: _HYUNDAI_0x02},
        status_received_at=answered,
        probe_outcomes={0x10: ProbeOutcome(supported=False, requested=True)},
        poll_started_at=started,
    )
    assert transition.state is not None
    return transition.state


def _push_off(
    sm: AcquisitionHealthStateMachine, cached: HeatPumpState, *, mono: float, at: datetime
) -> None:
    transition, _ = sm.on_push_status(
        ITSStatus(raw_body=_zone1_off(_frame(HYUNDAI, "0x01"))),
        sn8=ATW_SN8, now=mono, cached_state=cached, received_at=at,
    )
    assert transition.state is not None


def test_a_push_after_the_poll_start_and_before_its_status_reply_wins() -> None:
    sm = _machine()
    state = _poll_from(sm, started=0.0, answered=_T0)
    # The next poll starts at 100.0 and its status reply comes at 103.0; the
    # push arrives at 101.0, between the two.
    _push_off(sm, state, mono=101.0, at=_T0 + timedelta(seconds=101))
    state = _poll_from(sm, started=100.0, answered=_T0 + timedelta(seconds=103))

    assert state.status.mode_name == "Off"
    assert state.status_source == "push"
    assert state.status_received_at == _T0 + timedelta(seconds=101)


def test_a_push_before_the_poll_start_loses() -> None:
    sm = _machine()
    state = _poll_from(sm, started=0.0, answered=_T0)
    _push_off(sm, state, mono=99.0, at=_T0 + timedelta(seconds=99))
    state = _poll_from(sm, started=100.0, answered=_T0 + timedelta(seconds=103))

    assert state.status.mode_name == "Heat"
    assert state.status_source == "poll"
    assert state.status_received_at == _T0 + timedelta(seconds=103)


def test_a_push_at_the_poll_start_instant_wins() -> None:
    """A tie (a frozen monotonic clock): the push can be newer than the reply."""
    sm = _machine()
    state = _poll_from(sm, started=0.0, answered=_T0)
    _push_off(sm, state, mono=100.0, at=_T0 + timedelta(seconds=100))
    state = _poll_from(sm, started=100.0, answered=_T0 + timedelta(seconds=100))

    assert state.status_source == "push"


def test_the_wall_clock_does_not_decide_the_order() -> None:
    """A wall clock that jumps back (NTP) must not change the monotonic order."""
    sm = _machine()
    state = _poll_from(sm, started=0.0, answered=_T0)
    # The push arrives after the poll start, but its wall time reads earlier
    # than the reply because the wall clock went back in between.
    _push_off(sm, state, mono=101.0, at=_T0 + timedelta(seconds=200))
    state = _poll_from(sm, started=100.0, answered=_T0 + timedelta(seconds=150))
    assert state.status_source == "push"

    sm = _machine()
    state = _poll_from(sm, started=0.0, answered=_T0)
    _push_off(sm, state, mono=99.0, at=_T0 + timedelta(seconds=200))
    state = _poll_from(sm, started=100.0, answered=_T0 + timedelta(seconds=150))
    assert state.status_source == "poll"


async def test_coordinator_poll_wins_over_a_push_from_before_the_poll(
    hass: HomeAssistant,
) -> None:
    """A push between polls is older than the next poll's start: the poll wins."""
    coordinator, client = _make_coordinator(hass, OPERATION_MODE_HA_PRIMARY, "before-poll")
    client.query_status.return_value = _status(_frame(HYUNDAI, "0x01"))
    client.query_sensors.return_value = ITSSensors(raw_body=_HYUNDAI_0x02)
    await _refresh(coordinator)
    push_status(coordinator, ITSStatus(raw_body=_zone1_off(_frame(HYUNDAI, "0x01"))))
    assert coordinator.data.status.mode_name == "Off"

    state = await _refresh(coordinator)

    assert state.status.mode_name == "Heat"
    assert state.status_source == "poll"


# -- #347: stored counter source restored after random restarts ---------------------


def _restart_sessions(
    seed: int,
    *,
    realistic_broker: bool = False,
    fallback_evidence: list[bool] | None = None,
) -> list[list[tuple[str, float | None, float | None]]]:
    """Drive several sessions of one unit; each restarts from the stored record.

    The record follows the coordinator: it holds the latched source after
    each step and is restored before each poll (the machine applies it once).
    The unit's 0x10 support can change between sessions (a cloud or firmware
    change), and the 0x02 template rate is random per session, including
    never (0x10 never asked). Each session starts with a retained replay on
    subscribe. With ``realistic_broker`` a retained replay is the latest
    frame the unit sent; otherwise it is any earlier frame. Returns the
    published counters of each session.

    ``fallback_evidence`` (optional) receives one value per session: True
    when the session saw what allows a stored "poll" to fall back to
    "push": a rejected 0x10, or ``UNDECIDED_POLLS_BEFORE_PUSH`` polls without
    a confirmed 0x10, the last of them after a live 0x04 frame.
    """
    from custom_components.iletcomfort.counter_source import Latched

    rng = random.Random(seed)
    supports_0x10 = rng.random() < 0.5
    below_0x10 = rng.random() < 0.5
    live_kwh = (5000 if below_0x10 else 7000) + rng.randrange(100)
    live_thermal = (20000 if below_0x10 else 30000) + rng.randrange(100)
    history = [(live_kwh - rng.randrange(1, 50), live_thermal - rng.randrange(1, 50))]
    stored: tuple[str, bool] | None = None
    sessions: list[list[tuple[str, float | None, float | None]]] = []
    at = _T0
    for _ in range(4):
        if rng.random() < 0.25:
            supports_0x10 = not supports_0x10
        sm = _machine()
        probe: bool | None = None
        template_rate = rng.choice((0.0, 0.3, 0.7, 1.0))
        published: list[tuple[str, float | None, float | None]] = []
        rejected = False
        unconfirmed_polls = 0
        live_seen = False
        evidence = False

        def remember() -> None:
            nonlocal stored
            state = sm.counter_source_state
            if isinstance(state, Latched):
                stored = (state.source, state.final)

        def poll() -> HeatPumpState:
            nonlocal probe, rejected, unconfirmed_polls, evidence
            if stored is not None:
                sm.on_counter_source_restored(
                    "poll" if stored[0] == "poll" else "push", final=stored[1]
                )
            requested = rng.random() < template_rate
            if requested and probe is None and rng.random() < 0.6:
                probe = supports_0x10
            reused = probe is True and not requested
            rejected = rejected or probe is False
            unconfirmed_polls = unconfirmed_polls + 1 if probe is None else 0
            evidence = evidence or rejected or (
                unconfirmed_polls >= UNDECIDED_POLLS_BEFORE_PUSH and live_seen
            )
            return _poll(
                sm, NORDIS, received_at=None if rng.random() < 0.2 else at,
                with_0x10=probe is True,
                unit_params=ProbeOutcome(supported=probe, requested=requested),
                unit_params_frame=(
                    mask_atw_unit_params_serial(_frame(NORDIS, "0x10")) if reused else None
                ),
                reused=reused,
            )

        state = poll()
        remember()
        published.append(("poll", *_counters(state)))
        kwh, thermal = history[-1] if realistic_broker else rng.choice(history)
        state = _push_retained(
            sm, state, _energy_frame(total_kwh=kwh, thermal_kwh=thermal, flags=0, outdoor=2)
        )
        remember()
        published.append(("retained", *_counters(state)))
        for _ in range(30):
            at += timedelta(seconds=rng.randrange(1, 60))
            action = rng.choice(("poll", "live", "retained", "status"))
            if action == "poll":
                state = poll()
            elif action == "live":
                live_kwh += rng.randrange(0, 3)
                live_thermal += rng.randrange(0, 5)
                history.append((live_kwh, live_thermal))
                live_seen = True
                state = _push_energy(
                    sm, state,
                    _energy_frame(
                        total_kwh=live_kwh, thermal_kwh=live_thermal, flags=0, outdoor=2
                    ),
                    at,
                )
            elif action == "retained":
                kwh, thermal = history[-1] if realistic_broker else rng.choice(history)
                state = _push_retained(
                    sm, state,
                    _energy_frame(total_kwh=kwh, thermal_kwh=thermal, flags=0, outdoor=2),
                )
            else:
                state = _push_status(sm, state, _frame(NORDIS, "0x01"), at)
            remember()
            published.append((action, *_counters(state)))
        sessions.append(published)
        if fallback_evidence is not None:
            fallback_evidence.append(evidence)
    return sessions


@functools.cache
def _cached_restart_sessions(
    seed: int, realistic_broker: bool
) -> tuple[list[list[tuple[str, float | None, float | None]]], list[bool]]:
    """``_restart_sessions`` with its fallback evidence, computed once per input.

    The run is deterministic for a seed, and three property tests read the same
    sessions, so they share one run. Callers must not change the result.
    """
    evidence: list[bool] = []
    sessions = _restart_sessions(
        seed, realistic_broker=realistic_broker, fallback_evidence=evidence
    )
    return sessions, evidence


def _counters_appear(published: list[tuple[str, float | None, float | None]]) -> bool:
    """True when a stored record never hides the counters for a whole session.

    After a live 0x04 frame and four more polls, a source has latched under
    every rule (an undecided probe takes "push" after three polls), so the
    last published counters are known.
    """
    actions = [step[0] for step in published]
    if "live" not in actions:
        return True
    after_live = actions[actions.index("live"):]
    if after_live.count("poll") < UNDECIDED_POLLS_BEFORE_PUSH + 1:
        return True
    return published[-1][1] is not None


def _sources(published: list[tuple[str, float | None, float | None]]) -> list[str]:
    """The source of each published counter pair, in order (see ``_one_source``)."""
    return [
        "poll" if (kwh, thermal) == _0x10_COUNTERS else "push"
        for _, kwh, thermal in published
        if kwh is not None or thermal is not None
    ]


def _at_most_one_poll_to_push_change(sources: list[str]) -> bool:
    """True when the sources change at most once, and only from poll to push."""
    changes = [(a, b) for a, b in zip(sources, sources[1:]) if a != b]
    return changes in ([], [("poll", "push")])


def _per_source_never_lower(published: list[tuple[str, float | None, float | None]]) -> bool:
    """True when the known values of each source never decrease, in order."""
    for source in ("poll", "push"):
        for index in (1, 2):
            values = [
                step[index]
                for step, tag in zip(
                    [step for step in published if step[1] is not None or step[2] is not None],
                    _sources(published),
                )
                if tag == source and step[index] is not None
            ]
            if values != sorted(values):
                return False
    return True


def test_restored_sources_never_lower_or_switch_counters_within_a_session() -> None:
    """(f) Random restarts with stored records: each session is monotonic, one source."""
    failing = [
        seed
        for seed in range(300)
        for broker in (False, True)
        if not all(
            _monotonic(session) and _one_source(session) and _counters_appear(session)
            for session in _cached_restart_sessions(seed, broker)[0]
        )
    ]
    assert failing == []


def _poll_to_push_only_with_evidence(
    sessions: list[list[tuple[str, float | None, float | None]]], evidence: list[bool]
) -> bool:
    """True when the source changes at most once, poll -> push, with evidence.

    The change is allowed only when a session after the last session that
    published poll counters (up to and including the first session that
    publishes push counters) saw a rejected 0x10 or the undecided polls with
    live frames, so a stored "poll" fell back for a reason.
    """
    sources = _sources([step for session in sessions for step in session])
    if not _at_most_one_poll_to_push_change(sources):
        return False
    last_poll: int | None = None
    for index, session in enumerate(sessions):
        tags = set(_sources(session))
        if "push" in tags and last_poll is not None:
            return any(evidence[last_poll + 1 : index + 1])
        if "poll" in tags:
            last_poll = index
    return True


def test_the_source_changes_at_most_once_across_restarts_poll_to_push() -> None:
    """Across sessions only a poll->push fallback with evidence may change the source."""
    failing = []
    for seed in range(300):
        for broker in (False, True):
            sessions, evidence = _cached_restart_sessions(seed, broker)
            if not _poll_to_push_only_with_evidence(sessions, evidence):
                failing.append((seed, broker))
    assert failing == []


def test_a_realistic_broker_never_lowers_a_counter_across_restarts() -> None:
    """A retained replay is the latest frame: each source only rises across sessions.

    The one poll->push fallback can start the push values below the earlier
    0x10 values (two different meters); per source the values never drop.
    """
    failing = [
        seed
        for seed in range(300)
        if not _per_source_never_lower(
            [
                step
                for session in _cached_restart_sessions(seed, True)[0]
                for step in session
            ]
        )
    ]
    assert failing == []


def test_the_restart_sessions_exercise_every_stored_record() -> None:
    """The property test above restores each kind of stored record."""
    from custom_components.iletcomfort.counter_source import Latched

    kinds: set[tuple[str, bool]] = set()
    original = AcquisitionHealthStateMachine.on_counter_source_restored

    def spy(self, source, *, final):  # type: ignore[no-untyped-def]
        if not isinstance(self.counter_source_state, Latched):
            kinds.add((source, final))
        return original(self, source, final=final)

    with patch.object(AcquisitionHealthStateMachine, "on_counter_source_restored", spy):
        for seed in range(300):
            _restart_sessions(seed)
    assert kinds == {("poll", True), ("push", True), ("push", False)}
