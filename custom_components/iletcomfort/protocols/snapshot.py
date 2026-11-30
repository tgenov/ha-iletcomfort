"""Single pure snapshot builder for poll, MQTT status push and MQTT energy push (#225).

The coordinator assembles a ``HeatPumpState`` from three entry points: the
cloud poll, an MQTT 0x01 status push and an MQTT 0x04 energy push. Each must
apply the *same* profile decode and the *same* optional ATW subtype overlays,
otherwise a push silently drops values only the poll derived (#225: a 0x01
push wiped 0x10/0x0A/0x05/0x07 overlays in phone-app coexistence mode).

``build_snapshot`` is that one assembly step. It is framework-independent and
does no I/O: probing (the dialect's ``optional_probes``, run by the
coordinator) only records successful replies in ``raw_frames``.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
from typing import Any

from ..api import ITSSensors, ITSStatus
from .atw import (
    ATW_ENERGY_NOTIFY_MIN_LEN,
    ATW_ENERGY_NOTIFY_SUBTYPE,
    AtwFeatureStatus,
    _atw_unit_s8,
    valid_energy_counter,
)
from .base import HeatPumpState, ProtocolAdapter
from .kjrh120l import Kjrh120lStatus
from .probes import OverlayContext

_ENERGY_COUNTER_SLICES = (slice(2, 6), slice(6, 10))
_ENERGY_OUTDOOR_INDEX = 10

# ITSStatus per-dialect sub-structs flattened to ``<member>_<field>`` keys.
_FLATTENED_STATUS_MEMBERS: dict[str, type[Any]] = {
    "kjrh120l": Kjrh120lStatus,
    "atw": AtwFeatureStatus,
}


def flatten_status(status: ITSStatus) -> dict[str, Any]:
    """Return ``asdict(status)`` with the per-dialect sub-structs flattened (#236).

    ``status.kjrh120l`` / ``status.atw`` become the flat ``kjrh120l_*`` /
    ``atw_*`` keys at the sub-struct's position (``None`` values when the
    sub-struct is absent), keeping the key layout diagnostics has always had.
    ``c3_basic`` stays a nested dict.
    """
    flat: dict[str, Any] = {}
    for key, value in dataclasses.asdict(status).items():
        member = _FLATTENED_STATUS_MEMBERS.get(key)
        if member is None:
            flat[key] = value
            continue
        for sub_field in dataclasses.fields(member):
            flat[f"{key}_{sub_field.name}"] = (
                value[sub_field.name] if value is not None else None
            )
    return flat


def build_snapshot(
    adapter: ProtocolAdapter,
    status: ITSStatus,
    sensors: ITSSensors | None,
    raw_frames: Mapping[int, bytes],
    *,
    retained_subtypes: bool = False,
    energy_notify: bytes | None = None,
    context: OverlayContext | None = None,
) -> HeatPumpState:
    """Apply the profile sensors decode and every retained subtype overlay.

    ``status`` is the profile-decoded subtype-0x01 status (``query_status``
    output, ``adapter.decode_status`` of a pushed frame, or the previous
    snapshot's status). ``sensors`` is the subtype-0x02 base (a fresh query
    result or the previous snapshot's sensors). ``raw_frames`` holds the
    optional subtype replies to overlay. The sensors decode and every overlay
    only *set* fields, so building on a previous snapshot is idempotent.

    The selected dialect applies its overlays (``adapter.apply_overlays``;
    a no-op for dialects without optional subtypes). ATW overlay order:

    1. 0x10 unit parameters (compressor, pressures, energy, live sensors);
    2. 0x0A HMI parameters (compressor run hours);
    3. 0x05 silent and 0x07 ECO, only when the status matches the C3 basic
       layout;
    4. 0x04 MQTT energy notify last, so the newest energy counters win.
       ``energy_notify`` (the coordinator's sentinel-filtered 0x04 state)
       is applied in place of the literal ``raw_frames[0x04]`` when given.

    ``retained_subtypes=True`` (MQTT pushes) means the optional subtype
    frames were *not* re-queried alongside ``status``; they date from the
    last poll. Then only values a push cannot contradict are re-applied:

    - 0x10 cumulative counters (``total_kwh``, ``total_thermal_kwh``) only.
      Instantaneous status values (compressor, pressures, EXV) stay as the
      0x01 decode leaves them instead of freezing at the poll's reading, and
      0x10 sensor values are not re-applied (the retained sensors carry them).
    - 0x0A run hours and 0x07 ECO (no push frame carries ECO; #139).
    - 0x05 reconciled against the current 0x01 Silent bit
      (``atw._reconcile_retained_silent``).

    ``context`` (HA-primary mode, #314; None in phone app mode) carries the
    session facts the dialect needs: regular polling, the latched energy
    counter source, and the frames a poll reused without asking again. See
    ``probes.OverlayContext`` and ``atw.apply_atw_overlays``.

    Whether an optional subtype is *queried* (e.g. 0x0A only after 0x10
    succeeded) is decided by the dialect's ``optional_probes`` and run by the
    coordinator's probing; a frame present in ``raw_frames`` is a reply that
    probing accepted.
    """
    if sensors is not None:
        sensors = adapter.decode_sensors(sensors, status)

    status, sensors = adapter.apply_overlays(
        status,
        sensors,
        raw_frames,
        retained_subtypes=retained_subtypes,
        energy_notify=energy_notify,
        context=context,
    )

    return HeatPumpState(
        profile=adapter.profile,
        variant=adapter.describe_variant(status),
        status=status,
        sensors=sensors,
        raw_frames=dict(raw_frames),
    )


def merge_atw_energy_notify(previous: bytes | None, new: bytes) -> bytes:
    """Return ``new`` with invalid fields carried over from ``previous`` (#129, #225).

    A 0x04 push can carry sentinels (0xFFFFFFFF / 0 counters, 0x7F outdoor)
    for individual fields. ``apply_atw_energy_notify`` skips those, so keeping
    only the latest literal frame would lose the last valid value once the
    snapshot is re-derived. The coordinator keeps this merged frame (the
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
    return bytes(merged)


# The ATW 0x04 counters, by ITSStatus field (#334).
_ENERGY_COUNTERS = (("total_kwh", slice(2, 6)), ("total_thermal_kwh", slice(6, 10)))
_INVALID_COUNTER = b"\xff\xff\xff\xff"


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
