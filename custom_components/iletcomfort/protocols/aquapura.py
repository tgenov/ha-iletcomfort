"""AQUAPURA protocol dialect (sn8 171000AU, AQS Energie split HPWH, #12, #110)."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses

from ..api import ITSSensors, ITSStatus
from ..c3_basic import C3BasicStatus
from ..c3_frame import build_c3_query
from .probes import CounterSource, OptionalProbe, OverlayContext, ProbeOutcome
from .push_energy import PushEnergyRules
from .profile import ModelProfile
from .read import ReadPlan, c3_sensors_read_plan, c3_status_read_plan
from ..commands import HeatPumpCommand
from .standard import default_climate_temp_bounds, plan_legacy_its_write
from .views import (
    LEGACY_BOOST_MUTE,
    NO_ZONE2_VIEW,
    ClimateView,
    EntityCapabilities,
    ViewContext,
    legacy_climate_view,
)
from .write import WriteContext, WritePlan


# Sensors (0x02) body[23..27]: T2, T2B, water inlet, water outlet, T1.
_WATER_BLOCK = slice(23, 28)
_NULL_FILL = 0x23  # equals TEMP_OFFSET, so an unused slot decodes to 0.0 °C

# AQUAPURA 171000AU 51-byte layout (T_0000_C3_171000AU_2024010201.lua).
_AQUAPURA_FRAME_MIN_LEN = 51
_AQUAPURA_MODES = {
    0: "Off",
    1: "Heat",
    2: "DHW",
    3: "Cool",
    4: "Water Pump",
    5: "Auto",
}


def _is_aquapura_body(raw: bytes, subtype: int) -> bool:
    """Return True for a 51-byte 171000AU frame (body[0]=subtype, body[1]=0x01)."""
    return len(raw) >= _AQUAPURA_FRAME_MIN_LEN and raw[0] == subtype and raw[1] == 0x01


def _drop_null_filled_water_block(sensors: ITSSensors) -> ITSSensors:
    """Set the water/coil block to unknown when the whole block is null-fill.

    The #12 hardware variant does not populate sensors body[23..27]; all five
    bytes hold ``0x23`` and decode to 0.0 °C ("Water Inlet Temperature" 0).
    Only the full block is filler: one or more ``0x23`` bytes next to another
    value is a real 0 °C reading and stays. Returns ``sensors`` itself when
    there is nothing to drop.
    """
    block = sensors.raw_body[_WATER_BLOCK]
    if len(block) != 5 or any(byte != _NULL_FILL for byte in block):
        return sensors
    return dataclasses.replace(
        sensors,
        t2_temp=None,
        t2b_temp=None,
        twin_temp=None,
        twout_temp=None,
        t1_temp=None,
    )


class AquapuraAdapter:
    """Dialect adapter for AQS Energie AQUAPURA split HPWH units.

    Standard status/sensor decode, except the tank temperature reads
    ``status.box_bottom_temp`` (status byte[17], offset-decoded) and is routed
    to ``th_temp`` ("DHW Tank Temperature") instead of ``twin_temp``. On the
    #12 hardware variant the whole water/coil block (sensors body[23..27]) is
    ``0x23`` null-fill; ``decode_sensors`` sets those five fields to None. A second 171000AU hardware
    variant publishes live inlet/outlet values while status byte[17] is the
    ``0x23`` null-fill (0.0), so ``decode_sensors`` sets ``th_temp`` to None.
    ``climate_current_temperature`` keeps a nonzero ``th_temp`` and otherwise
    falls back to ``twout_temp``, then ``twin_temp``.
    """

    profile = ModelProfile.AQUAPURA
    periodic_status_push = True
    accepts_status_push = True
    push_energy: PushEnergyRules | None = None
    offers_c3_basic_control = False
    supports_primary_push = False
    probe_catalogue: tuple[OptionalProbe, ...] = ()
    latches_zone1_capability = False
    legacy_silent_flag = True
    polls_extended_telemetry = False

    def build_query(self, subtype: int) -> str:
        return build_c3_query(subtype)

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        return c3_status_read_plan(self)

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        return c3_sensors_read_plan(self)

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        body = status.raw_body
        if not _is_aquapura_body(body, 0x01):
            return status
        # T_0000_C3_171000AU_2024010201.lua L6609-6693:
        # body[2]=mode (2=DHW), body[13]=valid flags, body[15]=errorCode,
        # body[16]=status flags (0x80 compSta, 0x60 ibh1/2Sta, 0x01 sterilizeSta),
        # body[24]=enable flags, body[42]=runMode, body[43]=u8 compFrq,
        # body[50]=pumpOSta(0x01)|pumpSSta(0x02).
        flags = body[16]
        valid = body[13]
        pumps = body[50]
        return dataclasses.replace(
            status,
            mode_name=_AQUAPURA_MODES.get(body[2], f"Unknown({body[2]})"),
            pump_outdoor=bool(pumps & 0x01),
            pump_system=bool(pumps & 0x02),
            force_heat_valid=bool(valid & 0x80),
            mute_valid=bool(valid & 0x40),
            sterilize_valid=bool(valid & 0x01),
            status_flags_raw=flags,
            comp_running=bool(flags & 0x80),
            ibh_running=bool(flags & 0x60),
            sterilize_running=bool(flags & 0x01),
            error_code=body[15],
            enable_flags_1=body[24],
            enable_flags_2=0,
            comp_frq=body[43],
        )

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        sensors = _drop_null_filled_water_block(sensors)
        raw = sensors.raw_body
        updates: dict[str, object] = {}
        if _is_aquapura_body(raw, 0x02):
            # T_0000_C3_171000AU_2024010201.lua L6696-6756:
            # body[4..11]=u16 BE heater run hours, body[17]=suction Th,
            # body[28]=u8 oduCurrent, body[29..30]=u16 BE oduVoltage,
            # body[45..46]=u16 BE hpcValue.
            updates.update(
                {
                    "ibh1_total_run_hours": (raw[4] << 8) | raw[5],
                    "ibh2_total_run_hours": (raw[6] << 8) | raw[7],
                    "tbh_total_run_hours": (raw[8] << 8) | raw[9],
                    "ahs_total_run_hours": (raw[10] << 8) | raw[11],
                    "suction_temp": float(raw[17]),
                    "odu_current": float(raw[28]),
                    "odu_voltage": (raw[29] << 8) | raw[30],
                    "hpc_value": (raw[45] << 8) | raw[46],
                }
            )
        if status is not None and status.box_bottom_temp is not None:
            # Status body[17] == 0x23 is the null-fill and decodes to exactly 0.0:
            # this hardware variant reports no tank temperature. Publish unknown,
            # not 0.0 °C, and do not use the raw 0x02 th_temp byte (no evidence).
            updates["th_temp"] = (
                status.box_bottom_temp if status.box_bottom_temp != 0.0 else None
            )
        if not updates:
            return sensors
        return dataclasses.replace(sensors, **updates)  # type: ignore[arg-type]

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

    def describe_variant(self, status: ITSStatus | None) -> str:
        return "aquapura"

    def climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        if sensors is None:
            return None
        if sensors.th_temp not in (None, 0.0):
            return sensors.th_temp
        if sensors.twout_temp is not None:
            return sensors.twout_temp
        return sensors.twin_temp

    def climate_temp_bounds(
        self, status: ITSStatus | None, set_mode: int | None
    ) -> tuple[float, float]:
        return default_climate_temp_bounds(set_mode)

    def is_kjrh120l_dual(
        self, status: ITSStatus | None, zone1_latched: bool
    ) -> bool:
        return False

    def c3_basic(self, status: ITSStatus | None) -> C3BasicStatus | None:
        return None

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        return None

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        return EntityCapabilities(boost=LEGACY_BOOST_MUTE, mute=LEGACY_BOOST_MUTE)

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return legacy_climate_view(status, default_climate_temp_bounds)

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return NO_ZONE2_VIEW

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_legacy_its_write(command, ctx)
