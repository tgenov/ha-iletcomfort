"""Framework-independent acquisition and health state machine (#112).

Models polling and MQTT push acquisition events, per-query cache fallback,
sustained-warning escalation, recovery breadcrumbs, offline Repair transitions,
profile-change cache invalidation, MQTT transport liveness vs device-status
freshness, and operation-mode policy (HA primary vs phone-app coexistence).

Zero Home Assistant dependencies: produces immutable :class:`HealthSnapshot`
projections and :class:`AcquisitionTransition` side-effect directives that the
Home Assistant coordinator publishes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal, TypeAlias

from .api import QUERY_TO_SET_MODE, ITSSensors, ITSStatus
from .const import DEFAULT_OPERATION_MODE, MQTT_STATUS_STALE_AFTER
from .protocols import (
    CounterSource,
    HeatPumpState,
    OverlayContext,
    ProbeOutcome,
    ProtocolAdapter,
    build_snapshot,
    get_adapter,
    guard_retained_energy_counters,
    merge_atw_energy_notify,
)
from .session import SessionPolicy

# Number of consecutive polls in which both status and sensors fall back to
# cache before surfacing a "device appears offline" Repair card (~5 min at 60s).
OFFLINE_REPAIR_THRESHOLD = 5

# HA-primary mode with push (#314): undecided polls in a row (the polled
# counter source keeps failing transiently) before live push energy frames
# become the session counter source.
UNDECIDED_POLLS_BEFORE_PUSH = 3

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
class MergeSnapshot:
    """Public, immutable projection of the HA-primary poll/push merge (#345).

    Consumed by diagnostics. It shows why the combined mode (HA-primary mode
    with MQTT push, #314) shows its counters and 0x04 flags. It holds no
    identifier.

    - ``counter_source``: the session energy counter source candidate:
      ``"poll"`` (0x10), ``"push"`` (0x04), ``"undecided"``, or None before
      the first poll decision (and always None in phone app mode and in
      HA-primary mode without push, #347).
    - ``counter_source_latched``: the candidate is latched for the session;
      only a latched source reaches the overlay (#344).
    - ``counter_source_final``: the dialect said the candidate cannot change
      this session, because the polled-source probe is decided (ATW: a
      confirmed 0x10 gives "poll", a rejected 0x10 gives "push").
    - ``undecided_polls``: undecided polls in a row.
    - ``live_energy_seen``: a live (not retained) 0x04 frame arrived.
    - ``reused_subtypes``: the optional subtypes the last poll reused
      without asking again (sorted).
    - ``energy_flags_stale``: the 0x04 status flags are unknown after an
      MQTT outage that outlasted the grace period (#315).
    """

    counter_source: CounterSource | None = None
    counter_source_latched: bool = False
    counter_source_final: bool = False
    undecided_polls: int = 0
    live_energy_seen: bool = False
    reused_subtypes: tuple[int, ...] = ()
    energy_flags_stale: bool = False


# A latched session counter source (#314): the polled subtype or the push.
LatchedSource = Literal["poll", "push"]


@dataclass(frozen=True)
class Undecided:
    """The session counter source is not latched yet (#314, #347).

    - ``candidate``: the dialect's last proposal (``"poll"`` never stays
      here, it latches at once): ``"push"`` (waits for a live 0x04 frame),
      ``"undecided"``, or None before the first decision (and always in
      phone app mode, and on dialects without a counter source).
    - ``polls``: undecided polls in a row.
    - ``live_seen``: a live (not retained) push energy frame arrived.
    - ``prefer_poll``: an earlier run stored "poll" (#347). The stored
      source is a preference: "poll" latches as soon as the polled source is
      confirmed, and a "push" candidate that is not final waits like
      "undecided" (no 0x04 counters meanwhile). A rejected polled source, or
      ``UNDECIDED_POLLS_BEFORE_PUSH`` such polls with live push frames, fall
      back to "push", so the stored record never hides the counters for a
      whole run.
    """

    candidate: CounterSource | None = None
    polls: int = 0
    live_seen: bool = False
    prefer_poll: bool = False


@dataclass(frozen=True)
class Latched:
    """The session counter source is latched (#314, #344, #347).

    Only a latched source reaches the overlay. ``final`` is True when the
    dialect said the polled-source probe is decided (ATW: a confirmed 0x10
    gives "poll", a rejected 0x10 gives "push"). ``polls`` keeps the
    undecided-poll count at the latch; ``live_seen`` still follows live
    push energy frames.
    """

    source: LatchedSource
    final: bool = False
    polls: int = 0
    live_seen: bool = False


# One sealed state for the session counter source (#347): replaces four
# independent fields, so an impossible combination (for example a latched
# "undecided", or "final" without a latch) cannot be represented.
CounterSourceState: TypeAlias = Undecided | Latched


def resolve_counter_source(
    state: CounterSourceState,
    candidate: CounterSource | None,
    *,
    final: bool,
) -> CounterSourceState:
    """Return the counter-source state after a poll decision (#314). Pure.

    - Latched: keep it until a dialect change or a reload.
    - "poll" (a confirmed polled source): latch.
    - A final "push" (the polled source was rejected and can never be
      confirmed this session): latch at once, so a retained broker replay on
      subscribe publishes (#344).
    - Any other "push" (the polled source was not asked): latch only once a
      *live* push energy frame arrived this session
      (:func:`observe_live_energy`). A retained broker replay does not count.
    - "undecided": keep deciding on the next poll. After
      ``UNDECIDED_POLLS_BEFORE_PUSH`` undecided polls in a row while live
      push energy frames arrive, take "push" and latch it.

    ``final`` is the dialect's ``counter_source_final`` for this poll; it is
    used only for a non-None candidate.
    """
    if isinstance(state, Latched):
        return state
    polls = state.polls
    if state.prefer_poll and candidate == "push" and not final:
        # A stored "poll" waits for the polled source (#347).
        candidate = "undecided"
    if candidate == "undecided":
        polls += 1
        if polls >= UNDECIDED_POLLS_BEFORE_PUSH and state.live_seen:
            candidate = "push"
    else:
        polls = 0
    final = candidate is not None and final
    if candidate == "poll" or (candidate == "push" and (final or state.live_seen)):
        return Latched(
            source=candidate, final=final, polls=polls, live_seen=state.live_seen
        )
    return replace(state, candidate=candidate, polls=polls)


def observe_live_energy(state: CounterSourceState) -> CounterSourceState:
    """Return the state after a live push energy frame (#314). Pure.

    A pending "push" candidate latches (not final: the polled source was not
    rejected). A retained broker replay must not call this.
    """
    if isinstance(state, Latched):
        return replace(state, live_seen=True)
    if state.candidate == "push" and not state.prefer_poll:
        return Latched(source="push", final=False, polls=state.polls, live_seen=True)
    return replace(state, live_seen=True)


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


_UNSET = object()


class AcquisitionHealthStateMachine:
    """Pure state machine for snapshot acquisition and device/link health (#112)."""

    def __init__(
        self,
        *,
        operation_mode: str = DEFAULT_OPERATION_MODE,
        initial_sn8: str | None = None,
        primary_push: bool = False,
    ) -> None:
        self._policy = SessionPolicy(operation_mode=operation_mode)
        # The owner asked for MQTT push in HA-primary mode ("Also receive MQTT
        # push", #312). Requested, not running: the merge rules must not
        # change during an outage or the hourly retry after a failed start.
        self._primary_push = primary_push
        self._health = HealthSnapshot(operation_mode=operation_mode)
        self._last_adapter: ProtocolAdapter = get_adapter(initial_sn8)
        self._last_on_state: tuple[int, int] | None = None
        self._atw_energy_notify: bytes | None = None
        # Receive times of the last 0x01 / 0x04 frames (#129), stamped on
        # every snapshot so entities can show the data age.
        self._status_received_at: datetime | None = None
        self._status_source: str | None = None
        self._energy_received_at: datetime | None = None
        # HA-primary mode with push (#314): the literal last 0x04 frame, kept
        # across polls for raw_frames, and the newest pushed 0x01 status that
        # the next poll must not overwrite with an older status answer.
        self._last_energy_frame: bytes | None = None
        # (status, wall-clock receive time, monotonic receive time): the
        # monotonic time decides the order against the poll start (#347).
        self._pending_push_status: tuple[ITSStatus, datetime, float] | None = None
        # HA-primary mode (#314): the session energy counter source, latched
        # so it never alternates (one sealed state, #347), and the optional
        # subtypes the last poll reused without asking again (counters only).
        self._counter_source: CounterSourceState = Undecided()
        # A stored counter source was restored for the current dialect (#347).
        self._counter_source_restored = False
        self._reused_subtypes: frozenset[int] = frozenset()
        # The last retained-frame counter guard (#334): field names and when.
        self._energy_counter_guard: (
            tuple[tuple[str, ...], datetime | None] | None
        ) = None
        # HA-primary mode with push (#315, #347): the MQTT outage outlasted
        # the grace period (the coordinator owns only the timer), and after
        # the reconnect the 0x04 status flags are unknown until the next live
        # 0x04 frame.
        self._push_outage_exceeded = False
        self._energy_flags_stale = False

    def _overlay_context(self) -> OverlayContext | None:
        """Return the overlay context for a snapshot build (#314).

        None in phone app mode, which keeps the merge rules from before #314.

        Plain HA-primary mode (no push requested, #347): the regular-polling
        rules only (a reused 0x10 gives only its counters), and "undecided",
        so no counters ever come from 0x04. No counter source is decided.

        Combined mode: only a latched counter source reaches the overlay
        (#344). Until the source latches (an unlatched "push" candidate, or
        no decision yet), the overlay sees "undecided": no counters from
        0x04. Otherwise a retained 0x04 replay could publish counters that a
        later confirmed 0x10 source replaces with lower ones.
        """
        if not self._regular_polling:
            return None
        if not self._combined:
            return OverlayContext(
                regular_polling=True,
                counter_source="undecided",
                reused_subtypes=self._reused_subtypes,
            )
        state = self._counter_source
        source: CounterSource = (
            state.source if isinstance(state, Latched) else "undecided"
        )
        return OverlayContext(
            regular_polling=True,
            counter_source=source,
            reused_subtypes=self._reused_subtypes,
            energy_flags_stale=self._energy_flags_stale,
        )

    def _resolve_counter_source(
        self, adapter: ProtocolAdapter, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> tuple[tuple[int, str], ...]:
        """Latch the session energy counter source from this poll (#314).

        The rules are in :func:`resolve_counter_source`. In combined mode the
        coordinator stores the latched source and restores it after a restart
        (:meth:`on_counter_source_restored`, #347).
        """
        before = self._counter_source
        if isinstance(before, Latched):
            return ()
        candidate = adapter.counter_source_candidate(probe_outcomes)
        after = resolve_counter_source(
            before,
            candidate,
            final=candidate is not None
            and adapter.counter_source_final(probe_outcomes),
        )
        self._counter_source = after
        if before.prefer_poll and isinstance(after, Latched) and after.source == "push":
            return (
                (
                    logging.INFO,
                    "The stored counter source poll cannot deliver this "
                    "session; using push",
                ),
            )
        return ()

    @property
    def _regular_polling(self) -> bool:
        """True in HA-primary mode, where the poll runs every interval."""
        return self._policy.allows_background_polling

    @property
    def _combined(self) -> bool:
        """True in HA-primary mode with MQTT push requested (combined mode).

        The 0x04 merge rules (#314: the counter source latch, the pending
        push status, the outage and stale flags, #315) key on this, not on
        the polling policy alone (#347): plain HA-primary mode never decides
        a counter source. Requested, not running, so an outage or a failed
        start never changes the rules.
        """
        return self._regular_polling and self._primary_push

    def _stamp(self, state: HeatPumpState) -> HeatPumpState:
        """Return ``state`` with the last frame receive times."""
        return replace(
            state,
            status_received_at=self._status_received_at,
            status_source=self._status_source,
            energy_received_at=self._energy_received_at,
        )

    @property
    def policy(self) -> SessionPolicy:
        return self._policy

    def set_operation_mode(self, operation_mode: str) -> None:
        self._policy = SessionPolicy(operation_mode=operation_mode)
        self._health = replace(self._health, operation_mode=operation_mode)

    @property
    def health(self) -> HealthSnapshot:
        """Current immutable health projection."""
        return self._health

    def on_counter_source_restored(
        self, source: LatchedSource, *, final: bool
    ) -> AcquisitionTransition:
        """Restore a counter source that an earlier run latched (#347).

        The coordinator keeps the latched source in ``entry.data`` and passes
        it here once the dialect is known and matches. Across restarts the
        source changes at most once, from "poll" to "push", and only when
        "poll" cannot deliver:

        - "push" (final or not): latched at once, with ``final`` as stored.
          A confirmed 0x10 never switches it. The retained 0x04 replay on
          subscribe publishes at once (the #334 guard applies within the
          session). Accepted risk: a broker replay of a frame *older* than
          the last value before the restart can dip the total once (a small
          drop that HA statistics do not count as a reset; the next live
          frame corrects it), the same trade-off as #334/#344.
        - "poll": ``Undecided(prefer_poll=True)``, see :class:`Undecided`.
          After its fallback the stored record is "push", which later
          restarts keep.

        Once per dialect (a dialect change allows it again). HA-primary mode
        with push only; a source that is already latched stays.
        """
        state = self._counter_source
        if (
            not self._combined
            or self._counter_source_restored
            or isinstance(state, Latched)
        ):
            return AcquisitionTransition(health=self._health)
        self._counter_source_restored = True
        if source == "push":
            self._counter_source = Latched(
                source="push", final=final, polls=state.polls, live_seen=state.live_seen
            )
        else:
            self._counter_source = replace(state, prefer_poll=True)
        return AcquisitionTransition(health=self._health)
        self._counter_source_restored = True
        if source == "push" and final:
            self._counter_source = Latched(
                source="push", final=True, polls=state.polls, live_seen=state.live_seen
            )
        elif source == "push":
            self._counter_source = replace(state, candidate="push")
        else:
            self._counter_source = replace(state, prefer_poll=True)
        return AcquisitionTransition(health=self._health)

    @property
    def counter_source_state(self) -> CounterSourceState:
        """The session counter-source state (#347)."""
        return self._counter_source

    @property
    def merge_snapshot(self) -> MergeSnapshot:
        """Current immutable poll/push merge projection (#345)."""
        state = self._counter_source
        latched = isinstance(state, Latched)
        return MergeSnapshot(
            counter_source=state.source if isinstance(state, Latched) else state.candidate,
            counter_source_latched=latched,
            counter_source_final=state.final if isinstance(state, Latched) else False,
            undecided_polls=state.polls,
            live_energy_seen=state.live_seen,
            reused_subtypes=tuple(sorted(self._reused_subtypes)),
            energy_flags_stale=self._energy_flags_stale,
        )

    @property
    def push_outage_exceeded(self) -> bool:
        """An HA-primary MQTT outage outlasted the grace period (#315, #347)."""
        return self._push_outage_exceeded

    @property
    def push_data_live(self) -> bool:
        """False while an HA-primary push outage outlasts the grace (#315).

        Push-only data (the 0x04 flags, DHW Active, Last Energy Update) is
        then unavailable. It is True again when the link is up.
        """
        return not self._push_outage_exceeded

    @property
    def last_on_state(self) -> tuple[int, int] | None:
        return self._last_on_state

    @last_on_state.setter
    def last_on_state(self, value: tuple[int, int] | None) -> None:
        self._last_on_state = value

    @property
    def energy_counter_guard(self) -> tuple[tuple[str, ...], datetime | None] | None:
        """The last retained 0x04 counter guard (#334): field names and time."""
        return self._energy_counter_guard

    @property
    def atw_energy_notify(self) -> bytes | None:
        return self._atw_energy_notify

    @atw_energy_notify.setter
    def atw_energy_notify(self, value: bytes | None) -> None:
        self._atw_energy_notify = value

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
            return AcquisitionTransition(health=self._health)
        self._last_on_state = None
        self._atw_energy_notify = None
        self._last_energy_frame = None
        self._pending_push_status = None
        self._counter_source = Undecided()
        self._counter_source_restored = False
        self._reused_subtypes = frozenset()
        self._energy_counter_guard = None
        self._energy_flags_stale = False
        return AcquisitionTransition(health=self._health, reset_capabilities=True)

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
        return AcquisitionTransition(health=self._health, log_events=tuple(logs))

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
        """Complete a poll cycle: update Repair state and build the snapshot.

        ``status_received_at`` is the wall-clock time the status query
        answered; None when the poll fell back to the cached status.
        ``poll_started_at`` is the monotonic time the poll started (just
        before its status query), on the same clock as ``on_push_status``'s
        ``now``.

        In HA-primary mode with push (#314 decision, #347), a 0x01 push that
        arrived at or after the poll start (or during a poll that fell back to
        the cache) wins over the poll's status: the poll's reply can show the
        state from before the push. A push before the poll start loses. The
        order uses the monotonic clock, so a wall-clock jump cannot change
        it. When the push wins, the status time stays at the push time, and
        this poll's optional frames (e.g. 0x05 Silent) are reconciled with
        the pushed status as on the push path (``retained_subtypes``). Without
        ``poll_started_at`` only a cache-fallback poll lets the push win.
        """
        regular = self._regular_polling
        adapter = get_adapter(sn8)
        self._reused_subtypes = frozenset(reused_subtypes)
        combined = self._combined
        source_logs: tuple[tuple[int, str], ...] = ()
        if combined and probe_outcomes is not None:
            source_logs = self._resolve_counter_source(adapter, probe_outcomes)
        pending = self._pending_push_status if combined else None
        self._pending_push_status = None
        pushed_status_won = pending is not None and (
            status_received_at is None
            or (poll_started_at is not None and pending[2] >= poll_started_at)
        )
        if pending is not None and pushed_status_won:
            status = pending[0]
            raw_frames = dict(raw_frames)
            if status.raw_body:
                raw_frames[0x01] = bytes(status.raw_body)
        elif status_received_at is not None:
            self._status_received_at = status_received_at
            self._status_source = "poll"
        # Track last on-state for power restore.
        if status.mode != 0:
            set_mode = QUERY_TO_SET_MODE.get(status.mode)
            if set_mode is not None:
                temp = (
                    int(status.t5s_def)
                    if status.t5s_def is not None
                    else status.set_temperature
                )
                self._last_on_state = (set_mode, temp)

        repair_action = self._advance_offline_repair()

        if regular:
            # HA-primary mode with push (#314): the 0x04 state (IBH/DHW flags,
            # and the counters on a unit without 0x10) is not re-queried by a
            # poll, so it stays. The dialect picks one counter source per unit.
            if self._last_energy_frame is not None and 0x04 not in raw_frames:
                raw_frames = {**raw_frames, 0x04: self._last_energy_frame}
        else:
            # Phone app mode: the setup poll's freshly queried 0x10 counters
            # supersede any pushed 0x04 energy state (raw_frames is rebuilt
            # without 0x04 too).
            self._atw_energy_notify = None
            self._last_energy_frame = None
        adapter = get_adapter(sn8)
        self._last_adapter = adapter
        state = self._stamp(
            build_snapshot(
                adapter,
                status,
                sensors,
                raw_frames,
                retained_subtypes=pushed_status_won,
                energy_notify=self._atw_energy_notify,
                context=self._overlay_context(),
            )
        )
        return AcquisitionTransition(
            health=self._health,
            state=state,
            publish_state=True,
            repair_action=repair_action,
            log_events=source_logs,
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

    def _watchdog_action(self, adapter: ProtocolAdapter) -> WatchdogAction:
        """Schedule freshness watchdog only in phone-app mode for heartbeat dialects."""
        if not self._policy.allows_background_polling and adapter.periodic_status_push:
            return "schedule"
        return "cancel"

    def on_push_start_failed(self) -> AcquisitionTransition:
        """Record MQTT push startup failure without re-enabling account polling."""
        phone_app = not self._policy.allows_background_polling
        self._health = replace(
            self._health,
            mqtt_transport_connected=False,
            mqtt_status_fresh=False,
            last_push_status_at=None,
        )
        return AcquisitionTransition(
            health=self._health,
            disable_polling=phone_app,
            watchdog_action="cancel",
            update_error=(
                "MQTT push failed to start in phone app mode" if phone_app else None
            ),
        )

    def on_push_stopped(self) -> AcquisitionTransition:
        """Reset MQTT link and freshness tracking on shutdown/unload."""
        self._health = replace(
            self._health,
            mqtt_transport_connected=None,
            mqtt_status_fresh=None,
            last_push_status_at=None,
        )
        return AcquisitionTransition(
            health=self._health,
            watchdog_action="cancel",
        )

    def on_push_connected(
        self,
        connected: bool,
        *,
        sn8: str | None,
        cached_state: HeatPumpState | None,
        last_update_success: bool,
    ) -> AcquisitionTransition:
        """Handle MQTT broker connect/disconnect transitions.

        In phone-app coexistence mode, polling is never re-enabled on
        disconnect; entities are marked unavailable instead.
        """
        if self._policy.allows_background_polling:
            self._health = replace(self._health, mqtt_transport_connected=connected)
            return AcquisitionTransition(health=self._health)

        adapter = get_adapter(sn8)
        if connected:
            self._health = replace(self._health, mqtt_transport_connected=True)
            should_republish = not last_update_success and cached_state is not None
            return AcquisitionTransition(
                health=self._health,
                state=cached_state if should_republish else None,
                publish_state=should_republish,
                disable_polling=True,
                watchdog_action=self._watchdog_action(adapter),
            )

        self._health = replace(
            self._health,
            mqtt_transport_connected=False,
            mqtt_status_fresh=False,
            last_push_status_at=None,
        )
        return AcquisitionTransition(
            health=self._health,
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
            mqtt_status_fresh=True,
        )
        watchdog: WatchdogAction = self._watchdog_action(adapter)
        if cached_state is None:
            return (
                AcquisitionTransition(health=self._health, watchdog_action=watchdog),
                status,
            )

        if not adapter.accepts_status_push:
            # The dialect does not use the 0x01 layout (#272): keep the polled
            # state and its receive time; only the MQTT link health changes.
            return (
                AcquisitionTransition(health=self._health, watchdog_action=watchdog),
                cached_state.status,
            )
        if received_at is not None:
            self._status_received_at = received_at
            self._status_source = "push"
        decoded_status = adapter.decode_status(status)
        if self._combined and received_at is not None:
            # A poll that is running now must not overwrite this newer
            # status with its older answer (#314, ``on_poll_complete``).
            self._pending_push_status = (decoded_status, received_at, now)
        raw_frames = dict(cached_state.raw_frames)
        if decoded_status.raw_body:
            raw_frames[0x01] = bytes(decoded_status.raw_body)
        state = self._stamp(
            build_snapshot(
                adapter,
                decoded_status,
                cached_state.sensors,
                raw_frames,
                retained_subtypes=True,
                energy_notify=self._atw_energy_notify,
                context=self._overlay_context(),
            )
        )
        return (
            AcquisitionTransition(
                health=self._health,
                state=state,
                publish_state=True,
                watchdog_action=watchdog,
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
        """Apply an unsolicited MQTT 0x04 (C3EnergyBody) push frame (#129).

        ``retained`` is the MQTT retain flag: the frame is a broker replay.
        The coordinator then also passes ``received_at=None``, so the Last
        Energy Update time does not change. A retained frame's values apply,
        except a counter lower than the counter in use (#334; the higher of
        the published and the merged 0x04 counter, #344,
        ``guard_retained_energy_counters``): that counter is kept, so a replay
        of an older frame never lowers a TOTAL_INCREASING sensor. The ignored
        values are logged at DEBUG with the retain flag, as the cause
        evidence, and recorded with ``observed_at`` for diagnostics
        (``energy_counter_guard``). A live frame is never guarded. On the
        latched "poll" source the 0x04 counters never apply, so the guard
        (and its log) is skipped there.
        """
        adapter = get_adapter(sn8)
        self._health = replace(
            self._health,
            last_push_status_at=now,
            mqtt_status_fresh=True,
        )
        watchdog: WatchdogAction = self._watchdog_action(adapter)
        if cached_state is None or not adapter.accepts_energy_notify:
            return AcquisitionTransition(health=self._health, watchdog_action=watchdog)
        if received_at is not None:
            self._energy_received_at = received_at

        raw_frames = dict(cached_state.raw_frames)
        raw_frames[0x04] = bytes(energy_body)
        self._last_energy_frame = bytes(energy_body)
        if received_at is not None:
            # Only a live frame ends the post-outage "flags unknown" state
            # (#315). A retained replay can be hours old (#334), so while
            # stale it still applies its counters (guarded) and t4, but the
            # overlay keeps IBH/DHW/TBH unknown. The flags can therefore read
            # unknown until the unit next changes a flag, which can take
            # hours; that is by design (a stale "on" would be wrong).
            self._energy_flags_stale = False
        if received_at is not None:
            # A live frame (not a retained broker replay): the push source
            # delivers, so a pending "push" latches (#314).
            self._counter_source = observe_live_energy(self._counter_source)
        merge_body = bytes(energy_body)
        log_events: tuple[tuple[int, str], ...] = ()
        source_state = self._counter_source
        latched_poll = isinstance(source_state, Latched) and source_state.source == "poll"
        if retained and not latched_poll:
            merge_body, ignored = guard_retained_energy_counters(
                merge_body,
                total_kwh=cached_state.status.total_kwh,
                total_thermal_kwh=cached_state.status.total_thermal_kwh,
                merged=self._atw_energy_notify,
            )
            log_events = tuple(
                (
                    logging.DEBUG,
                    f"MQTT 0x04 frame retain=True: ignored lower {name} {value}, "
                    f"kept {current}",
                )
                for name, value, current in ignored
            )
            if ignored:
                self._energy_counter_guard = (
                    tuple(name for name, _, _ in ignored),
                    observed_at,
                )
        self._atw_energy_notify = merge_atw_energy_notify(
            self._atw_energy_notify, merge_body
        )
        state = self._stamp(
            build_snapshot(
                adapter,
                cached_state.status,
                cached_state.sensors,
                raw_frames,
                retained_subtypes=True,
                energy_notify=self._atw_energy_notify,
                context=self._overlay_context(),
            )
        )
        return AcquisitionTransition(
            health=self._health,
            state=state,
            publish_state=True,
            watchdog_action=watchdog,
            log_events=log_events,
        )

    def on_link_outage_exceeded(self) -> AcquisitionTransition:
        """The push outage grace period ended with the link still down (#315).

        HA-primary mode only (the coordinator runs the grace timer). Push data
        is then not live (``push_data_live`` False), until the link is up
        again (:meth:`on_link_restored`). The counters and t4 keep their
        value. The caller lets the entities re-check their availability.
        """
        if self._combined:
            self._push_outage_exceeded = True
        return AcquisitionTransition(health=self._health)

    def on_link_outage_cleared(self) -> AcquisitionTransition:
        """Push no longer applies (toggle off, dialect, unload): no outage.

        Ends an outage without marking the flags stale: no push data is
        expected, so nothing can have changed unseen.
        """
        self._push_outage_exceeded = False
        return AcquisitionTransition(health=self._health)

    def on_link_restored(
        self, *, sn8: str | None, cached_state: HeatPumpState | None
    ) -> AcquisitionTransition:
        """The push link is up again (#315).

        After an outage that outlasted the grace period, the 0x04 status flags
        (IBH, DHW, TBH) may have changed while the link was down, so they read
        unknown until the next *live* 0x04 frame (a retained replay does not
        end it). The counters and t4 keep their value. Returns a rebuilt
        snapshot, built after the outage ended (``push_data_live`` is True
        when it publishes). A reconnect within the grace changes nothing.
        """
        if not self._push_outage_exceeded:
            return AcquisitionTransition(health=self._health)
        self._push_outage_exceeded = False
        if not self._combined:
            return AcquisitionTransition(health=self._health)
        self._energy_flags_stale = True
        if cached_state is None:
            return AcquisitionTransition(health=self._health)
        adapter = get_adapter(sn8)
        state = self._stamp(
            build_snapshot(
                adapter,
                cached_state.status,
                cached_state.sensors,
                dict(cached_state.raw_frames),
                retained_subtypes=True,
                energy_notify=self._atw_energy_notify,
                context=self._overlay_context(),
            )
        )
        return AcquisitionTransition(health=self._health, state=state, publish_state=True)

    def on_freshness_check(
        self,
        *,
        sn8: str | None,
        now: float,
        push_enabled: bool,
        stale_after: float = MQTT_STATUS_STALE_AFTER,
    ) -> AcquisitionTransition:
        """Evaluate device-status freshness separately from broker transport liveness."""
        if not push_enabled or self._policy.allows_background_polling:
            return AcquisitionTransition(health=self._health)
        adapter = get_adapter(sn8)
        if not adapter.periodic_status_push:
            return AcquisitionTransition(health=self._health)
        last_at = self._health.last_push_status_at
        if last_at is None or (now - last_at >= stale_after):
            self._health = replace(self._health, mqtt_status_fresh=False)
            return AcquisitionTransition(
                health=self._health,
                update_error="MQTT device status heartbeat expired",
            )
        self._health = replace(self._health, mqtt_status_fresh=True)
        return AcquisitionTransition(
            health=self._health,
            watchdog_action="schedule",
        )


__all__ = [
    "AcquisitionHealthStateMachine",
    "AcquisitionTransition",
    "CounterSourceState",
    "HealthSnapshot",
    "Latched",
    "LatchedSource",
    "MergeSnapshot",
    "OFFLINE_REPAIR_THRESHOLD",
    "QueryKind",
    "RepairAction",
    "SUSTAINED_FAILURE_THRESHOLD",
    "Undecided",
    "WatchdogAction",
    "observe_live_energy",
    "resolve_counter_source",
]
