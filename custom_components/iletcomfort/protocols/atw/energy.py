"""ATW (171H120F) MQTT 0x04 push-energy ledger rules & counter-source policy (#129, #314)."""

from __future__ import annotations

from collections.abc import Mapping

from ..its import ITSStatus
from ..probes import CounterSource, CounterSourceDecision, ProbeOutcome
from .c3_basic import C3BasicStatus
from .decode import (
    _ENERGY_VOLTAGE_INDEX,
    ATW_ENERGY_FLAG_HEATING,
    ATW_ENERGY_NOTIFY_FLAGS_INDEX,
    ATW_ENERGY_NOTIFY_MIN_LEN,
    ATW_ENERGY_NOTIFY_SUBTYPE,
    ATW_UNIT_PARAMS_SUBTYPE,
    _atw_unit_s8,
    atw_c3_basic,
    valid_energy_counter,
)

_ENERGY_COUNTER_SLICES = (slice(2, 6), slice(6, 10))
_ENERGY_OUTDOOR_INDEX = 10

# The ATW 0x04 counters, by ITSStatus field (#334).
_ENERGY_COUNTERS = (("total_kwh", slice(2, 6)), ("total_thermal_kwh", slice(6, 10)))
_INVALID_COUNTER = b"\xff\xff\xff\xff"


def merge_atw_energy_notify(previous: bytes | None, new: bytes) -> bytes:
    """Return ``new`` with invalid fields carried over from ``previous`` (#129, #225).

    A 0x04 push can carry sentinels (0xFFFFFFFF / 0 counters, 0x7F outdoor)
    for individual fields. ``apply_atw_energy_notify`` skips those, so keeping
    only the latest literal frame would lose the last valid value once the
    snapshot is re-derived. The energy ledger (``push_energy.EnergyLedger``,
    through ``AtwPushEnergy``) keeps this merged frame (the
    latest valid value of each field; a counter that
    ``guard_retained_energy_counters`` blocked keeps the earlier value, or
    stays the invalid sentinel when there was none) separately and passes it to
    ``build_snapshot(energy_notify=...)``; ``raw_frames[0x04]`` stays the
    literal last frame for diagnostics.
    """
    if (
        previous is None
        or len(previous) < ATW_ENERGY_NOTIFY_MIN_LEN
        or previous[0] != ATW_ENERGY_NOTIFY_SUBTYPE
        or len(new) < ATW_ENERGY_NOTIFY_MIN_LEN
        or new[0] != ATW_ENERGY_NOTIFY_SUBTYPE
    ):
        return bytes(new)
    merged = bytearray(new)
    for counter in _ENERGY_COUNTER_SLICES:
        if not valid_energy_counter(int.from_bytes(new[counter], "big")):
            merged[counter] = previous[counter]
    if _atw_unit_s8(new[_ENERGY_OUTDOOR_INDEX]) is None:
        merged[_ENERGY_OUTDOOR_INDEX] = previous[_ENERGY_OUTDOOR_INDEX]
    if (
        len(new) > _ENERGY_VOLTAGE_INDEX
        and len(previous) > _ENERGY_VOLTAGE_INDEX
        and new[_ENERGY_VOLTAGE_INDEX] in (0, 0xFF)
    ):
        merged[_ENERGY_VOLTAGE_INDEX] = previous[_ENERGY_VOLTAGE_INDEX]
    return bytes(merged)


def guard_retained_energy_counters(
    frame: bytes,
    *,
    total_kwh: float | None,
    total_thermal_kwh: float | None,
    merged: bytes | None = None,
) -> tuple[bytes, tuple[tuple[str, int, float], ...]]:
    """Keep the counters in use when a retained 0x04 frame is lower (#334).

    Call this only for a *retained* frame (an MQTT broker replay). Each
    counter that is valid but lower than the counter in use is replaced by
    the invalid sentinel ``0xFFFFFFFF``. ``merge_atw_energy_notify`` then
    keeps the previous valid value, and ``apply_atw_energy_notify`` skips it,
    so the counter in use stays through every later snapshot rebuild. The
    status flags and t4 are not changed.

    A live frame is never guarded, so a real meter reset (a replaced or reset
    controller) shows on its first live frame. If a reconnect replays the
    retained post-reset frame first, the old higher value stays until that
    next live frame.

    ``merged`` is the merged 0x04 state (``merge_atw_energy_notify``). The
    counter in use is the higher of the published counter and its valid
    merged value (#344): while the counter source is not latched, the 0x04
    counters are not published, but a replay must still not lower the
    latest live value that a later "push" latch publishes.

    Returns the guarded frame and ``(field, ignored value, value in use)``
    for each ignored counter.
    """
    if len(frame) < ATW_ENERGY_NOTIFY_MIN_LEN or frame[0] != ATW_ENERGY_NOTIFY_SUBTYPE:
        return bytes(frame), ()
    in_use: dict[str, float | None] = {
        "total_kwh": total_kwh,
        "total_thermal_kwh": total_thermal_kwh,
    }
    if (
        merged is not None
        and len(merged) >= ATW_ENERGY_NOTIFY_MIN_LEN
        and merged[0] == ATW_ENERGY_NOTIFY_SUBTYPE
    ):
        for name, part in _ENERGY_COUNTERS:
            kept = int.from_bytes(merged[part], "big")
            current = in_use[name]
            if valid_energy_counter(kept) and (current is None or kept > current):
                in_use[name] = kept
    guarded = bytearray(frame)
    ignored: list[tuple[str, int, float]] = []
    for name, part in _ENERGY_COUNTERS:
        value = int.from_bytes(frame[part], "big")
        current = in_use[name]
        if current is not None and valid_energy_counter(value) and value < current:
            guarded[part] = _INVALID_COUNTER
            ignored.append((name, value, current))
    return bytes(guarded), tuple(ignored)


class AtwPushEnergy:
    """ATW semantics of the MQTT 0x04 energy frame (``PushEnergyRules``, #348)."""

    subtype = ATW_ENERGY_NOTIFY_SUBTYPE
    min_len = ATW_ENERGY_NOTIFY_MIN_LEN

    def merge(self, previous: bytes | None, frame: bytes) -> bytes:
        return merge_atw_energy_notify(previous, frame)

    def guard_retained(
        self, frame: bytes, status: ITSStatus, merged: bytes | None
    ) -> tuple[bytes, tuple[tuple[str, int, float], ...]]:
        return guard_retained_energy_counters(
            frame,
            total_kwh=status.total_kwh,
            total_thermal_kwh=status.total_thermal_kwh,
            merged=merged,
        )

    def flags_contradict_status(self, merged: bytes, status: ITSStatus) -> bool:
        """Return True when 0x04 reports Heating Active while all heating zones are OFF (#385).

        Evidence (#129, Hyundai HPSI All-in-One 171H120F):
        - Physical controller observation (2026-12-03): Heating Active (0x04
          body[1] & 0x01) switches OFF with the compressor, before the
          circulation pump overrun ends.
        - 9 of 9 normal shutdowns (2026-12-03..05): 0x04 flags=0x00 arrived
          before the polled 0x01 reported zone1_power=False.
        - Dropped shutdown notifications (2026-12-02 and 2026-12-05): fresh
          0x01 polls showed zone1_power=False for 15m 22s and 19m 49s while
          0x04 stayed 0x01, until the next periodic top-of-hour 0x04 resynced.

        Does NOT cross-check:
        - heating zones ON + heating_active OFF: normal during startup (~3-4 min)
          and internal compressor pauses (12-16 min observed on 2026-12-05).
        - dhw_power OFF + dhw_active / ibh_running ON: scheduled DHW disinfection
          runs with normal dhw_power OFF (#129).
        """
        if len(merged) < self.min_len or merged[0] != self.subtype:
            return False
        if not (merged[ATW_ENERGY_NOTIFY_FLAGS_INDEX] & ATW_ENERGY_FLAG_HEATING):
            return False
        basic = atw_c3_basic(status)
        if not isinstance(basic, C3BasicStatus):
            return False
        return not basic.zone1_power and not basic.zone2_power


ATW_PUSH_ENERGY = AtwPushEnergy()


def atw_counter_source_candidate(
    probe_outcomes: Mapping[int, ProbeOutcome],
) -> CounterSource:
    """Propose the ATW energy counter source after a poll (#314). Pure.

    From the 0x10 probe outcome of this poll:

    - confirmed (``supported`` True): "poll" (the 0x10 counters);
    - rejected (``supported`` False): "push" (the 0x04 counters);
    - asked in this poll but still undecided (``supported`` None, e.g. the
      first probe failed without an ApiError): "undecided";
    - not asked in this poll while undecided (the 0x02 frame is not a
      schedule template): "push".

    The health machine latches the result for the session, so it never
    switches. In combined mode the coordinator keeps the latched source in
    entry.data, so a restart does not decide again (#347).
    """
    unit = probe_outcomes.get(ATW_UNIT_PARAMS_SUBTYPE)
    if unit is None or unit.supported is False:
        return "push"
    if unit.supported is True:
        return "poll"
    return "undecided" if unit.requested else "push"


def atw_counter_source_final(probe_outcomes: Mapping[int, ProbeOutcome]) -> bool:
    """Return True when the ATW counter source candidate is final (#344). Pure.

    The 0x10 probe outcome is session-sticky once decided: a confirmed probe
    gives "poll", and a rejected one (``supported`` False: an ApiError or an
    invalid first reply disables the probe for the session) gives "push",
    because 0x10 can never be confirmed later. A not-asked or undecided probe
    could still be asked and confirmed, so that candidate is not final.
    """
    unit = probe_outcomes.get(ATW_UNIT_PARAMS_SUBTYPE)
    return unit is not None and unit.supported is not None


def atw_counter_source_decision(
    probe_outcomes: Mapping[int, ProbeOutcome],
) -> CounterSourceDecision:
    """Return the atomic ATW counter-source decision for one poll (#314, #512)."""
    return CounterSourceDecision(
        source=atw_counter_source_candidate(probe_outcomes),
        final=atw_counter_source_final(probe_outcomes),
    )
