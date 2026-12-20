"""ATW (171H120F) protocol dialect adapter (#110)."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from ...commands import HeatPumpCommand
from ..base import BaseProtocolAdapter, DialectStateView
from ..codecs import DEVICE_TYPE_C3
from ..its import ITSSensors, ITSStatus
from ..probes import (
    CounterSourceDecision,
    OptionalProbe,
    OverlayContext,
    ProbeOutcome,
)
from ..profile import ModelProfile
from ..push_energy import PushEnergyRules
from ..views import (
    UNSUPPORTED,
    ClimateView,
    EntityCapabilities,
    EntitySupport,
    ViewContext,
)
from ..write import WriteContext, WritePlan
from .c3_basic import C3BasicStatus
from .control import (
    ATW_DHW_FALLBACK_RANGE,
    atw_climate_view,
    atw_dhw_target_range,
    atw_zone2_climate_view,
    plan_atw_write,
)
from .decode import (
    ATW_UNIT_PARAMS_MASK_START,
    ATW_UNIT_PARAMS_SUBTYPE,
    AtwFeatureStatus,
    _atw_reports_no_dhw,
    _is_27_byte_atw_status,
    _is_rotenso_atw_status,
    atw_c3_basic,
    atw_features,
    atw_heating_active,
    atw_sensors_are_placeholder,
    decode_atw_status,
    mask_atw_unit_params_serial,
)
from .energy import (
    ATW_PUSH_ENERGY,
    atw_counter_source_decision,
)
from .overlays import (
    ATW_PROBE_CATALOGUE,
    apply_atw_overlays,
    atw_optional_probes,
    atw_reusable_subtypes,
)


class AtwAdapter(BaseProtocolAdapter):
    """Dialect adapter for 171H120F air-to-water heat pumps."""

    profile = ModelProfile.ATW
    # 171H120F sends no periodic 0x01 status, only sporadic 0x04 change
    # notifications (#129), so availability follows the MQTT link alone.
    periodic_status_push = False
    push_energy: PushEnergyRules | None = ATW_PUSH_ENERGY
    # C3 basic writes are opt-in: validated on one 171H120F variant only.
    offers_c3_basic_control = True
    supports_primary_push = True
    baseline_diagnostic_keys: tuple[str, ...] = (
        *(f"atw_{f.name}" for f in dataclasses.fields(AtwFeatureStatus)),
        "c3_basic",
    )
    baseline_diagnostic_order: int = 20
    probe_catalogue: tuple[OptionalProbe, ...] = ATW_PROBE_CATALOGUE

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        return decode_atw_status(status.raw_body)

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        if atw_sensors_are_placeholder(sensors.raw_body):
            # The template has no telemetry: keep only the frame for
            # diagnostics. Before #341 the firmware versions (device
            # sw_version), water flow and DC values came from it.
            sensors = ITSSensors(raw_body=sensors.raw_body)
        if status is not None and status.box_bottom_temp is not None:
            return dataclasses.replace(sensors, th_temp=status.box_bottom_temp)
        if _atw_reports_no_dhw(status):
            # No DHW tank: never surface a 0x02 byte as one (#138).
            return dataclasses.replace(sensors, th_temp=None)
        return sensors

    def sensors_placeholder(self, raw_0x02: bytes) -> bool | None:
        return atw_sensors_are_placeholder(raw_0x02)

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        return atw_optional_probes(status, raw_frames)

    def reusable_subtypes(self, *, regular_polling: bool) -> tuple[int, ...]:
        return atw_reusable_subtypes(regular_polling=regular_polling)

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
        return apply_atw_overlays(
            status,
            sensors,
            raw_frames,
            retained_subtypes=retained_subtypes,
            energy_notify=energy_notify,
            context=context,
        )

    def counter_source_decision(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSourceDecision | None:
        return atw_counter_source_decision(probe_outcomes)

    def describe_variant(self, status: ITSStatus | None) -> str:
        body = bytes(status.raw_body) if status is not None and status.raw_body else b""
        if not body:
            return "atw_unclassified"
        if _is_27_byte_atw_status(body):
            return "atw_27_byte"
        if _is_rotenso_atw_status(body):
            return "atw_rotenso_25_byte"
        return f"atw_{len(body)}_byte"

    def _climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        if sensors is None:
            return None
        if sensors.raw_body[:1] == b"\x10" and sensors.twout_temp is not None:
            return sensors.twout_temp
        if atw_sensors_are_placeholder(sensors.raw_body):
            return None
        return sensors.th_temp

    def has_extended_telemetry(self, raw_frames: Mapping[int, bytes]) -> bool:
        return 0x10 in raw_frames

    def has_energy_frame(self, raw_frames: Mapping[int, bytes]) -> bool:
        return 0x10 in raw_frames or 0x04 in raw_frames

    def redact_frame(self, frame: bytes) -> bytes:
        if len(frame) < 12 or frame[0] != 0xAA or frame[2] != DEVICE_TYPE_C3:
            return frame
        body = frame[10:-1]
        # KJRH-120L 0x10 replies start with 10 FE and are masked by Kjrh120lAdapter
        # from body[140] so live power fields at body[102..137] stay intact (#413).
        if (
            body[:1] == bytes([ATW_UNIT_PARAMS_SUBTYPE])
            and body[1:2] != b"\xfe"
            and len(body) > ATW_UNIT_PARAMS_MASK_START
        ):
            return frame[:10] + mask_atw_unit_params_serial(body) + frame[-1:]
        return frame

    def is_scannable_sensors_frame(self, body: bytes) -> bool:
        return bool(body) and body[:1] != bytes([ATW_UNIT_PARAMS_SUBTYPE])

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return atw_climate_view(status, ctx)

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return atw_zone2_climate_view(status, ctx)

    def _dhw_target_temp(self, status: ITSStatus) -> float | None:
        basic = atw_c3_basic(status)
        return float(basic.dhw_target) if isinstance(basic, C3BasicStatus) else None

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        features = atw_features(status)
        basic = atw_c3_basic(status)
        if features.silent_level is not None:
            silent_level = features.silent_level
        elif basic is not None:
            silent_level = 1 if basic.silent_mode else 0
        elif sensors is None or sensors.ctrl_flag != 1:
            silent_level = 0
        else:
            silent_level = 2 if sensors.mute_level == 1 else 1

        if features.silent_mode is not None:
            silent_enabled: bool | None = features.silent_mode
        elif basic is not None:
            silent_enabled = basic.silent_mode
        elif sensors is None:
            silent_enabled = None
        else:
            silent_enabled = sensors.ctrl_flag == 1

        eco_enabled = (
            features.eco_mode
            if features.eco_mode is not None
            else (basic.eco_mode if basic is not None else None)
        )
        zone1_target_temp: float | None = None
        if basic is not None:
            zone1_target_temp = (
                float(basic.zone1_target) if basic.zone1_water_temp else basic.room_target
            )
        return DialectStateView(
            climate_current_temperature=self._climate_current_temperature(sensors),
            dhw_active=features.dhw_active,
            heating_active=atw_heating_active(features),
            tbh_running=features.tbh_running,
            reported_silent_level=features.silent_level,
            silent_level=silent_level,
            silent_enabled=silent_enabled,
            eco_enabled=eco_enabled,
            zone1_power=basic.zone1_power if basic is not None else None,
            zone1_target_temp=zone1_target_temp,
            zone1_water_target=float(basic.zone1_target) if basic is not None else None,
            room_target=basic.room_target if basic is not None else None,
            zone1_temp_mode=(
                ("water" if basic.zone1_water_temp else "room")
                if basic is not None
                else None
            ),
            zone2_water_target=float(basic.zone2_target) if basic is not None else None,
            zone1_curve_enabled=basic.zone1_curve if basic is not None else None,
            zone2_curve_enabled=basic.zone2_curve if basic is not None else None,
            dhw_power=basic.dhw_power if basic is not None else None,
            fast_dhw_enabled=basic.fast_dhw if basic is not None else None,
            tbh_enabled=basic.tbh if basic is not None else None,
            dhw_target_temp=self._dhw_target_temp(status),
            dhw_target_range=atw_dhw_target_range(basic),
        )

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        basic = atw_c3_basic(status)
        controllable = basic if ctx.c3_basic_control else None
        control = controllable is not None
        double_zone = basic is not None and basic.double_zone
        c3_possible = ctx.c3_basic_control
        zone2_curve = control and double_zone
        fast_dhw = controllable is not None and controllable.cap_dhw
        tbh = (
            controllable is not None
            and controllable.cap_dhw
            and bool(controllable.tbh_control)
        )
        return EntityCapabilities(
            # Boost has no C3 write (plan_atw_write refuses SetBoostCommand);
            # drop it so ATW units don't expose a permanently failing switch (#138).
            # Silent writes need the C3 opt-in.
            boost=UNSUPPORTED,
            mute=EntitySupport(
                exists=True, possible=True, available=True, writable=control
            ),
            zone2_climate=EntitySupport(
                exists=double_zone,
                possible=True,
                available=double_zone,
                writable=control and double_zone,
            ),
            dhw_water_heater=EntitySupport(
                exists=basic is not None and basic.cap_dhw,
                possible=True,
                available=basic is not None,
                writable=control,
            ),
            c3_controls=EntitySupport(
                exists=control, possible=c3_possible, available=control, writable=control
            ),
            zone2_curve=EntitySupport(
                exists=zone2_curve,
                possible=c3_possible,
                available=zone2_curve,
                writable=zone2_curve,
            ),
            fast_dhw=EntitySupport(
                exists=fast_dhw, possible=c3_possible, available=control, writable=fast_dhw
            ),
            tbh=EntitySupport(
                exists=tbh, possible=c3_possible, available=tbh, writable=tbh
            ),
            # The 0x04 push is the only source; it arrives only while the
            # session listens for MQTT push frames (#129). In HA-primary mode
            # an MQTT outage makes only this data unavailable (#315).
            push_operation=EntitySupport(
                exists=ctx.receives_push,
                possible=ctx.receives_push,
                available=ctx.receives_push and ctx.push_live,
            ),
            # On ATW only the 0x04 push carries the IBH bit (#129, #315).
            ibh_running=EntitySupport(
                exists=True, possible=True, available=ctx.push_live
            ),
            dhw_default_target_range=ATW_DHW_FALLBACK_RANGE,
        )

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_atw_write(command, ctx)
