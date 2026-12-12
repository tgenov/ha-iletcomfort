"""Framework-independent event-sequence tests for acquisition & health (#112)."""

from __future__ import annotations

import logging
from datetime import UTC

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.const import (
    MQTT_STATUS_STALE_AFTER,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
)
from custom_components.iletcomfort.health import (
    OFFLINE_REPAIR_THRESHOLD,
    SUSTAINED_FAILURE_THRESHOLD,
    AcquisitionHealthStateMachine,
)
from custom_components.iletcomfort.protocols import build_snapshot, get_adapter


def _status(mode: int = 1, temp: int = 45, raw: bytes = b"\x01\x01\x01\x46\x55\x2d") -> ITSStatus:
    return ITSStatus(mode=mode, set_temperature=temp, raw_body=raw)


def _sensors(t4: float = 12.0, raw: bytes = b"\x02" + bytes(49)) -> ITSSensors:
    return ITSSensors(t4_temp=t4, raw_body=raw)


def test_per_query_cache_fallback_warning_escalation_and_recovery() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_HA_PRIMARY)
    err = RuntimeError("cloud 502")

    # Below threshold: DEBUG only.
    for i in range(1, SUSTAINED_FAILURE_THRESHOLD):
        t = sm.record_query_result("status", succeeded=False, error=err)
        assert t.health.status_degraded is True
        assert t.health.status_fail_streak == i
        assert t.log_events[0][0] == logging.DEBUG

    # Exactly at threshold: single WARNING.
    t_warn = sm.record_query_result("status", succeeded=False, error=err)
    assert t_warn.health.status_fail_streak == SUSTAINED_FAILURE_THRESHOLD
    assert t_warn.log_events[0][0] == logging.WARNING

    # Beyond threshold: back to DEBUG (no log flood).
    t_beyond = sm.record_query_result("status", succeeded=False, error=err)
    assert t_beyond.health.status_fail_streak == SUSTAINED_FAILURE_THRESHOLD + 1
    assert t_beyond.log_events[0][0] == logging.DEBUG

    # Recovery after sustained warning: single INFO breadcrumb.
    t_rec = sm.record_query_result("status", succeeded=True)
    assert t_rec.health.status_degraded is False
    assert t_rec.health.status_fail_streak == 0
    assert t_rec.log_events[0][0] == logging.INFO

    # Transient blip below threshold recovers silently.
    sm.record_query_result("sensors", succeeded=False, error=err)
    t_quiet = sm.record_query_result("sensors", succeeded=True)
    assert t_quiet.health.sensors_degraded is False
    assert t_quiet.log_events == ()


def test_offline_repair_create_and_clear_transitions() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_HA_PRIMARY)
    err = RuntimeError("offline")
    status, sensors = _status(), _sensors()

    for poll in range(1, OFFLINE_REPAIR_THRESHOLD):
        sm.record_query_result("status", succeeded=False, error=err)
        sm.record_query_result("sensors", succeeded=False, error=err)
        t = sm.on_poll_complete(sn8=None, status=status, sensors=sensors, raw_frames={})
        assert t.repair_action is None
        assert t.health.repair_issued is False
        assert t.health.consecutive_both_degraded == poll

    # Reaching threshold creates Repair card once.
    sm.record_query_result("status", succeeded=False, error=err)
    sm.record_query_result("sensors", succeeded=False, error=err)
    t_create = sm.on_poll_complete(sn8=None, status=status, sensors=sensors, raw_frames={})
    assert t_create.repair_action == "create"
    assert t_create.health.repair_issued is True

    # Subsequent degraded poll does not re-create.
    t_stay = sm.on_poll_complete(sn8=None, status=status, sensors=sensors, raw_frames={})
    assert t_stay.repair_action is None
    assert t_stay.health.repair_issued is True

    # First poll where either query succeeds clears Repair card.
    sm.record_query_result("status", succeeded=True)
    t_clear = sm.on_poll_complete(sn8=None, status=status, sensors=sensors, raw_frames={})
    assert t_clear.repair_action == "delete"
    assert t_clear.health.repair_issued is False
    assert t_clear.health.consecutive_both_degraded == 0


def test_profile_change_invalidates_cached_state_and_resets_capabilities() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_HA_PRIMARY)
    sm.on_poll_complete(sn8=None, status=_status(mode=1, temp=48), sensors=_sensors(), raw_frames={})
    assert sm.last_on_state == (1, 48)

    # Same profile -> no reset.
    t_same = sm.on_profile_check(None)
    assert t_same.reset_capabilities is False
    assert sm.last_on_state == (1, 48)

    # Discovered ATW profile -> invalidates last_on_state and requests capability reset.
    t_changed = sm.on_profile_check("171H120F")
    assert t_changed.reset_capabilities is True
    assert sm.last_on_state is None
    assert sm.atw_energy_notify is None


def test_phone_app_coexistence_transport_liveness_and_freshness_are_distinct() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    assert sm.policy.allows_background_polling is False
    assert sm.policy.allows_writes is False

    # Initial poll snapshot from setup.
    initial = build_snapshot(get_adapter(None), _status(temp=40), _sensors(t4=14.0), {})

    # Broker connects: transport is live, watchdog scheduled, polling stays disabled.
    t_conn = sm.on_push_connected(
        True, sn8=None, cached_state=initial, last_update_success=True
    )
    assert t_conn.disable_polling is True
    assert t_conn.watchdog_action == "schedule"
    assert t_conn.health.mqtt_transport_connected is True

    # Status push arrives: retains cached sensors (t4=14.0) while updating status.
    t_push, _ = sm.on_push_status(
        _status(temp=52), sn8=None, now=100.0, cached_state=initial
    )
    assert t_push.publish_state is True
    assert t_push.state is not None
    assert t_push.state.sensors.t4_temp == 14.0
    assert t_push.state.status.set_temperature == 52
    assert t_push.health.mqtt_transport_connected is True
    assert t_push.health.mqtt_status_fresh is True

    # Freshness check before expiry keeps transport & freshness healthy.
    t_ok = sm.on_freshness_check(
        sn8=None, now=100.0 + MQTT_STATUS_STALE_AFTER - 10, push_enabled=True
    )
    assert t_ok.update_error is None
    assert t_ok.watchdog_action == "schedule"
    assert t_ok.health.mqtt_transport_connected is True
    assert t_ok.health.mqtt_status_fresh is True

    # Freshness expires while MQTT transport is STILL connected (distinct signals!).
    t_stale = sm.on_freshness_check(
        sn8=None, now=100.0 + MQTT_STATUS_STALE_AFTER, push_enabled=True
    )
    assert t_stale.update_error == "MQTT device status heartbeat expired"
    assert t_stale.health.mqtt_transport_connected is True
    assert t_stale.health.mqtt_status_fresh is False

    # Broker disconnect: transport False, polling stays disabled, never falls back.
    t_disc = sm.on_push_connected(
        False, sn8=None, cached_state=t_push.state, last_update_success=False
    )
    assert t_disc.disable_polling is True
    assert t_disc.watchdog_action == "cancel"
    assert t_disc.update_error == "MQTT push disconnected in phone app mode"
    assert t_disc.health.mqtt_transport_connected is False
    assert t_disc.health.mqtt_status_fresh is False
    assert t_disc.health.last_push_status_at is None

    # Reconnect clears unavailable state by republishing cached snapshot.
    t_reconn = sm.on_push_connected(
        True, sn8=None, cached_state=t_push.state, last_update_success=False
    )
    assert t_reconn.publish_state is True
    assert t_reconn.state is t_push.state
    assert t_reconn.disable_polling is True


def test_push_before_initial_snapshot_is_ignored_without_publishing() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    t_push, _ = sm.on_push_status(_status(), sn8=None, now=50.0, cached_state=None)
    assert t_push.publish_state is False
    assert t_push.state is None
    assert t_push.health.last_push_status_at == 50.0


def test_atw_skips_periodic_status_heartbeat_watchdog() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8="171H120F"
    )
    t_conn = sm.on_push_connected(
        True, sn8="171H120F", cached_state=None, last_update_success=True
    )
    assert t_conn.watchdog_action == "cancel"
    assert t_conn.health.mqtt_status_fresh is None

    # Status and energy pushes record push activity, but mqtt_status_fresh stays
    # None when periodic status-heartbeat tracking does not apply (#385).
    t_status, _ = sm.on_push_status(
        _status(), sn8="171H120F", now=100.0, cached_state=None
    )
    assert t_status.watchdog_action == "cancel"
    assert t_status.health.last_push_status_at == 100.0
    assert t_status.health.mqtt_status_fresh is None

    t_energy = sm.on_push_energy(
        bytes([0x04]) + bytes(20), sn8="171H120F", now=120.0, cached_state=None
    )
    assert t_energy.watchdog_action == "cancel"
    assert t_energy.health.last_push_status_at == 120.0
    assert t_energy.health.mqtt_status_fresh is None

    t_check = sm.on_freshness_check(
        sn8="171H120F", now=99999.0, push_enabled=True
    )
    assert t_check.update_error is None
    assert t_check.watchdog_action is None
    assert t_check.health.mqtt_status_fresh is None

    t_disc = sm.on_push_connected(
        False, sn8="171H120F", cached_state=None, last_update_success=True
    )
    assert t_disc.health.mqtt_status_fresh is None

    t_fail = sm.on_push_start_failed(sn8="171H120F")
    assert t_fail.health.mqtt_status_fresh is None


def test_profile_change_to_non_heartbeat_dialect_clears_mqtt_status_fresh() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    t_push, _ = sm.on_push_status(_status(), sn8=None, now=10.0, cached_state=None)
    assert t_push.health.mqtt_status_fresh is True

    t_profile = sm.on_profile_check("171H120F")
    assert t_profile.reset_capabilities is True
    assert t_profile.health.mqtt_status_fresh is None


def test_combined_mode_keeps_mqtt_status_fresh_none() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY,
        initial_sn8="171H120F",
        primary_push=True,
    )
    t_status, _ = sm.on_push_status(
        _status(), sn8="171H120F", now=10.0, cached_state=None
    )
    assert t_status.health.last_push_status_at == 10.0
    assert t_status.health.mqtt_status_fresh is None

    t_energy = sm.on_push_energy(
        bytes([0x04]) + bytes(20), sn8="171H120F", now=20.0, cached_state=None
    )
    assert t_energy.health.last_push_status_at == 20.0
    assert t_energy.health.mqtt_status_fresh is None

    t_fail = sm.on_push_start_failed(sn8="171H120F")
    assert t_fail.health.mqtt_status_fresh is None


def test_push_start_failed_stopped_and_ha_primary_mode_gating() -> None:
    # Phone-app coexistence: startup failure disables polling and sets error.
    sm_phone = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    t_fail = sm_phone.on_push_start_failed()
    assert t_fail.disable_polling is True
    assert t_fail.watchdog_action == "cancel"
    assert t_fail.update_error == "MQTT push failed to start in phone app mode"
    assert t_fail.health.mqtt_transport_connected is False
    assert t_fail.health.mqtt_status_fresh is False

    # Stop resets MQTT link and freshness signals back to None.
    t_stop = sm_phone.on_push_stopped()
    assert t_stop.watchdog_action == "cancel"
    assert t_stop.health.mqtt_transport_connected is None
    assert t_stop.health.mqtt_status_fresh is None
    assert t_stop.health.last_push_status_at is None

    # HA primary mode: push events never disable polling or emit phone-app errors.
    sm_ha = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_HA_PRIMARY)
    t_ha_conn = sm_ha.on_push_connected(
        False, sn8=None, cached_state=None, last_update_success=True
    )
    assert t_ha_conn.disable_polling is False
    assert t_ha_conn.update_error is None
    assert t_ha_conn.health.mqtt_transport_connected is False

    t_ha_fail = sm_ha.on_push_start_failed()
    assert t_ha_fail.disable_polling is False
    assert t_ha_fail.update_error is None


def test_push_energy_atw_merge_non_atw_ignore_and_poll_supersede() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8="171H120F"
    )
    atw_initial = build_snapshot(
        get_adapter("171H120F"), _status(temp=35), _sensors(t4=10.0), {}
    )
    # 0x04 energy payload (min 15 bytes): subtype 0x04 + data.
    energy_body = bytes([0x04] + [0] * 14)

    # ATW accepts 0x04, merges energy notify, and publishes updated snapshot.
    t_atw = sm.on_push_energy(
        energy_body, sn8="171H120F", now=200.0, cached_state=atw_initial
    )
    assert t_atw.publish_state is True
    assert t_atw.state is not None
    assert t_atw.health.last_push_status_at == 200.0
    assert sm.atw_energy_notify == energy_body

    # Subsequent poll supersedes pushed 0x04 energy state.
    sm.on_poll_complete(
        sn8="171H120F", status=_status(temp=35), sensors=_sensors(t4=10.0), raw_frames={}
    )
    assert sm.atw_energy_notify is None

    # Non-ATW (STANDARD) ignores 0x04 payload while still updating push activity.
    std_initial = build_snapshot(get_adapter(None), _status(), _sensors(), {})
    t_std = sm.on_push_energy(
        energy_body, sn8=None, now=300.0, cached_state=std_initial
    )
    assert t_std.publish_state is False
    assert t_std.health.last_push_status_at == 300.0


def test_push_energy_with_another_subtype_is_not_applied_with_the_selected_rules() -> None:
    """A push energy frame applies only with its own dialect's rules (#360).

    ``is_push_energy_frame`` routes a frame when any dialect has rules for its
    subtype. A frame of another dialect (here a fake rule for 0x09) must not be
    stored under the selected dialect's subtype (ATW 0x04) or merged with its
    rules. It still counts as push activity, as a frame on a dialect without
    rules does, and it is logged at DEBUG.
    """
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8="171H120F"
    )
    initial = build_snapshot(
        get_adapter("171H120F"), _status(temp=35), _sensors(t4=10.0), {}
    )
    foreign = bytes([0x09] + [0] * 14)

    from datetime import datetime

    t_foreign = sm.on_push_energy(
        foreign,
        sn8="171H120F",
        now=200.0,
        cached_state=initial,
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert t_foreign.publish_state is False
    assert t_foreign.state is None
    assert t_foreign.health.last_push_status_at == 200.0
    assert sm.atw_energy_notify is None
    assert [level for level, _ in t_foreign.log_events] == [logging.DEBUG]
    assert "0x09" in t_foreign.log_events[0][1]

    # An ATW 0x04 frame still applies as before. This call gives no
    # received_at, so energy_received_at stays None: the foreign frame
    # did not set it.
    energy_body = bytes([0x04] + [0] * 14)
    t_atw = sm.on_push_energy(
        energy_body, sn8="171H120F", now=300.0, cached_state=initial
    )
    assert t_atw.publish_state is True
    assert t_atw.state is not None
    assert t_atw.state.energy_received_at is None
    assert t_atw.log_events == ()
    assert sm.atw_energy_notify == energy_body


def test_transition_emits_persist_counter_source_and_observed_status_intents() -> None:
    """Transitions carry explicit persistence and status-observation intents."""
    from datetime import datetime

    from custom_components.iletcomfort.protocols import ProbeOutcome

    # Combined mode: poll latching a counter source sets persist_counter_source=True.
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_HA_PRIMARY,
        initial_sn8="171H120F",
        primary_push=True,
    )
    t_poll = sm.on_poll_complete(
        sn8="171H120F",
        status=_status(),
        sensors=_sensors(),
        raw_frames={},
        probe_outcomes={0x10: ProbeOutcome(supported=True, requested=True)},
    )
    assert t_poll.persist_counter_source is True

    # Live 0x04 energy push in combined mode also signals persistence.
    energy_body = bytes([0x04] + [0] * 14)
    t_energy = sm.on_push_energy(
        energy_body,
        sn8="171H120F",
        now=100.0,
        cached_state=t_poll.state,
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert t_energy.persist_counter_source is True

    # Pushed 0x01 status publishes and carries observed_status for capability latching.
    t_status, decoded = sm.on_push_status(
        _status(mode=4),
        sn8="171H120F",
        now=110.0,
        cached_state=t_poll.state,
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert t_status.publish_state is True
    assert t_status.observed_status is decoded

    # Without cached_state, no state is published and observed_status stays None.
    t_noop, _ = sm.on_push_status(
        _status(mode=4),
        sn8="171H120F",
        now=120.0,
        cached_state=None,
    )
    assert t_noop.publish_state is False
    assert t_noop.observed_status is None


def test_policy_provider_keeps_transition_health_and_combined_mode_in_sync() -> None:
    """Shared SessionPolicy via policy_provider updates transition.health immediately (#514)."""
    from custom_components.iletcomfort.session import SessionPolicy

    current = [SessionPolicy(operation_mode=OPERATION_MODE_HA_PRIMARY)]
    sm = AcquisitionHealthStateMachine(
        primary_push=True,
        policy_provider=lambda: current[0],
    )
    assert sm.combined_mode is True
    assert sm.health.operation_mode == OPERATION_MODE_HA_PRIMARY

    # Flip the external policy without reading sm.health first: the next
    # transition must still carry the updated operation_mode.
    current[0] = SessionPolicy(operation_mode=OPERATION_MODE_PHONE_APP)
    assert sm.combined_mode is False
    transition = sm.on_link_outage_cleared()
    assert transition.health.operation_mode == OPERATION_MODE_PHONE_APP
    assert sm.health.operation_mode == OPERATION_MODE_PHONE_APP

