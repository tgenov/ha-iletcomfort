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

import dataclasses
from collections.abc import Mapping
from typing import Any

from ..api import ITSSensors, ITSStatus

# The ATW 0x04 merge and guard live in the dialect (#348); re-exported here.
from .atw import (
    AtwFeatureStatus,
)
from .atw import (
    guard_retained_energy_counters as guard_retained_energy_counters,
)
from .atw import (
    merge_atw_energy_notify as merge_atw_energy_notify,
)
from .base import HeatPumpState, ProtocolAdapter
from .kjrh120l import Kjrh120lStatus
from .probes import OverlayContext

# Baseline diagnostics keys preserved in order so existing diagnostics dumps
# keep their historical flat ``kjrh120l_*`` / ``atw_*`` / ``c3_basic`` /
# ``kjrh120l2`` schema (#236). New dialects append their own keys automatically
# via ``DialectStatus.flatten_for_diagnostics()`` without touching this list.
_BASELINE_DIALECT_KEYS: tuple[str, ...] = (
    *(f"kjrh120l_{f.name}" for f in dataclasses.fields(Kjrh120lStatus)),
    *(f"atw_{f.name}" for f in dataclasses.fields(AtwFeatureStatus)),
    "c3_basic",
    "kjrh120l2",
)


def flatten_status(status: ITSStatus) -> dict[str, Any]:
    """Return ``asdict(status)`` with ``dialect_status`` projected for diagnostics (#236).

    Each dialect's :class:`DialectStatus` controls its own diagnostic key
    layout via ``flatten_for_diagnostics()`` (e.g. flat ``kjrh120l_*`` /
    ``atw_*`` keys plus nested ``c3_basic`` or ``kjrh120l2``).
    """
    flat: dict[str, Any] = {}
    for f in dataclasses.fields(status):
        if f.name == "dialect_status":
            for key in _BASELINE_DIALECT_KEYS:
                flat[key] = None
            if status.dialect_status is not None:
                flat.update(status.dialect_status.flatten_for_diagnostics())
            continue
        flat[f.name] = getattr(status, f.name)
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
