"""Optional C3 subtype probe specification (#110)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class OptionalProbe:
    """One optional C3 subtype a dialect asks the coordinator to query (#110).

    The dialect only decides *what* to probe; the coordinator owns the
    session-scoped ``ProbeState`` (per ``subtype``), the client fetcher, the
    session-disable on a first ``ApiError`` and the transient cache fallback.
    ``requires`` names a subtype whose frame must be present in this poll's
    ``raw_frames`` (a fresh reply or the transient fallback) before this
    probe runs; probes run in the order returned.

    ``sanitize`` (optional) maps the reply body to the form that is stored.
    The coordinator applies it before the body goes into ``raw_frames`` or the
    transient cache, so identifiers in a reply (the ATW 0x10 unit serial)
    never reach diagnostics. It is not part of equality.
    """

    subtype: int
    label: str
    min_len: int
    requires: int | None = None
    sanitize: Callable[[bytes], bytes] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ProbeOutcome:
    """Session outcome of one optional subtype probe, for dialect decisions (#314).

    ``supported`` is the coordinator's ``ProbeState.supported``: True once a
    valid reply arrived (latched for the session), False after the first
    ``ApiError`` before any success, None while undecided. ``requested`` is
    True once the dialect asked for this subtype in this session; a None
    ``supported`` with ``requested`` False means "never asked" (for example
    ATW 0x10 when the 0x02 frame was never a schedule template).
    """

    supported: bool | None
    requested: bool
