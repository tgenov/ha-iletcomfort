"""The session energy counter source of combined mode (#314, #344, #347, #358).

In HA-primary mode with MQTT push, the cumulative energy counters can come
from a polled subtype or from the push energy frame. The dialect proposes a
candidate after each poll (``ProtocolAdapter.counter_source_candidate`` and
``counter_source_final``); this module holds the session policy that turns
those proposals into one latched source:

- the sealed state (:class:`Undecided` or :class:`Latched`, one value instead
  of four independent fields, #347);
- the pure transitions :func:`resolve_counter_source` (after a poll) and
  :func:`observe_live_energy` (after a live push energy frame);
- :class:`CounterSourceTracker`, the session holder that the health machine
  owns (restore once per dialect, reset on a dialect change);
- the ``entry.data`` record across restarts
  (:func:`counter_source_record`, :func:`stored_counter_source`).

This is session policy, not dialect logic, so it is outside ``protocols/``
(#358). The dialect keeps the meaning of a push energy frame (merge and
retained guard, ``protocols/push_energy.PushEnergyRules``).

Pure: no I/O and no Home Assistant import.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from typing import Any, Literal, TypeAlias

from .protocols import CounterSource

# HA-primary mode with push (#314): undecided polls in a row (the polled
# counter source keeps failing transiently) before live push energy frames
# become the session counter source.
UNDECIDED_POLLS_BEFORE_PUSH = 3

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


class CounterSourceTracker:
    """The session counter-source state of one health machine (#314, #347).

    The health machine owns one tracker next to its push energy ledger. A
    dialect change resets both (``AcquisitionHealthStateMachine.on_profile_check``).
    """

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
        """Apply this poll's dialect candidate (:func:`resolve_counter_source`).

        Returns the log events: an INFO line when a stored "poll" falls back
        to "push" (#347).
        """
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
        """Restore a counter source that an earlier run latched (#347).

        Once per dialect (``reset`` allows it again); a source that is
        already latched stays. "push" latches at once with ``final`` as
        stored; "poll" becomes a preference (``Undecided.prefer_poll``).
        """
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
    """Return the ``entry.data`` record of a latched source, else None (#347).

    ``dialect`` is ``protocols.dialect_label(sn8)``: a record of another
    dialect is not restored.
    """
    if not isinstance(state, Latched):
        return None
    return {"source": state.source, "final": state.final, "dialect": dialect}


def stored_counter_source(
    stored: object, dialect: str
) -> tuple[LatchedSource, bool] | None:
    """Return ``(source, final)`` of a valid stored record, else None (#347).

    None means the record is not valid or is from another dialect, and the
    caller clears it.
    """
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


__all__ = [
    "CounterSourceState",
    "CounterSourceTracker",
    "Latched",
    "LatchedSource",
    "UNDECIDED_POLLS_BEFORE_PUSH",
    "Undecided",
    "counter_source_record",
    "observe_live_energy",
    "resolve_counter_source",
    "stored_counter_source",
]
