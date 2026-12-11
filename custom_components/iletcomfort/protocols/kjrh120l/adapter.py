"""KJRH-120L protocol dialect adapter (sn8 17100003)."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from ...api import ITSSensors, ITSStatus
from ...c3_frame import DEVICE_TYPE_C3
from ...commands import HeatPumpCommand
from ..adapter import BaseProtocolAdapter
from ..base import DialectStateView
from ..probes import OptionalProbe, OverlayContext
from ..profile import ModelProfile
from ..views import ClimateView, EntityCapabilities, EntitySupport, ViewContext
from ..write import WriteContext, WritePlan
from .control import (
    build_kjrh120l_query,
    kjrh120l_climate_view,
    kjrh120l_dhw_range,
    kjrh120l_is_dual,
    kjrh120l_zone1_range,
    kjrh120l_zone1_target_support,
    plan_kjrh120l_write,
)
from .decode import (
    KJRH120L_DHW_TEMP_MAX,
    KJRH120L_DHW_TEMP_MIN,
    KJRH120L_HEADER_MARKER,
    KJRH120L_HMI_PARAMS_MIN_LEN,
    KJRH120L_HMI_PARAMS_SUBTYPE,
    KJRH120L_RUN_MODE_AUTO,
    KJRH120L_RUN_MODE_COOL,
    KJRH120L_RUN_MODE_HEAT,
    KJRH120L_SILENT_MIN_LEN,
    KJRH120L_SILENT_SUBTYPE,
    KJRH120L_UNIT_PARAMS_MASK_START,
    KJRH120L_UNIT_PARAMS_MIN_LEN,
    KJRH120L_UNIT_PARAMS_SUBTYPE,
    Kjrh120lStatus,
    apply_kjrh120l_hmi_params,
    apply_kjrh120l_silent,
    apply_kjrh120l_unit_params,
    decode_kjrh120l_status,
    kjrh120l_has_zone1,
    kjrh120l_silent_block,
    kjrh120l_status,
    mask_kjrh120l_unit_params_serial,
    validate_kjrh120l_hmi_params,
    validate_kjrh120l_unit_params,
)

# The KJRH-120L 0x02 sensors frame is mostly zero and no field in it has ever
# matched the official app (#131/#136/#142/#119), so nothing from it is
# published; one capture carried bytes that decoded as refrigerant 100 °C /
# plate HX 8 °C. decode_sensors is therefore an allowlist: it keeps only the
# raw body (for diagnostics) and fields validated from another frame. Today
# that is t4, taken from status body[57]; nothing from 0x02 is published.

_KJRH120L_SILENT_PROBE = OptionalProbe(
    subtype=KJRH120L_SILENT_SUBTYPE,
    label="KJRH-120L silent",
    min_len=KJRH120L_SILENT_MIN_LEN,
    command=build_kjrh120l_query(KJRH120L_SILENT_SUBTYPE),
    validate=kjrh120l_silent_block,
    query_label="KJRH-120L silent (0x05)",
    capability="kjrh120l_silent",
    diagnostics_key="0x05_kjrh120l_silent",
)
_KJRH120L_UNIT_PARAMS_PROBE = OptionalProbe(
    subtype=KJRH120L_UNIT_PARAMS_SUBTYPE,
    label="KJRH-120L unit parameters",
    min_len=KJRH120L_UNIT_PARAMS_MIN_LEN,
    command=build_kjrh120l_query(KJRH120L_UNIT_PARAMS_SUBTYPE),
    sanitize=mask_kjrh120l_unit_params_serial,
    validate=validate_kjrh120l_unit_params,
    query_label="KJRH-120L unit_params (0x10)",
    capability="kjrh120l_unit_params",
    diagnostics_key="0x10_kjrh120l_unit_params",
)
_KJRH120L_HMI_PARAMS_PROBE = OptionalProbe(
    subtype=KJRH120L_HMI_PARAMS_SUBTYPE,
    label="KJRH-120L HMI parameters",
    min_len=KJRH120L_HMI_PARAMS_MIN_LEN,
    requires=KJRH120L_UNIT_PARAMS_SUBTYPE,
    command=build_kjrh120l_query(KJRH120L_HMI_PARAMS_SUBTYPE),
    validate=validate_kjrh120l_hmi_params,
    query_label="KJRH-120L hmi_params (0x0A)",
    capability="kjrh120l_hmi_params",
    diagnostics_key="0x0a_kjrh120l_hmi_params",
)
KJRH120L_PROBE_CATALOGUE: tuple[OptionalProbe, ...] = (
    _KJRH120L_SILENT_PROBE,
    _KJRH120L_UNIT_PARAMS_PROBE,
    _KJRH120L_HMI_PARAMS_PROBE,
)


class Kjrh120lAdapter(BaseProtocolAdapter):
    """Dialect adapter for KJRH-120L controllers (pure-DHW and dual Zone-1 + DHW)."""

    profile = ModelProfile.KJRH120L
    probe_catalogue: tuple[OptionalProbe, ...] = KJRH120L_PROBE_CATALOGUE
    dhw_default_target_range: tuple[float, float] | None = (
        float(KJRH120L_DHW_TEMP_MIN),
        float(KJRH120L_DHW_TEMP_MAX),
    )
    latches_zone1_capability = True
    # Silent is status body[21] only; the legacy ITS ctrl_flag is not decoded
    # for this controller, so a body without body[21] reads unknown.
    legacy_silent_flag = False
    baseline_diagnostic_keys: tuple[str, ...] = tuple(
        f"kjrh120l_{f.name}" for f in dataclasses.fields(Kjrh120lStatus)
    )
    baseline_diagnostic_order: int = 10

    def build_query(self, subtype: int) -> str:
        return build_kjrh120l_query(subtype)

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        return decode_kjrh120l_status(status.raw_body)

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        # Allowlist: start from "nothing reported" and keep only the raw
        # body plus status-frame temperatures (T4 outdoor + T5 DHW tank).
        return ITSSensors(
            raw_body=sensors.raw_body,
            t4_temp=kjrh120l_status(status).outdoor_temp,
            th_temp=status.box_bottom_temp,
        )

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        # Ask for optional subtypes only on a dual Zone-1 unit (latched or
        # seen in this frame), so pure-DHW units never send extra queries.
        # Each probe disables itself for the session on rejection or an
        # unexpected header.
        if not kjrh120l_is_dual(status, zone1_latched):
            return ()
        probes: list[OptionalProbe] = []
        if kjrh120l_status(status).silent is not None:
            probes.append(_KJRH120L_SILENT_PROBE)
        probes.append(_KJRH120L_UNIT_PARAMS_PROBE)
        probes.append(_KJRH120L_HMI_PARAMS_PROBE)
        return tuple(probes)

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
        status = apply_kjrh120l_silent(
            status,
            raw_frames.get(KJRH120L_SILENT_SUBTYPE),
            retained=retained_subtypes,
        )
        is_live = not retained_subtypes or (
            context is not None and context.regular_polling
        )
        status, sensors = apply_kjrh120l_unit_params(
            status,
            sensors,
            raw_frames.get(KJRH120L_UNIT_PARAMS_SUBTYPE),
            retained=not is_live,
        )
        status = apply_kjrh120l_hmi_params(
            status,
            raw_frames.get(KJRH120L_HMI_PARAMS_SUBTYPE),
            live=is_live,
        )
        return status, sensors

    def observed_zone1(self, status: ITSStatus) -> bool:
        # body[8:10] follow the Zone 1 / Zone 2 power state (00 00 while
        # Zone 1 is off), so the coordinator latches one positive frame.
        return kjrh120l_has_zone1(status.raw_body)

    def describe_variant(self, status: ITSStatus | None) -> str:
        body = bytes(status.raw_body) if status is not None and status.raw_body else b""
        if not body:
            return "kjrh120l_unclassified"
        return "kjrh120l_dual" if kjrh120l_has_zone1(body) else "kjrh120l_pure_dhw"

    def climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        if sensors is None:
            return None
        # Prefer leaving-water outlet temperature (matching ATW 0x10 and
        # KJRH-120L2), falling back to water inlet when outlet is absent.
        if sensors.twout_temp is not None:
            return sensors.twout_temp
        return sensors.twin_temp

    def has_extended_telemetry(self, raw_frames: Mapping[int, bytes]) -> bool:
        return KJRH120L_UNIT_PARAMS_SUBTYPE in raw_frames

    def redact_frame(self, frame: bytes) -> bytes:
        if len(frame) < 12 or frame[0] != 0xAA or frame[2] != DEVICE_TYPE_C3:
            return frame
        body = frame[10:-1]
        if (
            body[:2] == bytes([KJRH120L_UNIT_PARAMS_SUBTYPE, KJRH120L_HEADER_MARKER])
            and len(body) > KJRH120L_UNIT_PARAMS_MASK_START
        ):
            return frame[:10] + mask_kjrh120l_unit_params_serial(body) + frame[-1:]
        return frame

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return kjrh120l_climate_view(status, ctx)

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        dhw_setpoint = kjrh120l_status(status).dhw_setpoint
        if dhw_setpoint is not None:
            return dhw_setpoint
        # When Zone 1 is off (body[8:10] == 00 00), decode_kjrh120l_status
        # leaves body[15] (the DHW setpoint) in t5s_def so pure-DHW units
        # keep their existing single-setpoint behavior.
        return status.t5s_def

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        kjrh = kjrh120l_status(status)
        if kjrh.run_mode == KJRH120L_RUN_MODE_HEAT:
            zone1_run_mode: str | None = "heat"
        elif kjrh.run_mode == KJRH120L_RUN_MODE_COOL:
            zone1_run_mode = "cool"
        elif kjrh.run_mode == KJRH120L_RUN_MODE_AUTO:
            zone1_run_mode = "auto"
        else:
            zone1_run_mode = None
        dhw_limits = kjrh120l_dhw_range(status)
        dhw_target_range = (
            (float(dhw_limits[0]), float(dhw_limits[1]))
            if dhw_limits is not None
            else None
        )
        if sensors is None or sensors.ctrl_flag != 1:
            silent_level = 0
        else:
            silent_level = 2 if sensors.mute_level == 1 else 1
        return DialectStateView(
            climate_current_temperature=self.climate_current_temperature(sensors),
            outdoor_temp=kjrh.outdoor_temp,
            silent_level=silent_level,
            silent_enabled=kjrh.silent,
            super_silent_selected=kjrh.super_silent,
            zone1_power=kjrh.zone1_power,
            zone1_run_mode=zone1_run_mode,
            zone1_target_temp=kjrh.zone1_setpoint,
            zone1_target_range=kjrh120l_zone1_range(status),
            zone1_curve_enabled=kjrh.zone1_curve,
            dhw_power=kjrh.dhw_power,
            fast_dhw_enabled=kjrh.fast_dhw,
            tbh_enabled=kjrh.tbh,
            dhw_target_temp=self.dhw_target_temp(status),
            dhw_target_range=dhw_target_range,
        )

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        # No Boost write has been captured for this controller, and the legacy
        # three-level Silent Mode select does not match its Silent block, so
        # neither is exposed (#192; both writes refuse since #229). Silent is
        # the Silent Mode switch and Silent Level select of the Zone 1 group
        # (#69).
        latched = ctx.kjrh120l_zone1_latched
        return EntityCapabilities(
            kjrh120l_zone1=EntitySupport(
                exists=latched, possible=True, available=latched, writable=True
            ),
            kjrh120l_zone1_target=kjrh120l_zone1_target_support(status, latched),
            dhw_default_target_range=self.dhw_default_target_range,
        )

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_kjrh120l_write(command, ctx)
