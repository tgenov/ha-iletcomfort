"""Run the optional C3 subtype probes a dialect asks for in one poll (#348).

The dialect decides *what* to probe (``ProtocolAdapter.optional_probes``),
which probes exist (``probe_catalogue``) and which confirmed subtypes a poll
may reuse without asking again (``reusable_subtypes``). This runner owns the
rest, so the coordinator never names a dialect subtype:

- the session probe state (one ``ProbeState`` per probe, in
  ``DeviceCapabilities``, keyed by ``OptionalProbe.capability``): a first
  ``ApiError`` or invalid reply disables the probe for the session
  (AGENTS.md §4), a later error is transient;
- the last valid reply per subtype, reused on a transient error and for a
  reusable subtype that this poll did not ask for;
- the subtypes asked for in the current poll, for the probe outcomes.

No Home Assistant import: blocking client calls run through ``run_blocking``
(``hass.async_add_executor_job`` in the coordinator).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import logging
from typing import Any

from .api import ApiError, AuthError, ITSStatus
from .capabilities import DeviceCapabilities, ProbeState
from .protocols import OptionalProbe, ProbeOutcome, ProtocolAdapter

_LOGGER = logging.getLogger(__name__)

RunBlocking = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class ProbeRound:
    """The result of the optional probes in one poll (#348).

    - ``raw_frames``: the poll's frames with every optional reply added (a
      fresh reply, the transient fallback, or a reused frame).
    - ``outcomes``: the session outcome of each probe in the dialect's
      ``probe_catalogue`` (``counter_source_candidate`` input).
    - ``reused``: the subtypes taken from an earlier poll without asking
      again (``OverlayContext.reused_subtypes``).
    """

    raw_frames: dict[int, bytes]
    outcomes: dict[int, ProbeOutcome]
    reused: frozenset[int]


class OptionalProbeRunner:
    """Session probe state and the last valid reply of each optional subtype."""

    def __init__(
        self, capabilities: DeviceCapabilities, *, run_blocking: RunBlocking
    ) -> None:
        self._capabilities = capabilities
        self._run_blocking = run_blocking
        # Last valid optional subtype bodies, retained as transient-error
        # fallback so a single cloud blip never drops telemetry to unknown or
        # resets TOTAL_INCREASING energy (#118).
        self.last_frames: dict[int, bytes] = {}
        # Optional subtypes the dialect asked for in the current poll (#314):
        # an undecided probe that is asked again differs from one not asked.
        self._requested: set[int] = set()

    def reset(self) -> None:
        """Forget every probe decision and reply (the dialect changed)."""
        self.last_frames.clear()
        self._requested.clear()
        self._capabilities.reset_probes()

    def probe_state(self, spec: OptionalProbe) -> ProbeState:
        """Return the session ``ProbeState`` that ``spec`` names."""
        return self._capabilities.probe(spec.capability)

    async def async_run(
        self,
        adapter: ProtocolAdapter,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        client: Any,
        appliance_code: str,
        regular_polling: bool,
        zone1_latched: bool,
    ) -> ProbeRound:
        """Run this poll's probes, then the reuse step; return the round.

        Units that reject a subtype on the initial probe (e.g. code=1214 on
        Rotenso) latch unsupported; transient errors after a subtype is
        confirmed retry on the next poll and reuse its last frame.

        A confirmed reusable subtype (ATW: 0x10 and its 0x0A run hours) that
        this poll did not ask for is reused from the last poll, as on a
        transient error, so the counters keep their polled value and never
        fall back to another source (#314). It is marked reused: the dialect
        then applies only its cumulative counters, never its live telemetry,
        which would hide this poll's fresh 0x02 values. The dialect returns no
        reusable subtype in phone app mode, which keeps the rule before #314.

        ``zone1_latched`` is passed to ``optional_probes`` (the KJRH-120L asks
        for 0x05 only on a unit with a Zone 1, #69).
        """
        frames = dict(raw_frames)
        self._requested = set()
        for spec in adapter.optional_probes(status, frames, zone1_latched=zone1_latched):
            self._requested.add(spec.subtype)
            if spec.requires is not None and spec.requires not in frames:
                continue
            await self._async_probe(spec, frames, client, appliance_code)

        reused: set[int] = set()
        catalogue = {spec.subtype: spec for spec in adapter.probe_catalogue}
        for subtype in adapter.reusable_subtypes(regular_polling=regular_polling):
            if (
                self.probe_state(catalogue[subtype]).supported is True
                and subtype not in frames
                and subtype in self.last_frames
            ):
                frames[subtype] = self.last_frames[subtype]
                reused.add(subtype)

        return ProbeRound(
            raw_frames=frames,
            outcomes=self.outcomes(adapter),
            reused=frozenset(reused),
        )

    def outcomes(self, adapter: ProtocolAdapter) -> dict[int, ProbeOutcome]:
        """Return the session outcome of each probe the dialect can ask (#314)."""
        return {
            spec.subtype: ProbeOutcome(
                supported=self.probe_state(spec).supported,
                requested=spec.subtype in self._requested,
            )
            for spec in adapter.probe_catalogue
        }

    async def _async_probe(
        self,
        spec: OptionalProbe,
        raw_frames: dict[int, bytes],
        client: Any,
        appliance_code: str,
    ) -> bytes | None:
        """Probe one optional C3 subtype, disabling for the session on ApiError."""
        subtype, label, min_len = spec.subtype, spec.label, spec.min_len
        probe = self.probe_state(spec)
        if not probe.should_probe:
            return None
        try:
            if getattr(client, "uses_async_transport", False) is True:
                async_fetcher: Callable[[str], Awaitable[bytes]] = getattr(
                    client, f"async_{spec.fetcher}"
                )
                body = await async_fetcher(appliance_code)
            else:
                fetcher: Callable[[str], bytes] = getattr(client, spec.fetcher)
                body = await self._run_blocking(fetcher, appliance_code)
        except AuthError:
            raise
        except ApiError as err:
            if probe.supported is None:
                probe.mark_unsupported(str(err))
                _LOGGER.info(
                    "Optional subtype 0x%02X %s not supported (%s); "
                    "disabling 0x%02X polling for this session",
                    subtype,
                    label,
                    err,
                    subtype,
                )
            else:
                _LOGGER.debug(
                    "Transient optional subtype 0x%02X %s ApiError (retrying next poll): %s",
                    subtype,
                    label,
                    err,
                )
        except Exception as err:  # noqa: BLE001 — transient error, retry later
            _LOGGER.debug(
                "Optional subtype 0x%02X %s query failed: %s", subtype, label, err
            )
        else:
            if isinstance(body, (bytes, bytearray)) and len(body) >= min_len:
                probe.mark_supported()
                raw = bytes(body)
                if spec.sanitize is not None:
                    # Before storage: the reply can hold the unit serial.
                    raw = spec.sanitize(raw)
                self.last_frames[subtype] = raw
                raw_frames[subtype] = raw
                return raw
            reply_len = len(body) if isinstance(body, (bytes, bytearray)) else 0
            if probe.supported is None:
                # Before any valid reply, an invalid frame disables the probe
                # for the session, as an ApiError does (AGENTS.md §4). Without
                # this, a unit that always answers short would stay undecided
                # and hide its push energy counters all session (#314).
                probe.mark_unsupported(f"short/invalid reply ({reply_len} bytes)")
                _LOGGER.info(
                    "Optional subtype 0x%02X %s returned an invalid reply (%d bytes); "
                    "disabling 0x%02X polling for this session",
                    subtype,
                    label,
                    reply_len,
                    subtype,
                )
            else:
                _LOGGER.debug(
                    "Optional subtype 0x%02X %s returned short/invalid reply (%d bytes)",
                    subtype,
                    label,
                    reply_len,
                )
        if probe.supported is True and subtype in self.last_frames:
            cached = self.last_frames[subtype]
            raw_frames[subtype] = cached
            return cached
        return None
