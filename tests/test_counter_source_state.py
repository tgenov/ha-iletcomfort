"""The sealed session counter-source state (#347, epic #343).

``resolve_counter_source`` and ``observe_live_energy`` are the pure rules that
the health machine applies after each poll and each live 0x04 frame (#314,
#344). One immutable state replaces the four independent fields, so an
impossible combination cannot exist.
"""

from __future__ import annotations

import dataclasses
import logging

import pytest

from custom_components.iletcomfort.telemetry_merge import (
    UNDECIDED_POLLS_BEFORE_PUSH,
    CounterSourceTracker,
    Latched,
    Undecided,
    counter_source_record,
    observe_live_energy,
    resolve_counter_source,
    stored_counter_source,
)


def test_a_confirmed_poll_source_latches_at_once() -> None:
    state = resolve_counter_source(Undecided(), "poll", final=True)
    assert state == Latched(source="poll", final=True)


def test_a_final_push_latches_at_once_without_a_live_frame() -> None:
    state = resolve_counter_source(Undecided(), "push", final=True)
    assert state == Latched(source="push", final=True)


def test_a_push_that_is_not_final_waits_for_a_live_frame() -> None:
    state = resolve_counter_source(Undecided(), "push", final=False)
    assert state == Undecided(candidate="push")
    state = observe_live_energy(state)
    assert state == Latched(source="push", final=False, live_seen=True)


def test_a_push_after_a_live_frame_latches_on_the_poll() -> None:
    state = observe_live_energy(Undecided())
    assert state == Undecided(live_seen=True)
    state = resolve_counter_source(state, "push", final=False)
    assert state == Latched(source="push", final=False, live_seen=True)


def test_undecided_polls_count_and_take_push_only_with_live_frames() -> None:
    state: Undecided | Latched = Undecided()
    for polls in range(1, UNDECIDED_POLLS_BEFORE_PUSH + 2):
        state = resolve_counter_source(state, "undecided", final=False)
        assert state == Undecided(candidate="undecided", polls=polls)

    state = observe_live_energy(Undecided(candidate="undecided", polls=2))
    state = resolve_counter_source(state, "undecided", final=False)
    assert state == Latched(source="push", final=False, polls=3, live_seen=True)


def test_a_decided_candidate_resets_the_undecided_count() -> None:
    state = resolve_counter_source(
        Undecided(candidate="undecided", polls=2), "push", final=False
    )
    assert state == Undecided(candidate="push", polls=0)


def test_no_candidate_is_never_final_and_never_latches() -> None:
    state = resolve_counter_source(Undecided(), None, final=True)
    assert state == Undecided()


@pytest.mark.parametrize("candidate", ["poll", "push", "undecided", None])
def test_a_latched_source_never_changes(candidate: str | None) -> None:
    latched = Latched(source="push", final=True, polls=1)
    assert resolve_counter_source(latched, candidate, final=True) is latched  # type: ignore[arg-type]
    assert observe_live_energy(latched) == Latched(
        source="push", final=True, polls=1, live_seen=True
    )


def test_the_states_are_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        Undecided().polls = 1  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        Latched(source="poll").source = "push"  # type: ignore[misc]


# -- a stored "poll" is a preference (#347) ------------------------------------------


def test_a_preferred_poll_latches_when_the_polled_source_is_confirmed() -> None:
    state = resolve_counter_source(Undecided(prefer_poll=True), "poll", final=True)
    assert state == Latched(source="poll", final=True)


def test_a_preferred_poll_falls_back_to_a_final_push_at_once() -> None:
    state = resolve_counter_source(Undecided(prefer_poll=True), "push", final=True)
    assert state == Latched(source="push", final=True)


def test_a_preferred_poll_waits_on_a_push_that_is_not_final() -> None:
    state: Undecided | Latched = observe_live_energy(Undecided(prefer_poll=True))
    assert state == Undecided(live_seen=True, prefer_poll=True)  # no latch on live
    for polls in range(1, UNDECIDED_POLLS_BEFORE_PUSH):
        state = resolve_counter_source(state, "push", final=False)
        assert state == Undecided(
            candidate="undecided", polls=polls, live_seen=True, prefer_poll=True
        )
        state = observe_live_energy(state)
        assert isinstance(state, Undecided)
    state = resolve_counter_source(state, "push", final=False)
    assert state == Latched(
        source="push", final=False, polls=UNDECIDED_POLLS_BEFORE_PUSH, live_seen=True
    )


def test_a_preferred_poll_without_live_frames_keeps_waiting() -> None:
    state: Undecided | Latched = Undecided(prefer_poll=True)
    for _ in range(UNDECIDED_POLLS_BEFORE_PUSH + 2):
        state = resolve_counter_source(state, "push", final=False)
    assert isinstance(state, Undecided)


# -- the session tracker and the stored record (#358) --------------------------------


def test_the_tracker_restores_once_per_dialect() -> None:
    tracker = CounterSourceTracker()
    tracker.restore("poll", final=True)
    assert tracker.state == Undecided(prefer_poll=True)
    tracker.restore("push", final=True)  # a second restore is ignored
    assert tracker.state == Undecided(prefer_poll=True)
    tracker.reset()  # a dialect change allows one more restore
    assert tracker.state == Undecided()
    tracker.restore("push", final=False)
    assert tracker.state == Latched(source="push", final=False)
    assert tracker.latched == "push"


def test_the_tracker_logs_the_fallback_of_a_stored_poll() -> None:
    tracker = CounterSourceTracker()
    tracker.restore("poll", final=False)
    assert tracker.decide("push", final=True) == (
        (
            logging.INFO,
            "The stored counter source poll cannot deliver this session; using push",
        ),
    )
    assert tracker.state == Latched(source="push", final=True)
    assert tracker.decide("poll", final=True) == ()  # latched stays
    tracker.observe_live()
    assert tracker.state == Latched(source="push", final=True, live_seen=True)


def test_only_a_latched_source_gives_a_record() -> None:
    assert counter_source_record(Undecided(candidate="push"), "ATW") is None
    assert counter_source_record(Latched(source="poll", final=True), "ATW") == {
        "source": "poll",
        "final": True,
        "dialect": "ATW",
    }


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"source": "push", "final": False, "dialect": "ATW"}, ("push", False)),
        ({"source": "poll", "final": True, "dialect": "ATW"}, ("poll", True)),
        ({"source": "push", "final": False, "dialect": "STANDARD"}, None),
        ({"source": "undecided", "final": False, "dialect": "ATW"}, None),
        ({"source": "push", "final": "yes", "dialect": "ATW"}, None),
        ({"source": "push", "final": False}, None),
        ("push", None),
        (["push"], None),
    ],
)
def test_a_stored_record_is_restored_only_when_valid(
    stored: object, expected: tuple[str, bool] | None
) -> None:
    assert stored_counter_source(stored, "ATW") == expected
