"""Pure combined-mode telemetry merger and session counter-source policy (#314, #347, #513).

Co-locates all multi-source poll/push telemetry merging in one pure, sans-HA module:

- the sealed session counter-source state (:class:`Undecided` / :class:`Latched`),
  transitions (:func:`resolve_counter_source`, :func:`observe_live_energy`),
  session holder (:class:`CounterSourceTracker`), and ``entry.data`` persistence
  (:func:`counter_source_record`, :func:`stored_counter_source`);
- :class:`CombinedTelemetryMerger`, which owns the push :class:`EnergyLedger`,
  :class:`CounterSourceTracker`, pending-push status ordering, reused subtypes,
  post-outage stale flags, and the 3-poll contradiction guard (#385).

Pure: no I/O and no Home Assistant import.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from .protocols import (
    CounterSource,
    HeatPumpState,
    OverlayContext,
    ProbeOutcome,
    ProtocolAdapter,
    build_snapshot,
)
from .protocols.its import ITSSensors, ITSStatus
from .protocols.push_energy import CounterGuard, EnergyLedger

# HA-primary mode with push (#314): undecided polls in a row (the polled
# counter source keeps failing transiently) before live push energy frames
# become the session counter source.
UNDECIDED_POLLS_BEFORE_PUSH = 3

# Consecutive fresh polls whose status contradicts the cached push energy
# operating flags before those flags are marked stale/unknown (#385).
ENERGY_FLAG_CONTRADICTION_THRESHOLD = 3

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
type CounterSourceState = Undecided | Latched


def resolve_counter_source(
    state: CounterSourceState,
    candidate: CounterSource | None,
    *,
    final: bool,
) -> CounterSourceState:
    """Return the counter-source state after a poll decision (#314). Pure."""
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


class CounterSourceTracker:
    """The session counter-source state of one merger (#314, #347)."""

    def __init__(self) -> None:
        self._state: CounterSourceState = Undecided()
        # A stored counter source was restored for the current dialect (#347).
        self._restored = False

    @property
    def state(self) -> CounterSourceState:
        """The session counter-source state (#314, #347)."""
        return self._state

    @property
    def latched(self) -> LatchedSource | None:
        """The latched source, or None while it is not latched."""
        state = self._state
        return state.source if isinstance(state, Latched) else None

    def reset(self) -> None:
        """Forget the state and allow one more restore (the dialect changed)."""
        self._state = Undecided()
        self._restored = False

    def decide(
        self, candidate: CounterSource | None, *, final: bool
    ) -> tuple[tuple[int, str], ...]:
        """Apply this poll's dialect candidate (:func:`resolve_counter_source`)."""
        before = self._state
        if isinstance(before, Latched):
            return ()
        after = resolve_counter_source(before, candidate, final=final)
        self._state = after
        if before.prefer_poll and isinstance(after, Latched) and after.source == "push":
            return (
                (
                    logging.INFO,
                    "The stored counter source poll cannot deliver this "
                    "session; using push",
                ),
            )
        return ()

    def observe_live(self) -> None:
        """A live (not retained) push energy frame arrived (:func:`observe_live_energy`)."""
        self._state = observe_live_energy(self._state)

    def restore(self, source: LatchedSource, *, final: bool) -> None:
        """Restore a counter source that an earlier run latched (#347)."""
        state = self._state
        if self._restored or isinstance(state, Latched):
            return
        self._restored = True
        if source == "push":
            self._state = Latched(
                source="push", final=final, polls=state.polls, live_seen=state.live_seen
            )
        else:
            self._state = replace(state, prefer_poll=True)


def counter_source_record(
    state: CounterSourceState, dialect: str
) -> dict[str, Any] | None:
    """Return the ``entry.data`` record of a latched source, else None (#347)."""
    if not isinstance(state, Latched):
        return None
    return {"source": state.source, "final": state.final, "dialect": dialect}


def stored_counter_source(
    stored: object, dialect: str
) -> tuple[LatchedSource, bool] | None:
    """Return ``(source, final)`` of a valid stored record, else None (#347)."""
    source = stored.get("source") if isinstance(stored, dict) else None
    final = stored.get("final") if isinstance(stored, dict) else None
    if (
        not isinstance(stored, dict)
        or source not in ("poll", "push")
        or not isinstance(final, bool)
        or stored.get("dialect") != dialect
    ):
        return None
    return ("poll" if source == "poll" else "push"), final


@dataclass(frozen=True)
class MergeSnapshot:
    """Immutable poll/push merge projection for diagnostics (#345)."""

    counter_source: CounterSource | None = None
    counter_source_latched: bool = False
    counter_source_final: bool = False
    undecided_polls: int = 0
    live_energy_seen: bool = False
    reused_subtypes: tuple[int, ...] = ()
    energy_flags_stale: bool = False


@dataclass(frozen=True)
class PollMergeResult:
    """Output of merging one completed poll with cached/pending push telemetry."""

    status: ITSStatus
    state: HeatPumpState
    log_events: tuple[tuple[int, str], ...] = ()
    persist_counter_source: bool = False


@dataclass(frozen=True)
class EnergyMergeResult:
    """Output of merging one unsolicited MQTT push energy frame."""

    state: HeatPumpState | None = None
    log_events: tuple[tuple[int, str], ...] = ()
    persist_counter_source: bool = False


class CombinedTelemetryMerger:
    """Pure multi-source poll/push telemetry merger (#314, #347, #385, #513)."""

    def __init__(self) -> None:
        self._energy = EnergyLedger()
        self._counter_source = CounterSourceTracker()
        self._status_received_at: datetime | None = None
        self._status_source: str | None = None
        self._energy_received_at: datetime | None = None
        self._pending_push_status: tuple[ITSStatus, datetime, float] | None = None
        self._reused_subtypes: frozenset[int] = frozenset()
        self._push_outage_exceeded = False
        self._energy_flags_stale = False
        self._energy_flag_contradiction_polls = 0

    def reset(self) -> None:
        """Reset all dialect-scoped merge state (e.g. when the resolved dialect changes)."""
        self._energy.reset()
        self._counter_source.reset()
        self._pending_push_status = None
        self._reused_subtypes = frozenset()
        self._energy_flags_stale = False
        self._energy_flag_contradiction_polls = 0

    @property
    def counter_source_state(self) -> CounterSourceState:
        return self._counter_source.state

    @property
    def snapshot(self) -> MergeSnapshot:
        """Current immutable poll/push merge projection (#345)."""
        state = self._counter_source.state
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
        return self._push_outage_exceeded

    @property
    def push_data_live(self) -> bool:
        return not self._push_outage_exceeded

    @property
    def energy_counter_guard(self) -> CounterGuard | None:
        return self._energy.guard

    @property
    def atw_energy_notify(self) -> bytes | None:
        return self._energy.merged

    @atw_energy_notify.setter
    def atw_energy_notify(self, value: bytes | None) -> None:
        self._energy.merged = value

    def restore_counter_source(
        self, source: LatchedSource, *, final: bool, combined: bool
    ) -> None:
        if combined:
            self._counter_source.restore(source, final=final)

    def overlay_context(
        self, *, regular_polling: bool, combined: bool
    ) -> OverlayContext | None:
        """Return the overlay context for a snapshot build (#314)."""
        if not regular_polling:
            if self._energy_flags_stale:
                return OverlayContext(energy_flags_stale=True)
            return None
        if not combined:
            return OverlayContext(
                regular_polling=True,
                counter_source="undecided",
                reused_subtypes=self._reused_subtypes,
            )
        latched = self._counter_source.latched
        source: CounterSource = latched if latched is not None else "undecided"
        return OverlayContext(
            regular_polling=True,
            counter_source=source,
            reused_subtypes=self._reused_subtypes,
            energy_flags_stale=self._energy_flags_stale,
        )

    def _stamp(self, state: HeatPumpState) -> HeatPumpState:
        return replace(
            state,
            status_received_at=self._status_received_at,
            status_source=self._status_source,
            energy_received_at=self._energy_received_at,
        )

    def build_state(
        self,
        adapter: ProtocolAdapter,
        status: ITSStatus,
        sensors: ITSSensors | None,
        raw_frames: Mapping[int, bytes],
        *,
        retained_subtypes: bool,
        regular_polling: bool,
        combined: bool,
    ) -> HeatPumpState:
        """Build and timestamp a snapshot with the current energy overlay and context."""
        return self._stamp(
            build_snapshot(
                adapter,
                status,
                sensors,
                raw_frames,
                retained_subtypes=retained_subtypes,
                energy_notify=self._energy.merged,
                context=self.overlay_context(
                    regular_polling=regular_polling, combined=combined
                ),
            )
        )

    def _resolve_counter_source(
        self, adapter: ProtocolAdapter, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> tuple[tuple[int, str], ...]:
        if self._counter_source.latched is not None:
            return ()
        decision = adapter.counter_source_decision(probe_outcomes)
        return self._counter_source.decide(
            decision.source if decision is not None else None,
            final=decision.final if decision is not None else False,
        )

    def _check_energy_flag_contradiction(
        self,
        adapter: ProtocolAdapter,
        status: ITSStatus,
        *,
        combined: bool,
        fresh_status: bool,
    ) -> tuple[tuple[int, str], ...]:
        if not combined or not fresh_status or self._energy_flags_stale:
            return ()
        rules = adapter.push_energy
        merged = self._energy.merged
        if rules is None or merged is None:
            self._energy_flag_contradiction_polls = 0
            return ()
        if not rules.flags_contradict_status(merged, status):
            self._energy_flag_contradiction_polls = 0
            return ()
        self._energy_flag_contradiction_polls += 1
        if self._energy_flag_contradiction_polls < ENERGY_FLAG_CONTRADICTION_THRESHOLD:
            return ()
        self._energy_flags_stale = True
        self._energy_flag_contradiction_polls = 0
        return (
            (
                logging.INFO,
                f"Push energy operating flags contradicted fresh status for "
                f"{ENERGY_FLAG_CONTRADICTION_THRESHOLD} consecutive polls; "
                f"marking flags unknown until the next live push",
            ),
        )

    def merge_poll(
        self,
        adapter: ProtocolAdapter,
        *,
        status: ITSStatus,
        sensors: ITSSensors,
        raw_frames: dict[int, bytes],
        status_received_at: datetime | None,
        probe_outcomes: Mapping[int, ProbeOutcome] | None,
        reused_subtypes: frozenset[int],
        poll_started_at: float | None,
        regular_polling: bool,
        combined: bool,
    ) -> PollMergeResult:
        """Merge a completed poll with pending push status and cached push energy."""
        self._reused_subtypes = frozenset(reused_subtypes)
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

        if regular_polling:
            raw_frames = self._energy.with_last_frame(raw_frames)
        else:
            self._energy.forget_frames()

        contradiction_logs = self._check_energy_flag_contradiction(
            adapter,
            status,
            combined=combined,
            fresh_status=status_received_at is not None or pushed_status_won,
        )
        state = self.build_state(
            adapter,
            status,
            sensors,
            raw_frames,
            retained_subtypes=pushed_status_won,
            regular_polling=regular_polling,
            combined=combined,
        )
        return PollMergeResult(
            status=status,
            state=state,
            log_events=source_logs + contradiction_logs,
            persist_counter_source=combined and self._counter_source.latched is not None,
        )

    def merge_push_status(
        self,
        adapter: ProtocolAdapter,
        status: ITSStatus,
        *,
        now: float,
        cached_state: HeatPumpState,
        received_at: datetime | None,
        regular_polling: bool,
        combined: bool,
    ) -> tuple[HeatPumpState, ITSStatus]:
        """Merge an incoming pushed 0x01 status onto cached sensors/subtypes."""
        if received_at is not None:
            self._status_received_at = received_at
            self._status_source = "push"
        decoded_status = adapter.decode_status(status)
        if combined and received_at is not None:
            self._pending_push_status = (decoded_status, received_at, now)
        rules = adapter.push_energy
        merged = self._energy.merged
        if (
            rules is None
            or merged is None
            or not rules.flags_contradict_status(merged, decoded_status)
        ):
            self._energy_flag_contradiction_polls = 0
        raw_frames = dict(cached_state.raw_frames)
        if decoded_status.raw_body:
            raw_frames[0x01] = bytes(decoded_status.raw_body)
        state = self.build_state(
            adapter,
            decoded_status,
            cached_state.sensors,
            raw_frames,
            retained_subtypes=True,
            regular_polling=regular_polling,
            combined=combined,
        )
        return state, decoded_status

    def merge_push_energy(
        self,
        adapter: ProtocolAdapter,
        energy_body: bytes,
        *,
        cached_state: HeatPumpState | None,
        received_at: datetime | None,
        retained: bool,
        observed_at: datetime | None,
        regular_polling: bool,
        combined: bool,
    ) -> EnergyMergeResult:
        """Merge an unsolicited MQTT 0x04 push energy frame onto cached state."""
        rules = adapter.push_energy
        if cached_state is None or rules is None:
            return EnergyMergeResult()
        if not energy_body or energy_body[0] != rules.subtype:
            subtype = f"0x{energy_body[0]:02X}" if energy_body else "none"
            return EnergyMergeResult(
                log_events=(
                    (
                        logging.DEBUG,
                        f"MQTT energy frame subtype {subtype} ignored: the selected "
                        f"dialect's push energy subtype is 0x{rules.subtype:02X}",
                    ),
                )
            )
        raw_frames = dict(cached_state.raw_frames)
        raw_frames[rules.subtype] = bytes(energy_body)
        if received_at is not None:
            self._energy_received_at = received_at
            self._energy_flags_stale = False
            self._energy_flag_contradiction_polls = 0
            self._counter_source.observe_live()
        latched_poll = self._counter_source.latched == "poll"
        log_events = self._energy.record(
            rules,
            energy_body,
            guard_with=(
                cached_state.status if retained and not latched_poll else None
            ),
            observed_at=observed_at,
        )
        state = self.build_state(
            adapter,
            cached_state.status,
            cached_state.sensors,
            raw_frames,
            retained_subtypes=True,
            regular_polling=regular_polling,
            combined=combined,
        )
        return EnergyMergeResult(
            state=state,
            log_events=log_events,
            persist_counter_source=combined and self._counter_source.latched is not None,
        )

    def mark_outage_exceeded(self, *, combined: bool) -> None:
        if combined:
            self._push_outage_exceeded = True

    def clear_outage(self) -> None:
        self._push_outage_exceeded = False
        self._energy_flag_contradiction_polls = 0

    def mark_link_restored(
        self,
        adapter: ProtocolAdapter,
        *,
        cached_state: HeatPumpState | None,
        regular_polling: bool,
        combined: bool,
    ) -> HeatPumpState | None:
        """End a combined-mode outage; rebuild state with stale flags when needed."""
        if not self._push_outage_exceeded:
            return None
        self._push_outage_exceeded = False
        if not combined:
            return None
        self._energy_flags_stale = True
        self._energy_flag_contradiction_polls = 0
        if cached_state is None:
            return None
        return self.build_state(
            adapter,
            cached_state.status,
            cached_state.sensors,
            dict(cached_state.raw_frames),
            retained_subtypes=True,
            regular_polling=regular_polling,
            combined=combined,
        )

    def mark_phone_app_flags_stale(
        self,
        adapter: ProtocolAdapter,
        *,
        cached_state: HeatPumpState | None,
        regular_polling: bool,
        combined: bool,
    ) -> HeatPumpState | None:
        """Mark push energy flags stale after a phone-app MQTT outage (#368)."""
        self._energy_flags_stale = True
        if cached_state is None:
            return None
        return self.build_state(
            adapter,
            cached_state.status,
            cached_state.sensors,
            dict(cached_state.raw_frames),
            retained_subtypes=True,
            regular_polling=regular_polling,
            combined=combined,
        )


__all__ = [
    "CombinedTelemetryMerger",
    "CounterSourceState",
    "CounterSourceTracker",
    "ENERGY_FLAG_CONTRADICTION_THRESHOLD",
    "EnergyMergeResult",
    "Latched",
    "LatchedSource",
    "MergeSnapshot",
    "PollMergeResult",
    "UNDECIDED_POLLS_BEFORE_PUSH",
    "Undecided",
    "counter_source_record",
    "observe_live_energy",
    "resolve_counter_source",
    "stored_counter_source",
]
