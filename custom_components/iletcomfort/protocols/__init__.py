"""Protocol dialect adapter registry for iLetComfort heat-pump families (#110, #172, #192).

Model selection happens here, once: ``get_adapter(sn8)`` resolves the sn8 model
code (``profile.resolve_profile``; unknown/missing → STANDARD) to one
``ProtocolAdapter``. Callers use that adapter's methods and capability flags
and never compare ``ModelProfile`` values themselves.

Adding a dialect: create ``protocols/<dialect>.py`` with an adapter class that
implements every ``ProtocolAdapter`` member (``base.py``), add a
``ModelProfile`` member and its sn8 code to ``profile.py``, and register the
adapter in ``_ADAPTERS`` below.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from .aquapura import AquapuraAdapter
from .atw import (
    AtwAdapter,
)
from .atw import (
    guard_retained_energy_counters as guard_retained_energy_counters,
)
from .atw import (
    merge_atw_energy_notify as merge_atw_energy_notify,
)
from .base import (
    BaseProtocolAdapter,
    DialectStateView,
    HeatPumpState,
    ProtocolAdapter,
)
from .codecs import build_page_query, page_reply_matches
from .its import ITSSensors, ITSStatus
from .kjr86t3 import Kjr86t3Adapter
from .kjrh120l import Kjrh120lAdapter
from .kjrh120l2 import Kjrh120l2Adapter
from .probes import (
    CounterSource,
    CounterSourceDecision,
    OptionalProbe,
    OverlayContext,
    ProbeOutcome,
)
from .profile import ModelProfile, appliance_sn8, resolve_profile, sn8_from_serial
from .read import ReadPlan
from .redact import register_frame_redactors
from .standard import StandardAdapter
from .views import (
    REMOVABLE_CAPABILITIES,
    UNSUPPORTED,
    ClimateView,
    EntityCapabilities,
    EntitySupport,
    ViewContext,
    dialect_context,
    read_only_capabilities,
    read_only_climate_view,
)
from .write import (
    FreshRead,
    WriteContext,
    WritePlan,
    WriteRefused,
    async_run_write_plan,
)

_ADAPTERS: dict[ModelProfile, ProtocolAdapter] = {
    ModelProfile.STANDARD: StandardAdapter(),
    ModelProfile.AQUAPURA: AquapuraAdapter(),
    ModelProfile.ATW: AtwAdapter(),
    ModelProfile.KJRH120L: Kjrh120lAdapter(),
    ModelProfile.KJR86T3: Kjr86t3Adapter(),
    ModelProfile.KJRH120L2: Kjrh120l2Adapter(),
}

register_frame_redactors(adapter.redact_frame for adapter in _ADAPTERS.values())

# Baseline diagnostics keys derived from registered adapters in stable order
# so existing diagnostics dumps keep their historical schema (#236).
_BASELINE_DIALECT_KEYS: tuple[str, ...] = tuple(
    key
    for adapter in sorted(
        _ADAPTERS.values(), key=lambda a: a.baseline_diagnostic_order
    )
    for key in adapter.baseline_diagnostic_keys
)


def get_adapter(sn8_or_profile: str | ModelProfile | None) -> ProtocolAdapter:
    """Return the ProtocolAdapter for a given ``sn8`` model code or ``ModelProfile``."""
    profile = (
        sn8_or_profile
        if isinstance(sn8_or_profile, ModelProfile)
        else resolve_profile(sn8_or_profile)
    )
    return _ADAPTERS[profile]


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
    """Apply the profile sensors decode, subtype overlays, and pre-project state (#225).

    The coordinator assembles a ``HeatPumpState`` from three entry points: the
    cloud poll, an MQTT 0x01 status push, and an MQTT 0x04 energy push. Each
    uses this single pure assembly step so overlays and pre-projected dialect
    views stay identical across poll and push paths.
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

    frames = dict(raw_frames)
    return HeatPumpState(
        profile=adapter.profile,
        variant=adapter.describe_variant(status),
        status=status,
        sensors=sensors,
        raw_frames=frames,
        dialect_view=adapter.project_state(status, sensors),
        has_extended_telemetry=adapter.has_extended_telemetry(frames),
        has_energy_frame=adapter.has_energy_frame(frames),
    )


def all_probe_specs() -> tuple[OptionalProbe, ...]:
    """Return the optional probes of every registered dialect (#360).

    In registry order, each ``capability`` once. ``OptionalProbeRunner``
    keeps one session ``ProbeState`` for each, so the diagnostics ``probes``
    block shows the same keys for every dialect. Two dialects that name the
    same ``capability`` share its state and must give the same
    ``diagnostics_key``.
    """
    specs: dict[str, OptionalProbe] = {}
    for adapter in _ADAPTERS.values():
        for spec in adapter.probe_catalogue:
            known = specs.get(spec.capability)
            if known is None:
                specs[spec.capability] = spec
            elif known.diagnostics_key != spec.diagnostics_key:
                raise ValueError(
                    f"probe capability {spec.capability!r} has two diagnostics keys"
                )
    return tuple(specs.values())


def is_push_energy_frame(subtype: int, body: bytes | bytearray) -> bool:
    """Return True when a push frame is an energy frame of any dialect (#358).

    The MQTT push client routes a frame to its energy callback with this, so
    it never names a dialect subtype. It checks every registered dialect's
    ``push_energy`` rules, not only the selected dialect's: the client runs
    before ``sn8`` is known and is not restarted on a dialect change, and the
    health machine applies the frame for the dialect of each event (a frame
    on a dialect without rules only refreshes the push freshness).
    """
    return any(
        rules.subtype == subtype and len(body) >= rules.min_len
        for rules in (adapter.push_energy for adapter in _ADAPTERS.values())
        if rules is not None
    )


def dialect_label(sn8: str | None) -> str:
    """Return the selected dialect's name for log output (not for branching)."""
    return get_adapter(sn8).profile.value


def project_entity_capabilities(
    sn8: str | None, state: HeatPumpState | None, ctx: ViewContext
) -> EntityCapabilities:
    """Project the optional entities for a device (pure, #192).

    The dialect that decoded ``state`` (else the one ``sn8`` selects) decides
    what exists now. While ``sn8`` is unknown the profile is not settled:
    whatever any dialect could expose stays ``possible``, so entities that can
    only appear once ``sn8`` resolves are still added later.
    """
    adapter = get_adapter(state.profile if state is not None else sn8)
    status = state.status if state is not None else None
    dialect_ctx = dialect_context(ctx)
    caps = adapter.entity_capabilities(status, dialect_ctx)
    if sn8 is None:
        for other in _ADAPTERS.values():
            caps = caps.widen_possible(other.entity_capabilities(None, dialect_ctx))
        caps = dataclasses.replace(caps, profile_settled=False)
    return read_only_capabilities(caps, ctx)


def project_climate_view(
    sn8: str | None, state: HeatPumpState | None, ctx: ViewContext
) -> ClimateView:
    """Project the main climate entity for a device (pure, #192)."""
    adapter = get_adapter(state.profile if state is not None else sn8)
    view = adapter.climate_view(
        state.status if state is not None else None, dialect_context(ctx)
    )
    return read_only_climate_view(view, ctx)


def project_zone2_climate_view(
    sn8: str | None, state: HeatPumpState | None, ctx: ViewContext
) -> ClimateView:
    """Project the Zone-2 climate entity for a device (pure, #192)."""
    adapter = get_adapter(state.profile if state is not None else sn8)
    view = adapter.zone2_climate_view(
        state.status if state is not None else None, dialect_context(ctx)
    )
    return read_only_climate_view(view, ctx)


__all__ = [
    "AquapuraAdapter",
    "ClimateView",
    "DialectStateView",
    "EntityCapabilities",
    "EntitySupport",
    "REMOVABLE_CAPABILITIES",
    "UNSUPPORTED",
    "ViewContext",
    "FreshRead",
    "AtwAdapter",
    "BaseProtocolAdapter",
    "HeatPumpState",
    "Kjr86t3Adapter",
    "Kjrh120lAdapter",
    "Kjrh120l2Adapter",
    "OptionalProbe",
    "ProbeOutcome",
    "OverlayContext",
    "CounterSource",
    "CounterSourceDecision",
    "ProtocolAdapter",
    "ReadPlan",
    "async_run_write_plan",
    "StandardAdapter",
    "appliance_sn8",
    "build_page_query",
    "build_snapshot",
    "dialect_label",
    "page_reply_matches",
    "sn8_from_serial",
    "flatten_status",
    "WriteContext",
    "WritePlan",
    "WriteRefused",
    "get_adapter",
    "all_probe_specs",
    "is_push_energy_frame",
    "merge_atw_energy_notify",
    "guard_retained_energy_counters",
    "project_climate_view",
    "project_entity_capabilities",
    "project_zone2_climate_view",
]
