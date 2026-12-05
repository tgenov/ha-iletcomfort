"""KJRH-120L2 page dialect (sn8 17100007, Kaisai KHC-12RY3-B, #272).

The controller does not answer the standard C3 subtype queries: the cloud
echoes the 0x01 query back as a 1-byte body (``aa,0b,c3,...,03,01,2e``). It
answers "page" queries through the same Dollin ``send_hex_command`` route:
message type 0x03 with the 10-byte body
``00 <page u16 BE> ff 1c ff ff 00 ff ff``.

Reply body (frame[10:-1]): ``00 <page u16 BE>`` and then the page data. All
values are big-endian. Temperatures are signed i16 x10 (``0x7fff`` and
``0x8000`` mark an unused field). Other u16 fields use ``0xffff`` for an
unused field. The u32 counters use ``0`` and ``0xffffffff`` for an unknown
value; they stay ``None`` (never 0, because the sensors are TOTAL_INCREASING).

The integration reads three pages:

- 0x2010 (configuration): Zone 1 power, run mode, targets and limits.
- 0x2F10 (telemetry): compressor, temperatures, ODU and DC electrical data.
- 0x2F12 (energy): cumulative thermal and electrical energy.

The mapped offsets come from one unit, captured on 2026-11-30 with the
compressor running. They were compared with controller photos taken at a
different time; that is not a paired capture. Only the fields that agree are
mapped. A 2026-12-01 log with photos in the same seconds pairs the Zone 1
target, water outlet, outdoor temperature and run mode (see AGENTS.md). The
0x2F10 Tp (discharge), Th (suction) and TF probes, the buffer tank, the fans,
the pump and the pump PWM are not mapped: the integration fields
``tp_temp`` / ``tf_temp`` / ``th_temp`` mean plate HX / refrigerant / DHW tank,
which are different sensors. The instantaneous power and capacity in 0x2F12
are not mapped. Page 0x2F17 is not read. No error-code location is known, so
``error_code`` is None (unknown, as on KJR-86T3; #319).

Writes use a sparse TLV on page 0x2010 (message type 0x02, body
``00 20 10 ff ff ff ff 01 ff ff <field u16 BE> <len u8> <value>``). On
2026-12-01, Zone 1 power (field ``0x0000``, 1 byte) and Zone 1 target
temperature (field ``0x0004``, 2 bytes u16 x10) were validated on hardware
with full request, reply and 0x2010 readback captures (#272). All other
writes (including run-mode switching) remain refused.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from dataclasses import dataclass

from ..api import MODE_COOL, ITSSensors, ITSStatus
from ..c3_basic import C3BasicStatus
from ..c3_frame import build_c3_frame, build_c3_query, extract_c3_body, parse_hex_response
from ..cloud import ApiError
from ..commands import (
    HeatPumpCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetTargetTemperatureCommand,
    SetZonePowerCommand,
    SetZoneTargetCommand,
)
from .probes import CounterSource, OptionalProbe, OverlayContext, ProbeOutcome
from .profile import ModelProfile
from .push_energy import PushEnergyRules
from .read import ReadPlan
from .views import (
    HEAT_OFF_MODES,
    HVAC_COOL,
    NO_ZONE2_VIEW,
    ClimateView,
    EntityCapabilities,
    ViewContext,
    legacy_climate_view,
)
from .write import STATUS_NOT_REPORTED, WriteContext, WritePlan, WriteRefused

_LOGGER = logging.getLogger(__name__)

KJRH120L2_PAGE_CONFIG = 0x2010
KJRH120L2_PAGE_TELEMETRY = 0x2F10
KJRH120L2_PAGE_ENERGY = 0x2F12
KJRH120L2_QUERY_TAIL = (0xFF, 0x1C, 0xFF, 0xFF, 0x00, 0xFF, 0xFF)
KJRH120L2_WRITE_TAIL = (0xFF, 0xFF, 0xFF, 0xFF, 0x01, 0xFF, 0xFF)
# Validated page 0x2010 sparse TLV field IDs (#272).
KJRH120L2_FIELD_ZONE1_POWER = 0x0000
KJRH120L2_FIELD_ZONE1_TARGET = 0x0004
# A real page reply is long; the echo of an unsupported query has 1 byte.
KJRH120L2_MIN_PAGE_LEN = 20

# Page 0x2010 (configuration), reply body offsets.
KJRH120L2_ZONE1_POWER_INDEX = 10  # 0 off, 1 on
KJRH120L2_RUN_MODE_INDEX = 13  # midea-local C3: 1 auto, 2 cool, 3 heat
KJRH120L2_ZONE1_TARGET_INDEX = 14  # i16 x10
KJRH120L2_ZONE2_TARGET_INDEX = 16  # i16 x10
KJRH120L2_ROOM_TARGET_INDEX = 18  # i16 x10
KJRH120L2_DHW_TARGET_INDEX = 20  # i16 x10
KJRH120L2_DHW_CAPABLE_INDEX = 30
KJRH120L2_ZONE1_HEAT_MAX_INDEX = 43  # u16 x10
KJRH120L2_ZONE1_HEAT_MIN_INDEX = 45
KJRH120L2_ZONE1_COOL_MAX_INDEX = 47
KJRH120L2_ZONE1_COOL_MIN_INDEX = 49
KJRH120L2_ROOM_MAX_INDEX = 59
KJRH120L2_ROOM_MIN_INDEX = 61
KJRH120L2_DHW_MAX_INDEX = 63
KJRH120L2_DHW_MIN_INDEX = 65

# Page 0x2010 fault code (offset 69 + 10-byte header = body[79], u8; Lua L497).
KJRH120L2_ERROR_CODE_INDEX = 79

# Page 0x2F10 (telemetry), reply body offsets.
KJRH120L2_COMP_FRQ_INDEX = 10  # u8 Hz
KJRH120L2_FAN_SPEED_INDEX = 11  # u16 RPM (Lua L1054)
KJRH120L2_T3_INDEX = 13  # i16 x10
KJRH120L2_T4_INDEX = 15  # i16 x10
KJRH120L2_TP_INDEX = 17  # i16 x10 (tempTp, discharge; Lua L1481, #272)
KJRH120L2_WATER_INLET_INDEX = 19  # i16 x10
KJRH120L2_WATER_OUTLET_INDEX = 21  # i16 x10
KJRH120L2_ODU_CURRENT_INDEX = 23  # u16 A
KJRH120L2_ODU_VOLTAGE_INDEX = 25  # u16 V
KJRH120L2_T1_INDEX = 27  # i16 x10 (tempT1, leaving water; Lua L1486, #272)
KJRH120L2_T2_INDEX = 31  # i16 x10 (tempT2, plate HX liquid; Lua L1488, #272)
KJRH120L2_T2B_INDEX = 33  # i16 x10 (tempT2b, plate HX gas; Lua L1489, #272)
KJRH120L2_PRESSURE_H_INDEX = 39  # u16 x10 = kPa
KJRH120L2_PRESSURE_L_INDEX = 41  # u16 x10 = kPa (Lua L1095)
KJRH120L2_TH_INDEX = 43  # i16 x10 (tempTh, suction; Lua L1494, #272)
KJRH120L2_COMP_TARGET_FRQ_INDEX = 45  # u8 Hz (Lua L1106)
KJRH120L2_TF_INDEX = 46  # i16 x10 (tempTf, IPM module; Lua L1496, #272)
KJRH120L2_WATER_FLOW_INDEX = 52  # u16, /100 = m3/h
KJRH120L2_UNIT_CAPACITY_INDEX = 54  # u16, /100 = kW (Lua L1120)
KJRH120L2_COMP_HOURS_INDEX = 88  # u32 h
KJRH120L2_EXV_INDEX = 127  # u16 steps
KJRH120L2_BUFFER_TANK_INDEX = 137  # i16 x10 (TBt_buffer_tank_temp; Lua L1536, #272)
KJRH120L2_DC_VOLTAGE_INDEX = 141  # u16 V
KJRH120L2_DC_CURRENT_INDEX = 143  # u16 /100 A
# Outputs and lifetime run hours (T_0000_C3_10004830_2025112601.lua L1543-1557).
KJRH120L2_PUMP_I_INDEX = 148  # u8 OnOff (Pump_I)
KJRH120L2_PUMP_O_INDEX = 149  # u8 OnOff (Pump_O)
KJRH120L2_IBH1_INDEX = 153  # u8 OnOff (IBH1)
KJRH120L2_IBH2_INDEX = 154  # u8 OnOff (IBH2)
KJRH120L2_FAN_HOURS_INDEX = 157  # u32 h (Fan_total_run_time)
KJRH120L2_IBH1_HOURS_INDEX = 165  # u32 h (IBH1_total_run_time)
KJRH120L2_IBH2_HOURS_INDEX = 169  # u32 h (IBH2_total_run_time)
KJRH120L2_TBH_HOURS_INDEX = 173  # u32 h (TBH_total_run_time)
KJRH120L2_AHS_HOURS_INDEX = 177  # u32 h (AHS_total_run_time)

# Page 0x2F12 (energy), reply body offsets.
KJRH120L2_THERMAL_ENERGY_INDEX = 25  # u32 /100 kWh, produced
KJRH120L2_ELECTRIC_ENERGY_INDEX = 37  # u32 /100 kWh, consumed

# IduMode (T_0000_C3_10004830_2025112601.lua L90-100, L426): 2=cool, 3=heat, 5=auto.
KJRH120L2_RUN_MODE_COOL = 2
KJRH120L2_RUN_MODE_HEAT = 3
KJRH120L2_RUN_MODE_AUTO = 5
# Controller run mode -> (status mode, status mode name).
_RUN_MODE_TO_STATUS = {
    KJRH120L2_RUN_MODE_HEAT: (1, "Heat"),
    KJRH120L2_RUN_MODE_COOL: (2, "Cool"),
    KJRH120L2_RUN_MODE_AUTO: (3, "Auto"),
}
# Zone 1 heat range when the unit reports no valid limits.
KJRH120L2_FALLBACK_RANGE = (35.0, 65.0)

KJRH120L2_UNSUPPORTED_WRITE = (
    "Only Zone 1 power and target temperature writes are validated on the "
    "KJRH-120L2 (#272); use the iLetComfort app to change other settings"
)
KJRH120L2_RUN_MODE_SWITCH_REFUSED = (
    "Switching run mode on the KJRH-120L2 is not validated yet (#272); "
    "use the iLetComfort app to change between Heat and Cool"
)

_UNUSED_U8 = 0xFF
_UNUSED_S16 = (0x7FFF, 0x8000)
_UNUSED_U16 = 0xFFFF
_UNUSED_U32 = (0, 0xFFFFFFFF)


@dataclass
class Kjrh120l2Status:
    """KJRH-120L2 page fields kept for diagnostics (``ITSStatus.kjrh120l2``).

    ``None`` means not decoded or marked unused. ``energy_page`` is the raw
    page-0x2F12 body as hex, kept so that a report can show it.
    """

    zone1_power: bool | None = None
    run_mode: int | None = None
    zone1_target: float | None = None
    zone2_target: float | None = None
    room_target: float | None = None
    dhw_target: float | None = None
    dhw_capable: bool | None = None
    zone1_heat_max: float | None = None
    zone1_heat_min: float | None = None
    zone1_cool_max: float | None = None
    zone1_cool_min: float | None = None
    room_max: float | None = None
    room_min: float | None = None
    dhw_max: float | None = None
    dhw_min: float | None = None
    energy_page: str | None = None


_NO_KJRH120L2_STATUS = Kjrh120l2Status()


def kjrh120l2_status(status: ITSStatus | None) -> Kjrh120l2Status:
    """Return the KJRH-120L2 fields of ``status`` (all ``None`` when absent)."""
    if status is None or status.kjrh120l2 is None:
        return _NO_KJRH120L2_STATUS
    return status.kjrh120l2


def build_kjrh120l2_page_query(page: int) -> str:
    """Return the read-only page query frame for ``page``."""
    body = bytes([0x00, (page >> 8) & 0xFF, page & 0xFF, *KJRH120L2_QUERY_TAIL])
    return build_c3_frame(0x03, body)


def build_kjrh120l2_page_write(page: int, field: int, value: bytes) -> str:
    """Return a sparse TLV page SET frame (message type 0x02) for one field."""
    if not 1 <= len(value) <= 0xFF:
        raise ValueError(f"Invalid KJRH-120L2 TLV value length: {len(value)}")
    body = bytes(
        [
            0x00,
            (page >> 8) & 0xFF,
            page & 0xFF,
            *KJRH120L2_WRITE_TAIL,
            (field >> 8) & 0xFF,
            field & 0xFF,
            len(value),
            *value,
        ]
    )
    return build_c3_frame(0x02, body)


def build_kjrh120l2_zone1_power_write(on: bool) -> str:
    """Return the validated page 0x2010 SET frame for Zone 1 power (#272)."""
    return build_kjrh120l2_page_write(
        KJRH120L2_PAGE_CONFIG,
        KJRH120L2_FIELD_ZONE1_POWER,
        bytes([1 if on else 0]),
    )


def build_kjrh120l2_zone1_target_write(temperature: float) -> str:
    """Return the validated page 0x2010 SET frame for Zone 1 target °C (#272)."""
    raw = round(temperature * 10)
    if not 0 <= raw <= 0xFFFF:
        raise ValueError(f"Zone 1 target temperature out of u16 range: {temperature}")
    return build_kjrh120l2_page_write(
        KJRH120L2_PAGE_CONFIG,
        KJRH120L2_FIELD_ZONE1_TARGET,
        raw.to_bytes(2, "big"),
    )


def verify_kjrh120l2_write(command_hex: str, response_hex: str) -> None:
    """Raise ``ApiError`` when the device echoed a write or returned no page 0x2010 reply."""
    try:
        raw_reply = parse_hex_response(response_hex)
    except ValueError as err:
        raise ApiError(f"The KJRH-120L2 write returned invalid hex: {err}") from err
    if bytes(raw_reply) == bytes.fromhex(command_hex):
        raise ApiError("The KJRH-120L2 rejected the write (command echoed back)")
    try:
        _body_type, body = extract_c3_body(raw_reply)
    except ValueError as err:
        raise ApiError(f"The KJRH-120L2 write returned an invalid reply: {err}") from err
    if not kjrh120l2_page_matches(body, KJRH120L2_PAGE_CONFIG):
        raise ApiError(
            "The KJRH-120L2 write did not return an updated page 0x2010 reply"
        )


def kjrh120l2_page_matches(body: bytes | bytearray, page: int) -> bool:
    """Return whether ``body`` is a real reply for ``page`` (not an echo)."""
    return (
        len(body) >= KJRH120L2_MIN_PAGE_LEN
        and body[0] == 0x00
        and body[1] == (page >> 8) & 0xFF
        and body[2] == page & 0xFF
    )


def parse_kjrh120l2_page_reply(response_hex: str, page: int) -> bytes:
    """Parse one page reply; raise ``ApiError`` for an echo or another page."""
    _body_type, body = extract_c3_body(parse_hex_response(response_hex))
    if not kjrh120l2_page_matches(body, page):
        # Never put the reply itself in the text: this message reaches the
        # HA log and the setup-retry reason, and a page may hold the unit
        # serial (KJR-86T3 table 1000 does, #130; #320).
        raise ApiError(
            f"Page 0x{page:04X} query returned no device data; device may be "
            f"offline or unsupported ({len(body)} body bytes, "
            f"starting {bytes(body[:3]).hex(',') or 'empty'})"
        )
    return bytes(body)


def parse_optional_kjrh120l2_page_reply(
    response_hex: str, page: int
) -> bytes | None:
    """Parse an optional page reply; return ``None`` for an echo or bad frame.

    The energy page must not stop the status read: the configuration page
    alone gives the climate state. A cloud ``ApiError`` raised by
    ``send_hex_command`` (for example ``1214``) still stops the read.
    """
    try:
        return parse_kjrh120l2_page_reply(response_hex, page)
    except (ApiError, ValueError):
        _LOGGER.debug("Page 0x%04X gave no device data; energy stays unknown", page)
        return None


def _u8(body: bytes | bytearray, index: int) -> int | None:
    if len(body) <= index:
        return None
    raw = body[index]
    return None if raw == _UNUSED_U8 else raw


def _u16(body: bytes | bytearray, index: int) -> int | None:
    if len(body) < index + 2:
        return None
    raw = (body[index] << 8) | body[index + 1]
    return None if raw == _UNUSED_U16 else raw


def _u16_tenths(body: bytes | bytearray, index: int) -> float | None:
    raw = _u16(body, index)
    return None if raw is None else raw / 10


def _temp(body: bytes | bytearray, index: int) -> float | None:
    """Signed i16 x10 temperature; ``None`` for an unused marker."""
    if len(body) < index + 2:
        return None
    raw = (body[index] << 8) | body[index + 1]
    if raw in _UNUSED_S16:
        return None
    value = raw - 0x10000 if raw & 0x8000 else raw
    return round(value / 10, 1)


def _u32(body: bytes | bytearray, index: int) -> int | None:
    """Unsigned u32; ``None`` for missing bytes or 0xFFFFFFFF."""
    if len(body) < index + 4:
        return None
    raw = int.from_bytes(body[index : index + 4], "big")
    return None if raw == 0xFFFFFFFF else raw


def _counter(body: bytes | bytearray, index: int) -> int | None:
    """u32 cumulative counter; ``None`` for 0 / 0xFFFFFFFF (never a reading)."""
    if len(body) < index + 4:
        return None
    raw = int.from_bytes(body[index : index + 4], "big")
    return None if raw in _UNUSED_U32 else raw


def decode_kjrh120l2_status(
    config: bytes | bytearray, energy: bytes | bytearray | None
) -> ITSStatus:
    """Decode pages 0x2010 (configuration) and 0x2F12 (energy) into a status.

    Status mode: Zone 1 off reads 0 ("Off"); on, the run mode selects 1 Heat,
    2 Cool or 3 Auto. Only Heat was seen on hardware. An unknown run mode
    reads 0 with the name ``Unknown(<n>)``, so the card never claims a mode
    that the frame does not show. The legacy climate view shows Auto (3) as
    "off", the same as for every other legacy dialect.

    ``energy`` is ``None`` when page 0x2F12 gave no device data. The energy
    counters then stay unknown, and the configuration is still decoded.
    """
    if energy is None:
        energy = b""
    status = ITSStatus()
    status.raw_body = bytes(config)
    # Fault code at page 0x2010 body[79] (u8, 0xFF -> None; Lua L497).
    status.error_code = _u8(config, KJRH120L2_ERROR_CODE_INDEX)
    # Page 0x2010 has no compressor or backup-heater signal: unknown, not off.
    # The 0x2F10 overlay sets the compressor state (``apply_overlays``).
    status.comp_running = None
    status.ibh_running = None

    power = _u8(config, KJRH120L2_ZONE1_POWER_INDEX)
    run_mode = _u8(config, KJRH120L2_RUN_MODE_INDEX)
    page = Kjrh120l2Status(
        zone1_power=None if power is None else power != 0,
        run_mode=run_mode,
        zone1_target=_temp(config, KJRH120L2_ZONE1_TARGET_INDEX),
        zone2_target=_temp(config, KJRH120L2_ZONE2_TARGET_INDEX),
        room_target=_temp(config, KJRH120L2_ROOM_TARGET_INDEX),
        dhw_target=_temp(config, KJRH120L2_DHW_TARGET_INDEX),
        dhw_capable=(
            None
            if (cap := _u8(config, KJRH120L2_DHW_CAPABLE_INDEX)) is None
            else cap != 0
        ),
        zone1_heat_max=_temp(config, KJRH120L2_ZONE1_HEAT_MAX_INDEX),
        zone1_heat_min=_temp(config, KJRH120L2_ZONE1_HEAT_MIN_INDEX),
        zone1_cool_max=_temp(config, KJRH120L2_ZONE1_COOL_MAX_INDEX),
        zone1_cool_min=_temp(config, KJRH120L2_ZONE1_COOL_MIN_INDEX),
        room_max=_temp(config, KJRH120L2_ROOM_MAX_INDEX),
        room_min=_temp(config, KJRH120L2_ROOM_MIN_INDEX),
        dhw_max=_temp(config, KJRH120L2_DHW_MAX_INDEX),
        dhw_min=_temp(config, KJRH120L2_DHW_MIN_INDEX),
        energy_page=bytes(energy).hex() if energy else None,
    )
    status.kjrh120l2 = page

    if page.zone1_power is True and run_mode is not None:
        status.mode, status.mode_name = _RUN_MODE_TO_STATUS.get(
            run_mode, (0, f"Unknown({run_mode})")
        )

    electric = _counter(energy, KJRH120L2_ELECTRIC_ENERGY_INDEX)
    if electric is not None:
        status.total_kwh = round(electric / 100, 2)
    thermal = _counter(energy, KJRH120L2_THERMAL_ENERGY_INDEX)
    if thermal is not None:
        # ``total_thermal_kwh`` is an int field; floor keeps it monotonic.
        status.total_thermal_kwh = thermal // 100
    return status


def decode_kjrh120l2_sensors(telemetry: bytes | bytearray) -> ITSSensors:
    """Decode the sensor fields of page 0x2F10 (telemetry).

    ``th_temp`` (DHW tank) stays ``None`` here (not mapped on this page).
    """
    sensors = ITSSensors()
    sensors.raw_body = bytes(telemetry)
    sensors.t3_temp = _temp(telemetry, KJRH120L2_T3_INDEX)
    sensors.t4_temp = _temp(telemetry, KJRH120L2_T4_INDEX)
    sensors.tp_temp = _temp(telemetry, KJRH120L2_TP_INDEX)
    sensors.twin_temp = _temp(telemetry, KJRH120L2_WATER_INLET_INDEX)
    sensors.twout_temp = _temp(telemetry, KJRH120L2_WATER_OUTLET_INDEX)
    sensors.t1_temp = _temp(telemetry, KJRH120L2_T1_INDEX)
    sensors.t2_temp = _temp(telemetry, KJRH120L2_T2_INDEX)
    sensors.t2b_temp = _temp(telemetry, KJRH120L2_T2B_INDEX)
    sensors.suction_temp = _temp(telemetry, KJRH120L2_TH_INDEX)
    sensors.tf_temp = _temp(telemetry, KJRH120L2_TF_INDEX)
    sensors.buffer_tank_temp = _temp(telemetry, KJRH120L2_BUFFER_TANK_INDEX)
    current = _u16(telemetry, KJRH120L2_ODU_CURRENT_INDEX)
    sensors.odu_current = None if current is None else float(current)
    sensors.odu_voltage = _u16(telemetry, KJRH120L2_ODU_VOLTAGE_INDEX)
    sensors.water_flow = _u16(telemetry, KJRH120L2_WATER_FLOW_INDEX)
    sensors.dc_voltage = _u16(telemetry, KJRH120L2_DC_VOLTAGE_INDEX)
    dc_current = _u16(telemetry, KJRH120L2_DC_CURRENT_INDEX)
    sensors.dc_current = None if dc_current is None else round(dc_current / 100)
    for attr, idx in (
        ("ibh1_total_run_hours", KJRH120L2_IBH1_HOURS_INDEX),
        ("ibh2_total_run_hours", KJRH120L2_IBH2_HOURS_INDEX),
        ("tbh_total_run_hours", KJRH120L2_TBH_HOURS_INDEX),
        ("ahs_total_run_hours", KJRH120L2_AHS_HOURS_INDEX),
    ):
        hours = _u32(telemetry, idx)
        if hours is not None:
            setattr(sensors, attr, hours)
    return sensors


def apply_kjrh120l2_telemetry(
    status: ITSStatus, sensors: ITSSensors | None
) -> ITSStatus:
    """Copy the status fields of page 0x2F10 into ``status``.

    The sensors read carries page 0x2F10; the compressor, pressure, EXV and
    run-hour values belong to the status. When the sensors query fails, the
    coordinator keeps the last sensors, so these values are then as old as
    that page. A sensors body that is not page 0x2F10 changes nothing.
    """
    if sensors is None or not kjrh120l2_page_matches(
        sensors.raw_body, KJRH120L2_PAGE_TELEMETRY
    ):
        return status
    body = sensors.raw_body
    comp_frq = _u8(body, KJRH120L2_COMP_FRQ_INDEX)
    pressure = _u16(body, KJRH120L2_PRESSURE_H_INDEX)
    pressure_l = _u16(body, KJRH120L2_PRESSURE_L_INDEX)
    capacity = _u16(body, KJRH120L2_UNIT_CAPACITY_INDEX)
    pump_i = _u8(body, KJRH120L2_PUMP_I_INDEX)
    pump_o = _u8(body, KJRH120L2_PUMP_O_INDEX)
    ibh1 = _u8(body, KJRH120L2_IBH1_INDEX)
    ibh2 = _u8(body, KJRH120L2_IBH2_INDEX)
    ibh_running: bool | None = (
        None if ibh1 is None or ibh2 is None else bool(ibh1 or ibh2)
    )
    fan_hours = _counter(body, KJRH120L2_FAN_HOURS_INDEX)
    return dataclasses.replace(
        status,
        comp_frq=comp_frq,
        comp_running=None if comp_frq is None else comp_frq > 0,
        pump_system=status.pump_system if pump_i is None else bool(pump_i),
        pump_outdoor=status.pump_outdoor if pump_o is None else bool(pump_o),
        ibh_running=ibh_running,
        fan_speed_rpm=_u16(body, KJRH120L2_FAN_SPEED_INDEX),
        pressure_h=None if pressure is None else pressure * 10,
        pressure_l=None if pressure_l is None else pressure_l * 10,
        comp_target_frq=_u8(body, KJRH120L2_COMP_TARGET_FRQ_INDEX),
        unit_capacity_kw=None if capacity is None else capacity / 100,
        comp_total_run_hours=_counter(body, KJRH120L2_COMP_HOURS_INDEX),
        fan_total_run_hours=(
            status.fan_total_run_hours if fan_hours is None else fan_hours
        ),
        exv_drg=_u16(body, KJRH120L2_EXV_INDEX),
    )


def _valid_range(low: float | None, high: float | None) -> tuple[float, float] | None:
    if low is None or high is None or low >= high:
        return None
    return low, high


def kjrh120l2_temp_bounds(
    status: ITSStatus | None, set_mode: int | None
) -> tuple[float, float]:
    """Zone 1 ``(min, max)`` for the run mode, else the 35-65 °C fallback."""
    page = kjrh120l2_status(status)
    cooling = set_mode == MODE_COOL or page.run_mode == KJRH120L2_RUN_MODE_COOL
    if cooling:
        limits = _valid_range(page.zone1_cool_min, page.zone1_cool_max)
    else:
        limits = _valid_range(page.zone1_heat_min, page.zone1_heat_max)
    return limits if limits is not None else KJRH120L2_FALLBACK_RANGE


def kjrh120l2_climate_view(status: ITSStatus | None) -> ClimateView:
    """Zone 1 climate card: power, run mode and Zone 1 target from page 0x2010."""
    page = kjrh120l2_status(status)
    modes: tuple[str, ...] = HEAT_OFF_MODES
    if status is not None and status.mode == 2:
        modes = (*HEAT_OFF_MODES, HVAC_COOL)
    view = legacy_climate_view(
        status,
        lambda set_mode: kjrh120l2_temp_bounds(status, set_mode),
        hvac_modes=modes,
        zone1_target=page.zone1_target,
    )
    if page.zone1_target is None:
        # Never fall back to the legacy setpoint byte (a fake 0 °C).
        view = dataclasses.replace(view, target_temperature=None)
    return view


def plan_kjrh120l2_write(command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
    """Plan a validated KJRH-120L2 page 0x2010 write (#272).

    Validated on hardware (2026-12-01): Zone 1 power (field 0x0000) and Zone 1
    target temperature (field 0x0004). Run-mode switching and all other fields
    remain refused until captured.
    """
    if isinstance(command, SetPowerCommand):
        return WritePlan.static(
            build_kjrh120l2_zone1_power_write(command.on),
            f"kjrh120l2 zone1_power={command.on}",
            verify=verify_kjrh120l2_write,
        )
    if isinstance(command, SetZonePowerCommand) and command.zone == 1:
        return WritePlan.static(
            build_kjrh120l2_zone1_power_write(command.on),
            f"kjrh120l2 zone1_power={command.on}",
            verify=verify_kjrh120l2_write,
        )
    if isinstance(command, SetHvacModeCommand):
        if command.mode == "off":
            return WritePlan.static(
                build_kjrh120l2_zone1_power_write(False),
                "kjrh120l2 zone1_power=False",
                verify=verify_kjrh120l2_write,
            )
        if command.mode in ("heat", "cool"):
            if ctx.status is None:
                raise WriteRefused(STATUS_NOT_REPORTED)
            expected_run_mode = (
                KJRH120L2_RUN_MODE_HEAT
                if command.mode == "heat"
                else KJRH120L2_RUN_MODE_COOL
            )
            if kjrh120l2_status(ctx.status).run_mode != expected_run_mode:
                raise WriteRefused(KJRH120L2_RUN_MODE_SWITCH_REFUSED)
            return WritePlan.static(
                build_kjrh120l2_zone1_power_write(True),
                f"kjrh120l2 zone1_power=True ({command.mode})",
                verify=verify_kjrh120l2_write,
            )
        raise WriteRefused(KJRH120L2_UNSUPPORTED_WRITE)
    if isinstance(command, SetTargetTemperatureCommand) or (
        isinstance(command, SetZoneTargetCommand) and command.zone == 1
    ):
        temp = round(kjrh120l2_climate_view(ctx.status).clamp(command.temperature), 1)
        return WritePlan.static(
            build_kjrh120l2_zone1_target_write(temp),
            f"kjrh120l2 zone1_target={temp}",
            verify=verify_kjrh120l2_write,
        )
    raise WriteRefused(KJRH120L2_UNSUPPORTED_WRITE)


class Kjrh120l2Adapter:
    """Dialect adapter for the KJRH-120L2 page controller (#272)."""

    profile = ModelProfile.KJRH120L2
    # No 0x01 push has been seen from this controller.
    periodic_status_push = False
    # The controller does not use the 0x01 layout, so a pushed 0x01 frame
    # cannot be decoded; the polled page state stays.
    accepts_status_push = False
    push_energy: PushEnergyRules | None = None
    offers_c3_basic_control = False
    supports_primary_push = False
    probe_catalogue: tuple[OptionalProbe, ...] = ()
    latches_zone1_capability = False
    legacy_silent_flag = True
    # Each poll reads page 0x2F10 (EXV, flow, DC bus) and 0x2F12 (thermal energy).
    polls_extended_telemetry = True

    def build_query(self, subtype: int) -> str:
        return build_c3_query(subtype)

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        return ReadPlan(
            commands=(
                build_kjrh120l2_page_query(KJRH120L2_PAGE_CONFIG),
                build_kjrh120l2_page_query(KJRH120L2_PAGE_ENERGY),
            ),
            decode=lambda replies: decode_kjrh120l2_status(
                parse_kjrh120l2_page_reply(replies[0], KJRH120L2_PAGE_CONFIG),
                parse_optional_kjrh120l2_page_reply(
                    replies[1], KJRH120L2_PAGE_ENERGY
                ),
            ),
            description="kjrh120l2_status_pages_2010_2f12",
        )

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        return ReadPlan(
            commands=(build_kjrh120l2_page_query(KJRH120L2_PAGE_TELEMETRY),),
            decode=lambda replies: decode_kjrh120l2_sensors(
                parse_kjrh120l2_page_reply(replies[0], KJRH120L2_PAGE_TELEMETRY)
            ),
            description="kjrh120l2_sensors_page_2f10",
        )

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        # Page reads return an already-decoded status. Pushed 0x01 frames do
        # not reach this dialect (``accepts_status_push`` is False).
        return status

    def decode_sensors(self, sensors: ITSSensors, status: ITSStatus) -> ITSSensors:
        return sensors

    def describe_variant(self, status: ITSStatus | None) -> str:
        return "kjrh120l2"

    def sensors_placeholder(self, raw_0x02: bytes) -> bool | None:
        return None

    def observed_zone1(self, status: ITSStatus) -> bool:
        return False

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
        return apply_kjrh120l2_telemetry(status, sensors), sensors


    def counter_source_candidate(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSource | None:
        return None

    def counter_source_final(self, probe_outcomes: Mapping[int, ProbeOutcome]) -> bool:
        return False

    def climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        if sensors is None:
            return None
        return sensors.twout_temp if sensors.twout_temp is not None else sensors.twin_temp

    def climate_temp_bounds(
        self, status: ITSStatus | None, set_mode: int | None
    ) -> tuple[float, float]:
        return kjrh120l2_temp_bounds(status, set_mode)

    def is_kjrh120l_dual(self, status: ITSStatus | None, zone1_latched: bool) -> bool:
        return False

    def c3_basic(self, status: ITSStatus | None) -> C3BasicStatus | None:
        return None

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        # No DHW on the captured unit (page 0x2010 [30] = 0, DHW target unused).
        return None

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        # Read-only: no boost, silent mode, Zone 2, DHW or C3 opt-in entities.
        return EntityCapabilities()

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return kjrh120l2_climate_view(status)

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return NO_ZONE2_VIEW

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_kjrh120l2_write(command, ctx)
