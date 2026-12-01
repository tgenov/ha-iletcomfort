"""A retained MQTT 0x04 frame never lowers an energy counter in use (#334).

A broker replay (MQTT ``retain=True``) of an older 0x04 frame lowered both
counters on #129 (14154 / 32267 -> 14151 / 32260 kWh). The narrow rule: a
*retained* frame whose counter is lower than the counter in use keeps the
counter in use (each counter on its own); its flags and t4 still apply. A
live frame is unchanged, so a real meter reset still shows.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from unittest.mock import patch

from homeassistant.core import HomeAssistant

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
from custom_components.iletcomfort.protocols.snapshot import (
    guard_retained_energy_counters,
)

ATW_SN8 = "171H120F"
_CORPUS = {
    case["id"]: case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
}
HYUNDAI = "atw_hyundai_25byte_e8_fault_push_issue129"
NORDIS = "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132"
NORDIS_0x10_TOTAL_KWH = 6463
_T0 = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)
_TEMPLATE_0x02 = bytes.fromhex(
    "02" + "0003280000000003280000000003280000000003280000000003280000000003280000"
)


def _frame(case_id: str, subtype: str) -> bytes:
    return bytes.fromhex(_CORPUS[case_id]["frames"][subtype].replace(",", ""))


def _energy(total: int, thermal: int, *, flags: int = 0x00, outdoor: int = 2) -> bytes:
    body = bytearray(_frame(HYUNDAI, "0x04"))
    body[1] = flags
    body[2:6] = total.to_bytes(4, "big")
    body[6:10] = thermal.to_bytes(4, "big")
    body[10] = outdoor & 0xFF
    return bytes(body)


def _poll(
    sm: AcquisitionHealthStateMachine,
    case_id: str,
    *,
    at: datetime,
    with_0x10: bool,
    unit_params: ProbeOutcome | None = None,
) -> HeatPumpState:
    raw = _frame(case_id, "0x01")
    status = get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=raw))
    frames: dict[int, bytes] = {0x01: raw, 0x02: _TEMPLATE_0x02}
    if with_0x10:
        frames[0x10] = _frame(case_id, "0x10")
    transition = sm.on_poll_complete(
        sn8=ATW_SN8,
        status=status,
        sensors=ITSSensors(raw_body=_TEMPLATE_0x02),
        raw_frames=frames,
        status_received_at=at,
        probe_outcomes={
            0x10: unit_params or ProbeOutcome(supported=with_0x10, requested=True)
        },
    )
    assert transition.state is not None
    return transition.state


def _push(
    sm: AcquisitionHealthStateMachine,
    state: HeatPumpState,
    body: bytes,
    *,
    retained: bool,
    at: datetime,
) -> HeatPumpState:
    transition = sm.on_push_energy(
        body,
        sn8=ATW_SN8,
        now=0.0,
        cached_state=state,
        received_at=None if retained else at,
        retained=retained,
    )
    assert transition.state is not None
    return transition.state


def _phone_app() -> AcquisitionHealthStateMachine:
    return AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=ATW_SN8
    )


# -- the pure helper ---------------------------------------------------------------


def test_helper_marks_only_lower_counters_invalid() -> None:
    frame = _energy(14151, 32300)
    guarded, ignored = guard_retained_energy_counters(
        frame, total_kwh=14154, total_thermal_kwh=32267
    )
    assert ignored == (("total_kwh", 14151, 14154),)
    assert guarded[2:6] == b"\xff\xff\xff\xff"  # invalid: the merge keeps the old one
    assert guarded[6:10] == frame[6:10]  # higher: applies
    assert guarded[:2] == frame[:2] and guarded[10:] == frame[10:]


def test_helper_without_a_counter_in_use_changes_nothing() -> None:
    frame = _energy(14151, 32260)
    guarded, ignored = guard_retained_energy_counters(
        frame, total_kwh=None, total_thermal_kwh=None
    )
    assert guarded == frame and ignored == ()


# -- phone app mode ----------------------------------------------------------------


def test_phone_app_retained_lower_counters_are_ignored_flags_and_t4_apply() -> None:
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (14154, 32267)

    state = _push(
        sm, state, _energy(14151, 32260, flags=0x11, outdoor=-3), retained=True, at=_T0
    )

    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (14154, 32267)
    assert state.ibh_running is True
    assert state.sensors is not None and state.sensors.t4_temp == -3.0
    # A later rebuild (a 0x01 status push) keeps the guarded value.
    transition, _ = sm.on_push_status(
        ITSStatus(raw_body=_frame(HYUNDAI, "0x01")),
        sn8=ATW_SN8,
        now=0.0,
        cached_state=state,
        received_at=_T0 + timedelta(seconds=30),
    )
    assert transition.state is not None
    assert transition.state.status.total_kwh == 14154
    assert transition.state.status.total_thermal_kwh == 32267


def test_retained_frame_guards_each_counter_on_its_own() -> None:
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    state = _push(sm, state, _energy(14151, 32270), retained=True, at=_T0)
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (14154, 32270)


def test_retained_higher_counters_apply() -> None:
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    state = _push(sm, state, _energy(14160, 32280), retained=True, at=_T0)
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (14160, 32280)


def test_live_lower_counters_still_apply_after_a_guarded_replay() -> None:
    """The guard blocks only retained frames: a following live lower value applies."""
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    state = _push(sm, state, _energy(14151, 32260), retained=True, at=_T0)
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (14154, 32267)
    state = _push(sm, state, _energy(12, 30), retained=False, at=_T0)
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (12, 30)


def test_guarded_replay_without_merged_state_then_live_sentinel_keeps_the_value() -> None:
    """The merged state holds the guard's sentinel when it had no previous value."""
    sm = _phone_app()
    state = _poll(sm, NORDIS, at=_T0, with_0x10=True)
    state = _push(
        sm, state, _energy(NORDIS_0x10_TOTAL_KWH - 9, 1), retained=True, at=_T0
    )
    # A live frame whose total counter is the invalid sentinel.
    live = bytearray(_energy(0, 50))
    live[2:6] = b"\xff\xff\xff\xff"
    state = _push(sm, state, bytes(live), retained=False, at=_T0)
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    assert state.status.total_thermal_kwh == 50


def test_raw_frames_0x04_stays_the_literal_retained_frame() -> None:
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    replay = _energy(14151, 32260)
    state = _push(sm, state, replay, retained=True, at=_T0)
    assert state.raw_frames[0x04] == replay


def test_the_guard_is_recorded_for_diagnostics() -> None:
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    assert sm.energy_counter_guard is None
    seen_at = _T0 + timedelta(minutes=5)
    sm.on_push_energy(
        _energy(14151, 32270), sn8=ATW_SN8, now=0.0, cached_state=state,
        received_at=None, retained=True, observed_at=seen_at,
    )
    assert sm.energy_counter_guard == (("total_kwh",), seen_at)


def test_phone_app_retained_frame_never_lowers_the_setup_0x10_counter() -> None:
    sm = _phone_app()
    state = _poll(sm, NORDIS, at=_T0, with_0x10=True)
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    state = _push(
        sm, state, _energy(NORDIS_0x10_TOTAL_KWH - 9, 1), retained=True, at=_T0
    )
    assert state.status.total_kwh == NORDIS_0x10_TOTAL_KWH
    transition, _ = sm.on_push_status(
        ITSStatus(raw_body=_frame(NORDIS, "0x01")),
        sn8=ATW_SN8,
        now=0.0,
        cached_state=state,
        received_at=_T0 + timedelta(seconds=30),
    )
    assert transition.state is not None
    assert transition.state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


def test_the_ignored_values_are_logged_at_debug_with_the_retain_flag() -> None:
    sm = _phone_app()
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    transition = sm.on_push_energy(
        _energy(14151, 32260),
        sn8=ATW_SN8,
        now=0.0,
        cached_state=state,
        received_at=None,
        retained=True,
    )
    messages = [msg for level, msg in transition.log_events if level == logging.DEBUG]
    assert any(
        "retain=True" in msg and "14151" in msg and "14154" in msg for msg in messages
    )
    assert any("32260" in msg and "32267" in msg for msg in messages)


# -- HA-primary mode with the push counter source ---------------------------------


def test_combined_push_source_ignores_a_retained_lower_counter_across_polls() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY, initial_sn8=ATW_SN8, primary_push=True
    )
    never_asked = ProbeOutcome(supported=None, requested=False)
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False, unit_params=never_asked)
    state = _push(sm, state, _energy(7000, 9000), retained=False, at=_T0)  # latches push
    state = _push(sm, state, _energy(6990, 8990, flags=0x10), retained=True, at=_T0)
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (7000, 9000)
    assert state.ibh_running is True

    state = _poll(
        sm, HYUNDAI, at=_T0 + timedelta(seconds=60), with_0x10=False,
        unit_params=never_asked,
    )
    assert (state.status.total_kwh, state.status.total_thermal_kwh) == (7000, 9000)


def test_poll_source_skips_the_guard_and_its_log() -> None:
    """On the "poll" source 0x04 counters never apply, so nothing is "ignored"."""
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY, initial_sn8=ATW_SN8, primary_push=True
    )
    state = _poll(sm, NORDIS, at=_T0, with_0x10=True)  # latches "poll"
    transition = sm.on_push_energy(
        _energy(1, 1), sn8=ATW_SN8, now=0.0, cached_state=state,
        received_at=None, retained=True,
    )
    assert transition.log_events == ()
    assert sm.energy_counter_guard is None
    assert transition.state is not None
    assert transition.state.status.total_kwh == NORDIS_0x10_TOTAL_KWH


# -- the coordinator passes the MQTT retain flag ------------------------------------


async def test_coordinator_passes_the_retain_flag(hass: HomeAssistant) -> None:
    """The client's retain flag reaches the health machine (push-client seam)."""
    from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.iletcomfort.const import (
        CONF_APPLIANCE_CODE,
        CONF_OPERATION_MODE,
        CONF_REGION,
        DOMAIN,
        REGION_US,
    )
    from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
    from tests.push_helpers import start_fake_push

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id="user@example.com:APPL1:retain-flag",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP},
        version=2,
    )
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = {"sn8": ATW_SN8}
    callbacks = await start_fake_push(coordinator)
    with (
        patch.object(
            AcquisitionHealthStateMachine, "on_push_energy", autospec=True
        ) as on_push,
        patch.object(ILetComfortCoordinator, "_apply_transition"),
    ):
        callbacks["on_energy"](_energy(1, 1), True)
        callbacks["on_energy"](_energy(2, 2), False)
        await hass.async_block_till_done()
    assert [call.kwargs["retained"] for call in on_push.call_args_list] == [True, False]


def test_diagnostics_show_the_guard() -> None:
    from custom_components.iletcomfort.diagnostics import (
        energy_counter_guard_diagnostics,
    )

    sm = _phone_app()
    assert energy_counter_guard_diagnostics(sm) is None
    state = _poll(sm, HYUNDAI, at=_T0, with_0x10=False)
    state = _push(sm, state, _energy(14154, 32267), retained=False, at=_T0)
    sm.on_push_energy(
        _energy(14151, 32260), sn8=ATW_SN8, now=0.0, cached_state=state,
        received_at=None, retained=True, observed_at=_T0,
    )
    assert energy_counter_guard_diagnostics(sm) == {
        "fields": ["total_kwh", "total_thermal_kwh"],
        "at": _T0.isoformat(),
    }
