"""Base adapter with default ProtocolAdapter implementations (#429)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..c3_frame import build_c3_query
from .base import DialectStateView
from .probes import CounterSource, OptionalProbe, OverlayContext, ProbeOutcome
from .push_energy import PushEnergyRules
from .read import ReadPlan, c3_sensors_read_plan, c3_status_read_plan
from .views import NO_ZONE2_VIEW, ClimateView, ViewContext

if TYPE_CHECKING:
    from ..api import ITSSensors, ITSStatus


class BaseProtocolAdapter:
    """Default implementations shared by concrete ``ProtocolAdapter`` dialects (#429).

    Subclasses set ``profile`` and override only the hooks where their dialect
    differs from the standard C3 defaults, keeping ``ProtocolAdapter`` as the
    structural typing contract.
    """

    periodic_status_push: bool = True
    accepts_status_push: bool = True
    push_energy: PushEnergyRules | None = None
    offers_c3_basic_control: bool = False
    supports_primary_push: bool = False
    probe_catalogue: tuple[OptionalProbe, ...] = ()
    dhw_default_target_range: tuple[float, float] | None = None
    latches_zone1_capability: bool = False
    legacy_silent_flag: bool = True
    polls_extended_telemetry: bool = False
    baseline_diagnostic_keys: tuple[str, ...] = ()
    baseline_diagnostic_order: int = 100

    def build_query(self, subtype: int) -> str:
        return build_c3_query(subtype)

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        return c3_status_read_plan(self)  # type: ignore[arg-type]

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        return c3_sensors_read_plan(self)  # type: ignore[arg-type]

    def sensors_placeholder(self, raw_0x02: bytes) -> bool | None:
        return None

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        return ()

    def reusable_subtypes(self, *, regular_polling: bool) -> tuple[int, ...]:
        return ()

    def apply_overlays(
        self,
        status: ITSStatus,
        sensors: ITSSensors | None,
        raw_frames: Mapping[int, bytes],
        *,
        retained_subtypes: bool,
        energy_notify: bytes | None,
        context: OverlayContext | None = None,
    ) -> tuple[ITSStatus, ITSSensors | None]:
        return status, sensors

    def counter_source_candidate(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSource | None:
        return None

    def counter_source_final(self, probe_outcomes: Mapping[int, ProbeOutcome]) -> bool:
        return False

    def observed_zone1(self, status: ITSStatus) -> bool:
        return False

    def has_extended_telemetry(self, raw_frames: Mapping[int, bytes]) -> bool:
        return self.polls_extended_telemetry

    def has_energy_frame(self, raw_frames: Mapping[int, bytes]) -> bool:
        return self.has_extended_telemetry(raw_frames)

    def redact_frame(self, frame: bytes) -> bytes:
        return frame

    def is_scannable_sensors_frame(self, body: bytes) -> bool:
        return bool(body)

    def climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        return sensors.twin_temp if sensors is not None else None

    def restore_set_mode(self, status: ITSStatus) -> int | None:
        if status.mode == 0:
            return None
        from ..api import QUERY_TO_SET_MODE

        return QUERY_TO_SET_MODE.get(status.mode)

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        return None

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        if sensors is None or sensors.ctrl_flag != 1:
            silent_level = 0
        else:
            # mute_level: 0 = Level 1, 1 = Level 2
            silent_level = 2 if sensors.mute_level == 1 else 1
        silent_enabled: bool | None
        if sensors is None or not self.legacy_silent_flag:
            silent_enabled = None
        else:
            silent_enabled = sensors.ctrl_flag == 1
        return DialectStateView(
            climate_current_temperature=self.climate_current_temperature(sensors),
            silent_level=silent_level,
            silent_enabled=silent_enabled,
            dhw_target_temp=self.dhw_target_temp(status),
        )

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return NO_ZONE2_VIEW
