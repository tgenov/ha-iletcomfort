"""Optional C3 subtype probe specification (#110)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class OptionalProbe:
    """One optional C3 subtype a dialect asks the coordinator to query (#110).

    The dialect only decides *what* to probe; the coordinator owns the
    session-scoped ``ProbeState``, the client call, the session-disable on a
    first ``ApiError`` and the transient cache fallback (#348).
    ``requires`` names a subtype whose frame must be present in this poll's
    ``raw_frames`` (a fresh reply or the transient fallback) before this
    probe runs; probes run in the order returned.

    ``expected_types`` (optional) lists accepted reply body-type bytes; when
    empty, only ``(subtype,)`` is accepted. ``command`` (optional) overrides
    the default standard C3 query hex for ``subtype``. ``validate`` (optional)
    checks the reply body and raises ``ValueError`` when the frame is not a
    valid reply for this probe. ``query_label`` (optional) names the probe in
    wire-level debug logs and ``ApiError`` messages (defaults to ``label``).
    ``capability`` is the key of the session ``ProbeState`` in
    ``OptionalProbeRunner`` (#360). ``diagnostics_key`` is the key of that
    state in the diagnostics ``probes`` block (``probes_as_dict``); it is a
    contract with the diagnostics file and must not change. With these keys
    the coordinator never names a dialect subtype (AGENTS.md §4).

    ``sanitize`` (optional) maps the reply body to the form that is stored.
    The client and probe runner apply it before the body goes into
    ``raw_frames`` or the transient cache, so identifiers in a reply (the
    ATW 0x10 unit serial) never reach diagnostics. It is not part of equality.
    """

    subtype: int
    label: str
    min_len: int
    requires: int | None = None
    sanitize: Callable[[bytes], bytes] | None = field(default=None, compare=False)
    expected_types: tuple[int, ...] = ()
    command: str | None = None
    validate: Callable[[bytes], object] | None = field(default=None, compare=False)
    query_label: str = ""
    capability: str = field(kw_only=True)
    diagnostics_key: str = field(kw_only=True)


@dataclass(frozen=True)
class ProbeOutcome:
    """Outcome of one optional subtype probe after a poll, for dialect decisions (#314).

    ``supported`` is the coordinator's session ``ProbeState.supported``: True
    once a valid reply arrived (latched for the session), False after the
    first ``ApiError`` before any success, None while undecided.
    ``requested`` is True when the dialect asked for this subtype in *this*
    poll (for example ATW 0x10 only when this poll's 0x02 frame is a
    schedule template).
    """

    supported: bool | None
    requested: bool


# Where a dialect's cumulative energy counters come from (#314):
# "poll" (a polled subtype, e.g. ATW 0x10), "push" (the MQTT energy frame,
# e.g. ATW 0x04), or "undecided" (no counters from push until decided).
CounterSource = Literal["poll", "push", "undecided"]


@dataclass(frozen=True)
class CounterSourceDecision:
    """Atomic dialect counter-source proposal and finality for one poll (#314, #512).

    ``source`` is the proposed counter source for this poll; ``final`` is True
    when the outcome can no longer change for the session (latched at once).
    """

    source: CounterSource
    final: bool


@dataclass(frozen=True)
class OverlayContext:
    """Session facts ``apply_overlays`` needs beyond the frames (#314).

    ``regular_polling`` is True in HA-primary mode (the poll runs every
    interval; pushes arrive only with "Also receive MQTT push" on).
    ``counter_source`` is the health machine's session counter source (None:
    the rule before #314, used in phone app mode only). In HA-primary mode it
    is always a latched source or "undecided", never an unlatched candidate
    (#344); without push requested it is always "undecided" (#347). ``reused_subtypes`` are
    ``raw_frames`` entries that a poll reused from an earlier poll without
    asking again: only their cumulative counters may be applied, never their
    live telemetry.
    """

    regular_polling: bool = False
    counter_source: CounterSource | None = None
    reused_subtypes: frozenset[int] = frozenset()
    # After an MQTT outage longer than the grace period (#315): the 0x04
    # status flags are unknown until the next 0x04 frame.
    energy_flags_stale: bool = False
