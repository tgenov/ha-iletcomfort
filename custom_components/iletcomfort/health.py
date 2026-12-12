"""Framework-independent acquisition and health state machine (#112, #513).

Models polling and MQTT push acquisition events, per-query cache fallback,
sustained-warning escalation, recovery breadcrumbs, offline Repair transitions,
profile-change cache invalidation, MQTT transport liveness vs device-status
freshness, and operation-mode policy (HA primary vs phone-app coexistence).

Combined-mode multi-source telemetry merging, counter-source latching,
``EnergyLedger`` tracking, and 3-poll contradiction guards are delegated to
:mod:`.telemetry_merge`.

Zero Home Assistant dependencies: produces immutable :class:`HealthSnapshot`
projections and :class:`AcquisitionTransition` side-effect directives that the
Home Assistant coordinator publishes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from .const import (
    DEFAULT_OPERATION_MODE,
    MQTT_STATUS_STALE_AFTER,
    PUSH_OUTAGE_GRACE_SECONDS,
)
from .protocols import (
    HeatPumpState,
    ProbeOutcome,
    ProtocolAdapter,
    get_adapter,
)
from .protocols.its import ITSSensors, ITSStatus
from .protocols.push_energy import CounterGuard
from .session import SessionPolicy
from .telemetry_merge import (
    ENERGY_FLAG_CONTRADICTION_THRESHOLD,
    CombinedTelemetryMerger,
    CounterSourceState,
    LatchedSource,
    MergeSnapshot,
)

# Number of consecutive polls in which both status and sensors fall back to
# cache before surfacing a "device appears offline" Repair card (~5 min at 60s).
OFFLINE_REPAIR_THRESHOLD = 5

# Number of consecutive polls a single query (status or sensors) must fall back
# to cache before escalating from DEBUG to a single WARNING (issue #44).
SUSTAINED_FAILURE_THRESHOLD = 5

QueryKind = Literal["status", "sensors"]
RepairAction = Literal["create", "delete"]
WatchdogAction = Literal["schedule", "cancel"]


@dataclass(frozen=True)
class HealthSnapshot:
    """Public, immutable projection of acquisition and link health (#112).

    Consumed by diagnostics and tests instead of private coordinator fields.
    ``mqtt_transport_connected`` (broker link liveness) and ``mqtt_status_fresh``
    (end-to-end device status heartbeat) are intentionally distinct signals.
    """

    operation_mode: str = DEFAULT_OPERATION_MODE
    status_degraded: bool = False
    sensors_degraded: bool = False
    status_fail_streak: int = 0
    sensors_fail_streak: int = 0
    consecutive_both_degraded: int = 0
    repair_issued: bool = False
    mqtt_transport_connected: bool | None = None
    mqtt_status_fresh: bool | None = None
    last_push_status_at: float | None = None


@dataclass(frozen=True)
class AcquisitionTransition:
    """Immutable transition returned by :class:`AcquisitionHealthStateMachine`.

    Describes the resulting :class:`HealthSnapshot` and any framework side
    effects the coordinator adapter should publish.
    """

    health: HealthSnapshot
    state: HeatPumpState | None = None
    publish_state: bool = False
    update_error: str | None = None
    disable_polling: bool = False
    repair_action: RepairAction | None = None
    watchdog_action: WatchdogAction | None = None
    log_events: tuple[tuple[int, str], ...] = ()
    reset_capabilities: bool = False
    persist_counter_source: bool = False
    observed_status: ITSStatus | None = None


_UNSET = object()


class AcquisitionHealthStateMachine:
    """Pure state machine for snapshot acquisition and device/link health (#112)."""

    def __init__(
        self,
        *,
        operation_mode: str = DEFAULT_OPERATION_MODE,
        initial_sn8: str | None = None,
        primary_push: bool = False,
        policy_provider: Callable[[], SessionPolicy] | None = None,
    ) -> None:
        self._local_policy = SessionPolicy(operation_mode=operation_mode)
        self._policy_provider = policy_provider
        # The owner asked for MQTT push in HA-primary mode ("Also receive MQTT
        # push", #312). Requested, not running: the merge rules must not
        # change during an outage or the hourly retry after a failed start.
        self._primary_push = primary_push
        self._health = HealthSnapshot(operation_mode=self.policy.operation_mode)
        self._last_adapter: ProtocolAdapter = get_adapter(initial_sn8)
        self._last_on_state: tuple[int, int] | None = None
        # Combined-mode multi-source telemetry merger (#513).
        self._merger = CombinedTelemetryMerger()
        # Phone app mode (#368): monotonic time of the first disconnect of
        # the current MQTT outage (None while connected or without a clock).
        self._push_down_since: float | None = None

    @property
    def primary_push_requested(self) -> bool:
        """True when the owner opted into HA-primary MQTT push (#312, #514)."""
        return self._primary_push

    @property
    def _regular_polling(self) -> bool:
        """True in HA-primary mode, where the poll runs every interval."""
        return self.policy.allows_background_polling

    @property
    def combined_mode(self) -> bool:
        """True in HA-primary mode with MQTT push requested (combined mode)."""
        return self._regular_polling and self._primary_push

    @property
    def _combined(self) -> bool:
        return self.combined_mode

    @property
    def policy(self) -> SessionPolicy:
        return (
            self._policy_provider()
            if self._policy_provider is not None
            else self._local_policy
        )

    def set_operation_mode(self, operation_mode: str) -> None:
        if self._policy_provider is None:
            self._local_policy = SessionPolicy(operation_mode=operation_mode)
            self._health = replace(self._health, operation_mode=operation_mode)

    @property
    def health(self) -> HealthSnapshot:
        """Current immutable health projection."""
        mode = self.policy.operation_mode
        if self._health.operation_mode != mode:
            self._health = replace(self._health, operation_mode=mode)
        return self._health

    def on_counter_source_restored(
        self, source: LatchedSource, *, final: bool
    ) -> AcquisitionTransition:
        """Restore a counter source that an earlier run latched (#347)."""
        self._merger.restore_counter_source(
            source, final=final, combined=self._combined
        )
        return AcquisitionTransition(health=self.health)

    @property
    def counter_source_state(self) -> CounterSourceState:
        """The session counter-source state (#347)."""
        return self._merger.counter_source_state

    @property
    def merge_snapshot(self) -> MergeSnapshot:
        """Current immutable poll/push merge projection (#345)."""
        return self._merger.snapshot

    @property
    def push_outage_exceeded(self) -> bool:
        """An HA-primary MQTT outage outlasted the grace period (#315, #347)."""
        return self._merger.push_outage_exceeded

    @property
    def push_data_live(self) -> bool:
        """False while an HA-primary push outage outlasts the grace (#315)."""
        return self._merger.push_data_live

    @property
    def last_on_state(self) -> tuple[int, int] | None:
        return self._last_on_state

    @last_on_state.setter
    def last_on_state(self, value: tuple[int, int] | None) -> None:
        self._last_on_state = value

    @property
    def energy_counter_guard(self) -> CounterGuard | None:
        """The last retained 0x04 counter guard (#334): field names and time."""
        return self._merger.energy_counter_guard

    @property
    def atw_energy_notify(self) -> bytes | None:
        """The merged push energy frame (``EnergyLedger.merged``)."""
        return self._merger.atw_energy_notify

    @atw_energy_notify.setter
    def atw_energy_notify(self, value: bytes | None) -> None:
        self._merger.atw_energy_notify = value

    def on_profile_check(
        self, current_sn8: str | None, *, previous_sn8: str | None | object = _UNSET
    ) -> AcquisitionTransition:
        """Invalidate cached state/probes when the resolved dialect changes."""
        previous_adapter = (
            self._last_adapter
            if previous_sn8 is _UNSET
            else get_adapter(previous_sn8 if isinstance(previous_sn8, str) else None)
        )
        adapter = get_adapter(current_sn8)
        self._last_adapter = adapter
        if adapter is previous_adapter:
            return AcquisitionTransition(health=self.health)
        self._last_on_state = None
        self._merger.reset()
        if (
            not self._tracks_status_freshness(adapter)
            and self._health.mqtt_status_fresh is not None
        ):
            self._health = replace(self._health, mqtt_status_fresh=None)
        return AcquisitionTransition(health=self.health, reset_capabilities=True)

    def record_query_result(
        self,
        query: QueryKind,
        *,
        succeeded: bool,
        error: Exception | None = None,
    ) -> AcquisitionTransition:
        """Record a single status or sensors poll query outcome."""
        label = "Status" if query == "status" else "Sensors"
        streak = (
            self._health.status_fail_streak
            if query == "status"
            else self._health.sensors_fail_streak
        )
        logs: list[tuple[int, str]] = []

        if succeeded:
            if streak >= SUSTAINED_FAILURE_THRESHOLD:
                logs.append(
                    (
                        logging.INFO,
                        f"{label} query recovered after {streak} sustained cache-fallback polls",
                    )
                )
            new_streak = 0
            degraded = False
        else:
            new_streak = streak + 1
            degraded = True
            level = (
                logging.WARNING
                if new_streak == SUSTAINED_FAILURE_THRESHOLD
                else logging.DEBUG
            )
            logs.append((level, f"{label} query failed, using cache: {error}"))

        if query == "status":
            self._health = replace(
                self._health,
                status_degraded=degraded,
                status_fail_streak=new_streak,
            )
        else:
            self._health = replace(
                self._health,
                sensors_degraded=degraded,
                sensors_fail_streak=new_streak,
            )
        return AcquisitionTransition(health=self.health, log_events=tuple(logs))

    def on_poll_complete(
        self,
        *,
        sn8: str | None,
        status: ITSStatus,
        sensors: ITSSensors,
        raw_frames: dict[int, bytes],
        status_received_at: datetime | None = None,
        probe_outcomes: Mapping[int, ProbeOutcome] | None = None,
        reused_subtypes: frozenset[int] = frozenset(),
        poll_started_at: float | None = None,
    ) -> AcquisitionTransition:
        """Complete a poll cycle: update Repair state and build the snapshot."""
        adapter = get_adapter(sn8)
        merged = self._merger.merge_poll(
            adapter,
            status=status,
            sensors=sensors,
            raw_frames=raw_frames,
            status_received_at=status_received_at,
            probe_outcomes=probe_outcomes,
            reused_subtypes=reused_subtypes,
            poll_started_at=poll_started_at,
            regular_polling=self._regular_polling,
            combined=self._combined,
        )
        # Track last on-state for power restore.
        if merged.status.mode != 0:
            set_mode = adapter.restore_set_mode(merged.status)
            if set_mode is not None:
                temp = (
                    int(merged.status.t5s_def)
                    if merged.status.t5s_def is not None
                    else merged.status.set_temperature
                )
                self._last_on_state = (set_mode, temp)

        repair_action = self._advance_offline_repair()
        self._last_adapter = adapter
        return AcquisitionTransition(
            health=self.health,
            state=merged.state,
            publish_state=True,
            repair_action=repair_action,
            log_events=merged.log_events,
            persist_counter_source=merged.persist_counter_source,
        )

    def _advance_offline_repair(self) -> RepairAction | None:
        both_degraded = self._health.status_degraded and self._health.sensors_degraded
        if both_degraded:
            consecutive = self._health.consecutive_both_degraded + 1
            if consecutive >= OFFLINE_REPAIR_THRESHOLD and not self._health.repair_issued:
                self._health = replace(
                    self._health,
                    consecutive_both_degraded=consecutive,
                    repair_issued=True,
                )
                return "create"
            self._health = replace(
                self._health,
                consecutive_both_degraded=consecutive,
            )
            return None

        if self._health.repair_issued:
            self._health = replace(
                self._health,
                consecutive_both_degraded=0,
                repair_issued=False,
            )
            return "delete"

        if self._health.consecutive_both_degraded != 0:
            self._health = replace(self._health, consecutive_both_degraded=0)
        return None

    def _tracks_status_freshness(self, adapter: ProtocolAdapter) -> bool:
        """Whether this mode and dialect track periodic status-heartbeat freshness (#385)."""
        return not self.policy.allows_background_polling and adapter.periodic_status_push

    def _watchdog_action(self, adapter: ProtocolAdapter) -> WatchdogAction:
        """Schedule freshness watchdog only in phone-app mode for heartbeat dialects."""
        if self._tracks_status_freshness(adapter):
            return "schedule"
        return "cancel"

    def on_push_start_failed(
        self, *, sn8: str | None | object = _UNSET
    ) -> AcquisitionTransition:
        """Record MQTT push startup failure without re-enabling account polling."""
        phone_app = not self.policy.allows_background_polling
        adapter = (
            self._last_adapter
            if sn8 is _UNSET
            else get_adapter(sn8 if isinstance(sn8, str) else None)
        )
        self._health = replace(
            self._health,
            mqtt_transport_connected=False,
            mqtt_status_fresh=False if self._tracks_status_freshness(adapter) else None,
            last_push_status_at=None,
        )
        return AcquisitionTransition(
            health=self.health,
            disable_polling=phone_app,
            watchdog_action="cancel",
            update_error=(
                "MQTT push failed to start in phone app mode" if phone_app else None
            ),
        )

    def on_push_stopped(self) -> AcquisitionTransition:
        """Reset MQTT link and freshness tracking on shutdown/unload."""
        # A stop is not an outage: the next client starts a new one (#368).
        self._push_down_since = None
        self._health = replace(
            self._health,
            mqtt_transport_connected=None,
            mqtt_status_fresh=None,
            last_push_status_at=None,
        )
        return AcquisitionTransition(
            health=self.health,
            watchdog_action="cancel",
        )

    def on_push_connected(
        self,
        connected: bool,
        *,
        sn8: str | None,
        cached_state: HeatPumpState | None,
        last_update_success: bool,
        now: float | None = None,
    ) -> AcquisitionTransition:
        """Handle MQTT broker connect/disconnect transitions."""
        if self.policy.allows_background_polling:
            self._health = replace(self._health, mqtt_transport_connected=connected)
            return AcquisitionTransition(health=self.health)

        adapter = get_adapter(sn8)
        if connected:
            self._health = replace(self._health, mqtt_transport_connected=True)
            down_since = self._push_down_since
            self._push_down_since = None
            if (
                adapter.push_energy is not None
                and now is not None
                and down_since is not None
                and now - down_since > PUSH_OUTAGE_GRACE_SECONDS
            ):
                state = self._merger.mark_phone_app_flags_stale(
                    adapter,
                    cached_state=cached_state,
                    regular_polling=self._regular_polling,
                    combined=self._combined,
                )
                if state is not None:
                    return AcquisitionTransition(
                        health=self.health,
                        state=state,
                        publish_state=True,
                        disable_polling=True,
                        watchdog_action=self._watchdog_action(adapter),
                    )
            should_republish = not last_update_success and cached_state is not None
            return AcquisitionTransition(
                health=self.health,
                state=cached_state if should_republish else None,
                publish_state=should_republish,
                disable_polling=True,
                watchdog_action=self._watchdog_action(adapter),
            )

        if self._push_down_since is None:
            self._push_down_since = now
        self._health = replace(
            self._health,
            mqtt_transport_connected=False,
            mqtt_status_fresh=False if self._tracks_status_freshness(adapter) else None,
            last_push_status_at=None,
        )
        return AcquisitionTransition(
            health=self.health,
            disable_polling=True,
            watchdog_action="cancel",
            update_error="MQTT push disconnected in phone app mode",
        )

    def on_push_status(
        self,
        status: ITSStatus,
        *,
        sn8: str | None,
        now: float,
        cached_state: HeatPumpState | None,
        received_at: datetime | None = None,
    ) -> tuple[AcquisitionTransition, ITSStatus]:
        """Apply a pushed 0x01 status frame while retaining cached sensors/subtypes."""
        adapter = get_adapter(sn8)
        self._health = replace(
            self._health,
            last_push_status_at=now,
            mqtt_status_fresh=True if self._tracks_status_freshness(adapter) else None,
        )
        watchdog: WatchdogAction = self._watchdog_action(adapter)
        if cached_state is None:
            return (
                AcquisitionTransition(health=self.health, watchdog_action=watchdog),
                status,
            )

        if not adapter.accepts_status_push:
            return (
                AcquisitionTransition(health=self.health, watchdog_action=watchdog),
                cached_state.status,
            )
        state, decoded_status = self._merger.merge_push_status(
            adapter,
            status,
            now=now,
            cached_state=cached_state,
            received_at=received_at,
            regular_polling=self._regular_polling,
            combined=self._combined,
        )
        return (
            AcquisitionTransition(
                health=self.health,
                state=state,
                publish_state=True,
                watchdog_action=watchdog,
                observed_status=decoded_status,
            ),
            decoded_status,
        )

    def on_push_energy(
        self,
        energy_body: bytes,
        *,
        sn8: str | None,
        now: float,
        cached_state: HeatPumpState | None,
        received_at: datetime | None = None,
        retained: bool = False,
        observed_at: datetime | None = None,
    ) -> AcquisitionTransition:
        """Apply an unsolicited MQTT 0x04 (C3EnergyBody) push frame (#129)."""
        adapter = get_adapter(sn8)
        self._health = replace(
            self._health,
            last_push_status_at=now,
            mqtt_status_fresh=True if self._tracks_status_freshness(adapter) else None,
        )
        watchdog: WatchdogAction = self._watchdog_action(adapter)
        merged = self._merger.merge_push_energy(
            adapter,
            energy_body,
            cached_state=cached_state,
            received_at=received_at,
            retained=retained,
            observed_at=observed_at,
            regular_polling=self._regular_polling,
            combined=self._combined,
        )
        return AcquisitionTransition(
            health=self.health,
            state=merged.state,
            publish_state=merged.state is not None,
            watchdog_action=watchdog,
            log_events=merged.log_events,
            persist_counter_source=merged.persist_counter_source,
        )

    def on_link_outage_exceeded(self) -> AcquisitionTransition:
        """The push outage grace period ended with the link still down (#315)."""
        self._merger.mark_outage_exceeded(combined=self._combined)
        return AcquisitionTransition(health=self.health)

    def on_link_outage_cleared(self) -> AcquisitionTransition:
        """Push no longer applies (toggle off, dialect, unload): no outage."""
        self._merger.clear_outage()
        return AcquisitionTransition(health=self.health)

    def on_link_restored(
        self, *, sn8: str | None, cached_state: HeatPumpState | None
    ) -> AcquisitionTransition:
        """The push link is up again (#315)."""
        state = self._merger.mark_link_restored(
            get_adapter(sn8),
            cached_state=cached_state,
            regular_polling=self._regular_polling,
            combined=self._combined,
        )
        return AcquisitionTransition(
            health=self.health,
            state=state,
            publish_state=state is not None,
        )

    def on_freshness_check(
        self,
        *,
        sn8: str | None,
        now: float,
        push_enabled: bool,
        stale_after: float = MQTT_STATUS_STALE_AFTER,
    ) -> AcquisitionTransition:
        """Evaluate device-status freshness separately from broker transport liveness."""
        if not push_enabled:
            return AcquisitionTransition(health=self.health)
        adapter = get_adapter(sn8)
        if not self._tracks_status_freshness(adapter):
            return AcquisitionTransition(health=self.health)
        last_at = self._health.last_push_status_at
        if last_at is None or (now - last_at >= stale_after):
            self._health = replace(self._health, mqtt_status_fresh=False)
            return AcquisitionTransition(
                health=self.health,
                update_error="MQTT device status heartbeat expired",
            )
        self._health = replace(self._health, mqtt_status_fresh=True)
        return AcquisitionTransition(
            health=self.health,
            watchdog_action="schedule",
        )


__all__ = [
    "AcquisitionHealthStateMachine",
    "AcquisitionTransition",
    "ENERGY_FLAG_CONTRADICTION_THRESHOLD",
    "HealthSnapshot",
    "MergeSnapshot",
    "OFFLINE_REPAIR_THRESHOLD",
    "QueryKind",
    "RepairAction",
    "SUSTAINED_FAILURE_THRESHOLD",
    "WatchdogAction",
]
