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

Which of a polled subtype and the push frame gives the session counters (the
counter source) is session policy, not dialect logic: it is in
``counter_source.py`` next to the health machine (#358).

Pure: no I/O and no Home Assistant import.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Protocol

from ..api import ITSStatus

# (field name, ignored value, value in use) for each guarded counter.
IgnoredCounters = tuple[tuple[str, int, float], ...]
# The last retained-frame guard: the guarded field names and when (#334).
CounterGuard = tuple[tuple[str, ...], datetime | None]


class PushEnergyRules(Protocol):
    """Dialect semantics of an unsolicited push energy frame (#348)."""

    # The C3 subtype of the frame (ATW: 0x04); its ``raw_frames`` key.
    subtype: int
    # The shortest body (subtype byte included) that the MQTT push client
    # routes as an energy frame (``protocols.is_push_energy_frame``, #358).
    min_len: int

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

    def flags_contradict_status(self, merged: bytes, status: ITSStatus) -> bool:
        """Return True when ``merged`` operating flags contradict fresh ``status`` (#385)."""


class EnergyLedger:
    """Session state of the push energy frames (#129, #314, #334, #348)."""

    def __init__(self) -> None:
        self._merged: bytes | None = None
        self._last_frame: tuple[int, bytes] | None = None
        self._guard: CounterGuard | None = None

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

    def reset(self) -> None:
        """Forget everything (the dialect changed)."""
        self._merged = None
        self._last_frame = None
        self._guard = None

    def forget_frames(self) -> None:
        """Forget the merged and the last frame (phone app mode poll).

        The setup poll's freshly queried counters supersede any pushed energy
        state. The guard record stays for diagnostics, and the counter source
        (``counter_source.CounterSourceTracker``) is not touched.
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
    "EnergyLedger",
    "IgnoredCounters",
    "PushEnergyRules",
]
