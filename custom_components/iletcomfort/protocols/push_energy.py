"""The push energy ledger: merged MQTT energy frames of one session (#348).

Some dialects receive an unsolicited MQTT energy frame (ATW: subtype 0x04,
``C3EnergyBody``, #129). The dialect owns what such a frame means
(``ProtocolAdapter.push_energy``, a stateless :class:`PushEnergyRules`):
its subtype, how a new frame merges with the earlier state (sentinel
fields keep the last valid value), and which counters a *retained* broker
replay must not lower (#334, #344).

:class:`EnergyLedger` holds the session state of those frames: the merged
frame that the overlay applies, the literal last frame (kept across polls
for ``raw_frames`` in HA-primary mode, #314) and the last retained-frame
guard (diagnostics). The health machine owns one ledger and asks the
dialect of each event for its rules, so it never names a subtype or a
counter. The ledger state does not depend on the dialect: a dialect change
resets it (``AcquisitionHealthStateMachine.on_profile_check``).

Pure: no I/O and no Home Assistant import.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import logging
from typing import Literal, Protocol, TypeAlias

from ..api import ITSStatus
from .probes import CounterSource

# HA-primary mode with push (#314): undecided polls in a row (the polled
# counter source keeps failing transiently) before live push energy frames
# become the session counter source.
UNDECIDED_POLLS_BEFORE_PUSH = 3

# (field name, ignored value, value in use) for each guarded counter.
IgnoredCounters = tuple[tuple[str, int, float], ...]
# The last retained-frame guard: the guarded field names and when (#334).
CounterGuard = tuple[tuple[str, ...], datetime | None]


class PushEnergyRules(Protocol):
    """Dialect semantics of an unsolicited push energy frame (#348)."""

    # The C3 subtype of the frame (ATW: 0x04); its ``raw_frames`` key.
    subtype: int

    def merge(self, previous: bytes | None, frame: bytes) -> bytes:
        """Return ``frame`` with invalid fields carried over from ``previous``."""

    def guard_retained(
        self, frame: bytes, status: ITSStatus, merged: bytes | None
    ) -> tuple[bytes, IgnoredCounters]:
        """Keep the counters in use when a *retained* ``frame`` is lower.

        ``status`` is the published status (its counters are in use) and
        ``merged`` the ledger's merged frame. Returns the guarded frame and
        each ignored counter.
        """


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


class EnergyLedger:
    """Session state of the push energy frames (#129, #314, #334, #348)."""

    def __init__(self) -> None:
        self._merged: bytes | None = None
        self._last_frame: tuple[int, bytes] | None = None
        self._guard: CounterGuard | None = None
        # HA-primary mode (#314): the session energy counter source, latched
        # so it never alternates (one sealed state, #347).
        self._counter_source: CounterSourceState = Undecided()
        # A stored counter source was restored for the current dialect (#347).
        self._counter_source_restored = False

    @property
    def merged(self) -> bytes | None:
        """The merged, sentinel-filtered frame the overlay applies."""
        return self._merged

    @merged.setter
    def merged(self, value: bytes | None) -> None:
        self._merged = value

    @property
    def guard(self) -> CounterGuard | None:
        """The last retained-frame counter guard (#334): field names and time."""
        return self._guard

    @property
    def counter_source(self) -> CounterSourceState:
        """The session counter-source state (#314, #347)."""
        return self._counter_source

    def reset(self) -> None:
        """Forget everything (the dialect changed)."""
        self._merged = None
        self._last_frame = None
        self._guard = None
        self._counter_source = Undecided()
        self._counter_source_restored = False

    def decide_counter_source(
        self, candidate: CounterSource | None, *, final: bool
    ) -> tuple[tuple[int, str], ...]:
        """Apply this poll's dialect candidate (:func:`resolve_counter_source`).

        Returns the log events: an INFO line when a stored "poll" falls back
        to "push" (#347).
        """
        before = self._counter_source
        if isinstance(before, Latched):
            return ()
        after = resolve_counter_source(before, candidate, final=final)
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

    def observe_live(self) -> None:
        """A live (not retained) push energy frame arrived (:func:`observe_live_energy`)."""
        self._counter_source = observe_live_energy(self._counter_source)

    def restore_counter_source(self, source: LatchedSource, *, final: bool) -> None:
        """Restore a counter source that an earlier run latched (#347).

        Once per dialect (``reset`` allows it again); a source that is
        already latched stays. "push" latches at once with ``final`` as
        stored; "poll" becomes a preference (``Undecided.prefer_poll``).
        """
        state = self._counter_source
        if self._counter_source_restored or isinstance(state, Latched):
            return
        self._counter_source_restored = True
        if source == "push":
            self._counter_source = Latched(
                source="push", final=final, polls=state.polls, live_seen=state.live_seen
            )
        else:
            self._counter_source = replace(state, prefer_poll=True)

    def forget_frames(self) -> None:
        """Forget the merged and the last frame (phone app mode poll).

        The setup poll's freshly queried counters supersede any pushed energy
        state. The guard record stays for diagnostics.
        """
        self._merged = None
        self._last_frame = None

    def with_last_frame(self, raw_frames: dict[int, bytes]) -> dict[int, bytes]:
        """Return ``raw_frames`` with the last push frame when it has none (#314).

        A poll does not re-query the push frame, so in HA-primary mode its
        state (flags, and counters on a unit that takes them from push)
        stays across polls.
        """
        if self._last_frame is None:
            return raw_frames
        subtype, frame = self._last_frame
        if subtype in raw_frames:
            return raw_frames
        return {**raw_frames, subtype: frame}

    def record(
        self,
        rules: PushEnergyRules,
        frame: bytes,
        *,
        guard_with: ITSStatus | None,
        observed_at: datetime | None,
    ) -> tuple[tuple[int, str], ...]:
        """Merge a push energy frame into the ledger; return the log events.

        ``guard_with`` is the published status when the frame is a retained
        broker replay that must not lower a counter in use (#334), else None
        (a live frame is never guarded). The ignored values are logged at
        DEBUG, as the cause evidence, and recorded with ``observed_at``.
        """
        body = bytes(frame)
        self._last_frame = (rules.subtype, body)
        merge_body = body
        log_events: tuple[tuple[int, str], ...] = ()
        if guard_with is not None:
            merge_body, ignored = rules.guard_retained(merge_body, guard_with, self._merged)
            log_events = tuple(
                (
                    logging.DEBUG,
                    f"MQTT 0x{rules.subtype:02x} frame retain=True: ignored lower "
                    f"{name} {value}, kept {current}",
                )
                for name, value, current in ignored
            )
            if ignored:
                self._guard = (tuple(name for name, _, _ in ignored), observed_at)
        self._merged = rules.merge(self._merged, merge_body)
        return log_events


__all__ = [
    "CounterGuard",
    "CounterSourceState",
    "EnergyLedger",
    "IgnoredCounters",
    "Latched",
    "LatchedSource",
    "PushEnergyRules",
    "UNDECIDED_POLLS_BEFORE_PUSH",
    "Undecided",
    "observe_live_energy",
    "resolve_counter_source",
]
