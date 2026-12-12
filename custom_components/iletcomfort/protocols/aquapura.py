"""AQUAPURA protocol dialect (sn8 171000AU, AQS Energie split HPWH, #12, #110)."""

from __future__ import annotations

import dataclasses
from typing import Any

from ..commands import (
    HeatPumpCommand,
)
from ..dollin_protocol import ApiError
from .adapter import BaseProtocolAdapter
from .codecs import DEVICE_TYPE_C3, TEMP_OFFSET, build_c3_query
from .its import MODE_OFF, TEMP_RANGES, ITSSensors, ITSStatus
from .profile import ModelProfile
from .standard import (
    decode_c3_51byte_sensors,
    decode_c3_51byte_status,
    default_climate_temp_bounds,
    encode_legacy_its_set,
    plan_legacy_its_write,
)
from .views import (
    HVAC_COOL,
    HVAC_FAN_ONLY,
    HVAC_HEAT,
    HVAC_OFF,
    LEGACY_BOOST_MUTE,
    ClimateView,
    EntityCapabilities,
    ViewContext,
    legacy_climate_view,
)
from .write import FreshRead, WriteContext, WritePlan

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
# AQUAPURA status mode → HVAC mode. Cool is 3 here (2 is DHW, a heating mode),
# unlike the legacy ITS table where 2 is Cool; 5 = Auto has no HA mode.
_AQUAPURA_STATUS_TO_HVAC = {
    0: HVAC_OFF,
    1: HVAC_HEAT,
    2: HVAC_HEAT,
    3: HVAC_COOL,
    4: HVAC_FAN_ONLY,
}


def _is_aquapura_body(raw: bytes, subtype: int) -> bool:
    """Return True for a 51-byte 171000AU frame (body[0]=subtype, body[1]=0x01)."""
    return len(raw) >= _AQUAPURA_FRAME_MIN_LEN and raw[0] == subtype and raw[1] == 0x01


def _aquapura_temp_bounds(body: bytes) -> tuple[float, float] | None:
    """Return live (t5sMin, t5sMax) from 0x01 body[4..5] if valid."""
    if not _is_aquapura_body(body, 0x01):
        return None
    t_max = body[4] - TEMP_OFFSET
    t_min = body[5] - TEMP_OFFSET
    if 0 < t_min < t_max <= 90:
        return float(t_min), float(t_max)
    return None


def build_aquapura_set(
    mode: int,
    temperature: int,
    status_body: bytes | bytearray,
    *,
    mute_level: int = 0,
    ctrl_flag: int = 0,
) -> str:
    """Build a 62-byte AQUAPURA 171000AU SET frame (T_0000_C3_171000AU.lua L7539-7612).

    Preserves all controller settings from the 51-byte ``status_body`` at their
    true offsets (``ptcTemp``..``vacationMode`` and all 8 enable flags in
    ``status_body[24]``).
    """
    frame = bytearray(62)
    frame[0] = 0xAA
    frame[1] = 0x3D
    frame[2] = DEVICE_TYPE_C3
    frame[9] = 0x02
    frame[10] = 0x01
    frame[11] = 0x01
    frame[12] = mode
    frame[13] = temperature + TEMP_OFFSET

    if len(status_body) >= 31:
        frame[14] = status_body[18]  # ptcTemp
        frame[15] = status_body[19]  # trValue
        frame[16] = status_body[20]  # sterilizeHour
        frame[17] = status_body[21]  # sterilizeMinute
        frame[18] = status_body[22]  # sterilizeTs
        frame[19] = status_body[23]  # sterilizeCycle
        frame[20] = status_body[26]  # vacadaysStart hi
        frame[21] = status_body[27]  # vacadaysStart lo
        frame[22] = status_body[28]  # vacadaysEnd hi
        frame[23] = status_body[29]  # vacadaysEnd lo
        frame[24] = status_body[30]  # vacationMode
        frame[27] = status_body[24]  # 8 enable flags (optBackupEn..sterilizeEn)
        frame[28] = status_body[25]  # heatPumpWorkTempLimit

    frame[25] = mute_level
    frame[26] = ctrl_flag
    frame[61] = (~sum(frame[1:61]) + 1) & 0xFF
    return frame.hex()


def encode_aquapura_set(
    status_body: bytes,
    *,
    mode: int | None = None,
    temperature: int | None = None,
    boost: bool | None = None,
    mute: int | None = None,
    power_on: bool = False,
    last_on_state: tuple[int, int] | None = None,
) -> str:
    """Encode an AQUAPURA 171000AU SET from a fresh 0x01 status body.

    Falls back to ``encode_legacy_its_set`` for non-51-byte frames.
    """
    if not _is_aquapura_body(status_body, 0x01):
        return encode_legacy_its_set(
            status_body,
            mode=mode,
            temperature=temperature,
            boost=boost,
            mute=mute,
            power_on=power_on,
            last_on_state=last_on_state,
        )

    raw_mode = status_body[2]
    if raw_mode not in _AQUAPURA_MODES:
        raise ApiError(
            f"Unrecognized status mode {raw_mode}; refusing to send a "
            "control command using an unvalidated status layout"
        )

    if power_on and last_on_state is not None:
        if mode is None:
            mode = last_on_state[0]
        if temperature is None:
            temperature = last_on_state[1]

    # Auto (5) is not preserved implicitly unless an explicit mode is requested.
    eff_mode = mode if mode is not None else (None if raw_mode == 5 else raw_mode)
    if eff_mode is None:
        raise ApiError(
            "Cannot preserve Auto mode in a control command; "
            "select an explicit operating mode first"
        )

    eff_temp = temperature if temperature is not None else (status_body[3] - TEMP_OFFSET)

    eff_ctrl_flag = 0x00
    eff_mute_level = 0x00
    if boost is True:
        eff_ctrl_flag = 0x02
    elif mute is not None and mute != 0:
        eff_ctrl_flag = 0x01
        eff_mute_level = 0x00 if mute == 1 else 0x01

    if temperature is not None and eff_mode != MODE_OFF:
        bounds = _aquapura_temp_bounds(status_body)
        if bounds is not None:
            temp_min, temp_max = int(bounds[0]), int(bounds[1])
        elif eff_mode in TEMP_RANGES:
            temp_min, temp_max = TEMP_RANGES[eff_mode]
        else:
            temp_min, temp_max = 10, 75
        if not (temp_min <= eff_temp <= temp_max):
            mode_name = _AQUAPURA_MODES.get(eff_mode, str(eff_mode))
            raise ValueError(
                f"Temperature {eff_temp}C out of range for {mode_name} mode "
                f"(allowed: {temp_min}-{temp_max}C)"
            )

    return build_aquapura_set(
        mode=eff_mode,
        temperature=eff_temp,
        status_body=status_body,
        mute_level=eff_mute_level,
        ctrl_flag=eff_ctrl_flag,
    )


def _aquapura_plan(ctx: WriteContext, **change: Any) -> WritePlan:
    last_on_state = ctx.last_on_state

    def _encode(body: bytes) -> str:
        return encode_aquapura_set(body, last_on_state=last_on_state, **change)

    return WritePlan.read_modify_write(
        FreshRead(0x01, build_c3_query(0x01), require_echo=False),
        _encode,
        description=f"aquapura {change}",
    )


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


class AquapuraAdapter(BaseProtocolAdapter):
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

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        body = status.raw_body
        if not _is_aquapura_body(body, 0x01):
            return status
        # Delegate shared 51-byte Lua offsets to standard.decode_c3_51byte_status
        # and apply AQUAPURA's mode map (body[2] == 2 -> DHW).
        return dataclasses.replace(
            decode_c3_51byte_status(status),
            mode_name=_AQUAPURA_MODES.get(body[2], f"Unknown({body[2]})"),
        )

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        sensors = _drop_null_filled_water_block(sensors)
        if _is_aquapura_body(sensors.raw_body, 0x02):
            sensors = decode_c3_51byte_sensors(sensors)
        if status is not None and status.box_bottom_temp is not None:
            # Status body[17] == 0x23 is the null-fill and decodes to exactly 0.0:
            # this hardware variant reports no tank temperature. Publish unknown,
            # not 0.0 °C, and do not use the raw 0x02 th_temp byte (no evidence).
            return dataclasses.replace(
                sensors,
                th_temp=(
                    status.box_bottom_temp if status.box_bottom_temp != 0.0 else None
                ),
            )
        return sensors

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

    def _climate_temp_bounds(
        self, status: ITSStatus | None, set_mode: int | None
    ) -> tuple[float, float]:
        if status is not None:
            live = _aquapura_temp_bounds(status.raw_body)
            if live is not None:
                return live
        return default_climate_temp_bounds(set_mode)

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        return EntityCapabilities(boost=LEGACY_BOOST_MUTE, mute=LEGACY_BOOST_MUTE)

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return legacy_climate_view(
            status,
            lambda set_mode: self._climate_temp_bounds(status, set_mode),
            status_modes=_AQUAPURA_STATUS_TO_HVAC,
        )

    def restore_set_mode(self, status: ITSStatus) -> int | None:
        """AQUAPURA status modes already use SET codes (1=Heat, 2=DHW, 3=Cool, 4=Pump)."""
        return status.mode if status.mode in (1, 2, 3, 4) else None

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_legacy_its_write(
            command,
            ctx,
            build_plan=_aquapura_plan,
            clamp_temp=lambda c, temp: self.climate_view(c.status, ViewContext()).clamp(
                temp
            ),
        )
