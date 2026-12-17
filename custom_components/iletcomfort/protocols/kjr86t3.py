"""KJR-86T3 table dialect (sn8 17186T3A, AQS Energie AQUAPURA variant, #126).

This wired controller ignores every standard C3 query: the cloud echoes the
command back (the 1-byte ``aa,0b,c3,...,01,2e`` stub of #126). It answers
"table" queries instead: message type 0x03 with a 16-byte body
``01 <table u16 BE>`` zero-padded. The official app reads tables
0/100/200/400/500/600/610/700/800/810/900/1000 through ``luaQuery({"u16_table": N})``
(where table 700 is ``error_info`` and 800/810 are ``energy_analysis``).

Reply body (frame[10:-1]): ``[0]=00``, ``[1..2]`` table, ``[5]`` series
(0x83), ``[11]`` period, then the table data. u16 values are big-endian and
signed; temperatures are x10; ``0x7fff``/``0xffff`` mark an unused field. The
offsets below were matched against the app's own decoded ``luaQuery`` JSON
captured at the same moment, on one unit.

Writes (validated on that unit for table 500: DHW setpoint 55 -> 54 -> 55 °C
and silent mode on/off): message type 0x02, body
``00 <table u16 BE> ff ff 83 ff 00`` + data. A field read at reply body[k] is
written at body[k - 4] (the write header has no ``ff ff ff <period>`` block),
0xff leaves a byte unchanged, and the body keeps the table's length (a 35-byte
table-500 write is echoed). The device answers with the updated table; an echo
of the command means it was rejected.

Single-field TLV writes on table 500 (``00 01 f4 ff ff ff ff 01 ff ff 00
<field_id> <len> <value...>``) were captured via mitmproxy from the official
app on an Aquapura Split Green ``17186T3A`` unit (``jgvsaramago/ha-iletcomfort``)
for power ON/OFF (field ``0x0b``) and operating mode Eco/Disparo-Boost (field
``0x0c``: ``0x40`` Eco / ``0x80`` Disparo). Both return the updated table-500
frame, so ``verify_kjr86t3_write`` validates them identically. Smart-Grid-ready
stays app-only.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping

from ..commands import (
    HeatPumpCommand,
    SetBoostCommand,
    SetDhwTargetCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetSilentModeCommand,
    SetTargetTemperatureCommand,
)
from .base import BaseProtocolAdapter, DialectStateView
from .codecs import (
    DEVICE_TYPE_C3,
    build_c3_frame,
    parse_addressed_reply,
    verify_addressed_write,
)
from .its import ITSSensors, ITSStatus
from .profile import ModelProfile
from .read import ReadPlan
from .views import (
    HEAT_OFF_MODES,
    LEGACY_BOOST_MUTE,
    ClimateView,
    EntityCapabilities,
    ViewContext,
    legacy_climate_view,
)
from .write import WriteContext, WritePlan, WriteRefused

KJR86T3_TABLE_LIMITS = 100
KJR86T3_TABLE_SETTINGS = 500
KJR86T3_TABLE_ERROR_INFO = 700
KJR86T3_TABLE_ICONS = 900
KJR86T3_TABLE_PARAMS = 1000
KJR86T3_QUERY_BODY_LEN = 16

KJR86T3_POWER_INDEX = 13  # table 500, u8s_power_on
KJR86T3_MODE_INDEX = 14  # table 500, u8s_mode (0x40 = Eco)
KJR86T3_SETPOINT_INDEX = 15  # table 500, u16s_t5s (x10)
KJR86T3_SILENCE_INDEX = 17  # table 500, u8s_silence_active
KJR86T3_SMART_GRID_INDEX = 20  # table 500, u8s_smart_grid_active ("SG ready")
KJR86T3_TANK_TEMP_INDEX = 30  # table 900, u16_icons_temp (x10)
KJR86T3_VOLTAGE_INDEX = 31  # table 1000, u16_parm_voltage
KJR86T3_TP_INDEX = 43  # table 1000, u16_parm_tp (x10)
KJR86T3_TH_INDEX = 45  # table 1000, u16_parm_th (x10)
KJR86T3_T3_INDEX = 47  # table 1000, u16_parm_t3 (x10)
KJR86T3_T4_INDEX = 49  # table 1000, u16_parm_t4 (x10)
KJR86T3_ENERGY_INDEX = 85  # table 1000, u32_parm_ap (x100, kWh)
# Table 1000 from byte 125 is a zero-padded string area. On the #130 unit it
# held the unit serial in ASCII (bytes 157..178); the #126 unit had zeros.
# Only the firmware string ("V8"/"V10", bytes 205..212) is kept; every other
# byte from 125 to the end is masked, because another firmware can put an
# identifier elsewhere in that area. No decoded field is at or after byte 125.
# The mask is applied before the frame is stored, and to the frame text in the
# read error and the MQTT debug log, so the serial never reaches diagnostics
# (raw_body, temperature scan) or logs.
KJR86T3_MASK_START = 125
KJR86T3_FIRMWARE_START = 205
KJR86T3_FIRMWARE_END = 213
# DHW setpoint range reported by table 100 (u16_t5s_min / u16_t5s_max).
KJR86T3_TEMP_MIN = 38
KJR86T3_TEMP_MAX = 70

KJR86T3_WRITE_SHIFT = 4
KJR86T3_WRITE_HEADER = (0xFF, 0xFF, 0x83, 0xFF, 0x00)
KJR86T3_TLV_HEADER = (0xFF, 0xFF, 0xFF, 0xFF, 0x01, 0xFF, 0xFF, 0x00)
KJR86T3_FIELD_POWER = 0x0B  # table 500: 0x01 On / 0x00 Off
KJR86T3_FIELD_MODE = 0x0C  # table 500: 0x40 Eco / 0x80 Disparo (Boost)
KJR86T3_MODE_ECO = 0x40
KJR86T3_MODE_DISPARO = 0x80
KJR86T3_TABLE_SETTINGS_LEN = 36
KJR86T3_WRITABLE_SETTINGS = frozenset(
    {KJR86T3_SETPOINT_INDEX, KJR86T3_SETPOINT_INDEX + 1, KJR86T3_SILENCE_INDEX}
)

KJR86T3_UNSUPPORTED_WRITE = (
    "Only power, DHW setpoint, boost (Eco/Disparo) and silent mode are "
    "supported on the KJR-86T3"
)
KJR86T3_NO_LEVEL_2 = "The KJR-86T3 has a single silent level"

_INVALID_U16 = (0x7FFF, 0xFFFF)


def build_kjr86t3_table_query(table: int) -> str:
    """Return the read-only table query frame for ``table``."""
    body = [0x01, (table >> 8) & 0xFF, table & 0xFF]
    body += [0x00] * (KJR86T3_QUERY_BODY_LEN - len(body))
    return build_c3_frame(0x03, bytes(body))


def build_kjr86t3_write(
    table: int, fields: Mapping[int, int], body_len: int = KJR86T3_TABLE_SETTINGS_LEN
) -> str:
    """Return a sparse write frame setting ``fields`` (reply index -> byte)."""
    body = [0x00, (table >> 8) & 0xFF, table & 0xFF, *KJR86T3_WRITE_HEADER]
    body += [0xFF] * (body_len - len(body))
    for index, value in fields.items():
        pos = index - KJR86T3_WRITE_SHIFT
        if not len(KJR86T3_WRITE_HEADER) + 3 <= pos < body_len:
            raise ValueError(f"table {table} index {index} is not writable")
        body[pos] = value & 0xFF
    return build_c3_frame(0x02, bytes(body))


def build_kjr86t3_tlv_write(table: int, field_id: int, value: bytes) -> str:
    """Return a single-field TLV write frame for ``table`` and ``field_id``."""
    if not value or len(value) > 0xFF:
        raise ValueError(f"TLV value length must be 1..255, got {len(value)}")
    body = bytes([
        0x00,
        (table >> 8) & 0xFF,
        table & 0xFF,
        *KJR86T3_TLV_HEADER,
        field_id & 0xFF,
        len(value) & 0xFF,
        *value,
    ])
    return build_c3_frame(0x02, body)


def build_kjr86t3_power_write(power_on: bool) -> str:
    """Return the table-500 TLV write for power ON/OFF (field 0x0b)."""
    return build_kjr86t3_tlv_write(
        KJR86T3_TABLE_SETTINGS,
        KJR86T3_FIELD_POWER,
        bytes([0x01 if power_on else 0x00]),
    )


def build_kjr86t3_boost_write(enabled: bool) -> str:
    """Return the table-500 TLV write for Eco (0x40) / Disparo-Boost (0x80)."""
    marker = KJR86T3_MODE_DISPARO if enabled else KJR86T3_MODE_ECO
    return build_kjr86t3_tlv_write(
        KJR86T3_TABLE_SETTINGS,
        KJR86T3_FIELD_MODE,
        bytes([marker]),
    )


def build_kjr86t3_settings_write(
    *, setpoint: int | None = None, silence: bool | None = None
) -> str:
    """Return the table-500 write for a DHW setpoint and/or silent mode."""
    fields: dict[int, int] = {}
    if setpoint is not None:
        if not KJR86T3_TEMP_MIN <= setpoint <= KJR86T3_TEMP_MAX:
            raise ValueError(
                f"Temperature {setpoint}C out of range "
                f"(allowed: {KJR86T3_TEMP_MIN}-{KJR86T3_TEMP_MAX}C)"
            )
        raw = setpoint * 10
        fields[KJR86T3_SETPOINT_INDEX] = raw >> 8
        fields[KJR86T3_SETPOINT_INDEX + 1] = raw & 0xFF
    if silence is not None:
        fields[KJR86T3_SILENCE_INDEX] = 1 if silence else 0
    if not fields:
        raise ValueError("nothing to write")
    if not set(fields) <= KJR86T3_WRITABLE_SETTINGS:
        raise ValueError("KJR-86T3 write outside the validated fields")
    return build_kjr86t3_write(KJR86T3_TABLE_SETTINGS, fields)


def kjr86t3_table_matches(body: bytearray | bytes, table: int) -> bool:
    """Return whether ``body`` is a real reply for ``table`` (not an echo).

    An echoed query starts with 0x01 and an echoed write is the command itself;
    a device reply starts with ``00 <table>`` and carries the table data.
    """
    return (
        len(body) > 12
        and body[0] == 0x00
        and body[1] == (table >> 8) & 0xFF
        and body[2] == table & 0xFF
    )


def verify_kjr86t3_write(command_hex: str, response_hex: str) -> None:
    """Raise ``ApiError`` when the device echoed a write or returned no table-500 reply."""
    verify_addressed_write(
        command_hex,
        response_hex,
        KJR86T3_TABLE_SETTINGS,
        kjr86t3_table_matches,
        dialect_name="KJR-86T3",
        expected_desc="table 500",
    )


def _u16(body: bytearray | bytes, index: int) -> int | None:
    if len(body) < index + 2:
        return None
    raw = (body[index] << 8) | body[index + 1]
    if raw in _INVALID_U16:
        return None
    return raw - 0x10000 if raw & 0x8000 else raw


def _temp(body: bytearray | bytes, index: int) -> float | None:
    raw = _u16(body, index)
    return None if raw is None else raw / 10


def decode_kjr86t3_status(
    settings: bytearray | bytes, params: bytearray | bytes
) -> ITSStatus:
    """Decode KJR-86T3 tables 500 (settings) and 1000 (parameters)."""
    status = ITSStatus()
    status.raw_body = bytes(settings)
    # No table field is mapped to a fault code: unknown, not 0 (#319).
    status.error_code = None
    # No compressor signal has been mapped from these tables: unknown, not off.
    status.comp_running = None
    # No IBH signal is mapped from these tables either: unknown, not False (#130).
    status.ibh_running = None

    # Status mode 1 ("Heat") projects to HVAC heat, so a powered DHW unit reads
    # on; the controller's own mode byte (0x40 = Eco) is not a C3 mode.
    if len(settings) > KJR86T3_POWER_INDEX:
        power_on = settings[KJR86T3_POWER_INDEX] != 0
        status.mode = 1 if power_on else 0
        status.mode_name = "Heat" if power_on else "Off"

    setpoint = _temp(settings, KJR86T3_SETPOINT_INDEX)
    if setpoint is not None:
        status.t5s_def = setpoint
        status.set_temperature = int(setpoint)

    if len(settings) > KJR86T3_SILENCE_INDEX:
        status.mute_valid = settings[KJR86T3_SILENCE_INDEX] == 1

    if len(params) >= KJR86T3_ENERGY_INDEX + 4:
        raw = int.from_bytes(
            params[KJR86T3_ENERGY_INDEX:KJR86T3_ENERGY_INDEX + 4], "big"
        )
        # 0 and 0xFFFFFFFF are never a real meter reading (a 0 would be a
        # statistics reset in HA); keep the counter unknown instead.
        if raw not in (0, 0xFFFFFFFF):
            status.total_kwh = round(raw / 100, 2)

    return status


def mask_kjr86t3_serial(params: bytearray | bytes) -> bytes:
    """Return table 1000 with its string area set to zero, firmware kept (#130)."""
    masked = bytearray(params)
    for index in range(KJR86T3_MASK_START, len(masked)):
        if not KJR86T3_FIRMWARE_START <= index < KJR86T3_FIRMWARE_END:
            masked[index] = 0
    return bytes(masked)


def redact_kjr86t3_frame(frame: bytes) -> bytes:
    """Return ``frame`` with the table 1000 serial masked, for logs (#130).

    A frame that is not a C3 table 1000 reply is returned unchanged. The
    checksum byte is not recalculated: the result is only for log text.
    """
    if len(frame) < 12 or frame[0] != 0xAA or frame[2] != DEVICE_TYPE_C3:
        return frame
    body = frame[10:-1]
    if not kjr86t3_table_matches(body, KJR86T3_TABLE_PARAMS):
        return frame
    return frame[:10] + mask_kjr86t3_serial(body) + frame[-1:]


def decode_kjr86t3_sensors(
    params: bytearray | bytes, icons: bytearray | bytes
) -> ITSSensors:
    """Decode KJR-86T3 tables 1000 (parameters) and 900 (display icons).

    The DHW tank temperature (the value the app shows) is routed to
    ``th_temp``, the field the "DHW Tank Temperature" sensor reads. The
    controller's own Th probe is a different sensor and is not reused there.
    """
    sensors = ITSSensors()
    sensors.raw_body = mask_kjr86t3_serial(params)
    sensors.th_temp = _temp(icons, KJR86T3_TANK_TEMP_INDEX)
    sensors.tp_temp = _temp(params, KJR86T3_TP_INDEX)
    sensors.t3_temp = _temp(params, KJR86T3_T3_INDEX)
    sensors.t4_temp = _temp(params, KJR86T3_T4_INDEX)
    sensors.odu_voltage = _u16(params, KJR86T3_VOLTAGE_INDEX)
    sensors.tf_temp = None
    sensors.odu_current = None
    return sensors


def parse_kjr86t3_table_reply(response_hex: str, table: int) -> bytes:
    """Parse and validate a single KJR-86T3 table reply hex frame."""
    return parse_addressed_reply(
        response_hex, table, kjr86t3_table_matches, kind="Table"
    )


def kjr86t3_climate_view(status: ITSStatus | None) -> ClimateView:
    """DHW climate card: Heat/Off power and tank target temperature."""
    return legacy_climate_view(
        status,
        lambda _set_mode: (float(KJR86T3_TEMP_MIN), float(KJR86T3_TEMP_MAX)),
        hvac_modes=HEAT_OFF_MODES,
    )


def plan_kjr86t3_write(command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
    """Plan a KJR-86T3 table-500 write (power, setpoint, boost, or silent mode)."""
    if isinstance(command, SetPowerCommand):
        return WritePlan.static(
            build_kjr86t3_power_write(command.on),
            f"kjr86t3 power={command.on}",
            verify=verify_kjr86t3_write,
        )
    if isinstance(command, SetHvacModeCommand):
        if command.mode not in ("off", "heat"):
            raise WriteRefused(KJR86T3_UNSUPPORTED_WRITE)
        power_on = command.mode == "heat"
        return WritePlan.static(
            build_kjr86t3_power_write(power_on),
            f"kjr86t3 hvac_mode={command.mode}",
            verify=verify_kjr86t3_write,
        )
    if isinstance(command, SetBoostCommand):
        return WritePlan.static(
            build_kjr86t3_boost_write(command.enabled),
            f"kjr86t3 boost={command.enabled}",
            verify=verify_kjr86t3_write,
        )
    if isinstance(command, (SetTargetTemperatureCommand, SetDhwTargetCommand)):
        temp = int(round(kjr86t3_climate_view(ctx.status).clamp(command.temperature)))
        return WritePlan.static(
            build_kjr86t3_settings_write(setpoint=temp),
            f"kjr86t3 dhw_target={temp}",
            verify=verify_kjr86t3_write,
        )
    if isinstance(command, SetSilentModeCommand):
        if command.level == 2:
            raise WriteRefused(KJR86T3_NO_LEVEL_2)
        on = bool(command.level) if command.level is not None else bool(command.enabled)
        return WritePlan.static(
            build_kjr86t3_settings_write(silence=on),
            f"kjr86t3 silence={on}",
            verify=verify_kjr86t3_write,
        )
    raise WriteRefused(KJR86T3_UNSUPPORTED_WRITE)


def _classify_kjr86t3_table_reply(body: bytes, table: int) -> str:
    """Classify a KJR-86T3 table-probe reply body as answered, echo, or other."""
    if len(body) >= 3 and int.from_bytes(body[1:3], "big") == table:
        if body[0] == 0x00:
            return "answered"
        if body[0] == 0x01:
            return "echo"
    return "other"


class Kjr86t3Adapter(BaseProtocolAdapter):
    """Dialect adapter for the KJR-86T3 table-based controller (#126)."""

    profile = ModelProfile.KJR86T3
    # No standard 0x01 push has been seen from this controller.
    periodic_status_push = False
    # A pushed 0x01 frame does not use the table layout: the acquisition
    # state machine keeps the polled table status (#308).
    accepts_status_push = False

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        return ReadPlan(
            commands=(
                build_kjr86t3_table_query(KJR86T3_TABLE_SETTINGS),
                build_kjr86t3_table_query(KJR86T3_TABLE_PARAMS),
            ),
            decode=lambda replies: decode_kjr86t3_status(
                parse_kjr86t3_table_reply(replies[0], KJR86T3_TABLE_SETTINGS),
                parse_kjr86t3_table_reply(replies[1], KJR86T3_TABLE_PARAMS),
            ),
            description="kjr86t3_status_tables_500_1000",
        )

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        return ReadPlan(
            commands=(
                build_kjr86t3_table_query(KJR86T3_TABLE_PARAMS),
                build_kjr86t3_table_query(KJR86T3_TABLE_ICONS),
            ),
            decode=lambda replies: decode_kjr86t3_sensors(
                parse_kjr86t3_table_reply(replies[0], KJR86T3_TABLE_PARAMS),
                parse_kjr86t3_table_reply(replies[1], KJR86T3_TABLE_ICONS),
            ),
            description="kjr86t3_sensors_tables_1000_900",
        )

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        # Table reads return an already-decoded status. A 0x01 push does not
        # get here, because ``accepts_status_push`` is False (#308).
        return status

    def decode_sensors(self, sensors: ITSSensors, status: ITSStatus) -> ITSSensors:
        # Silent mode lives in table 500 (status); expose it through the
        # legacy ctrl_flag pair the Silent Mode select reads (Level 1 only).
        silent = status is not None and status.mute_valid
        return dataclasses.replace(sensors, ctrl_flag=1 if silent else 0, mute_level=0)

    def describe_variant(self, status: ITSStatus | None) -> str:
        return "kjr86t3"

    def redact_frame(self, frame: bytes) -> bytes:
        return redact_kjr86t3_frame(frame)

    def _climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        return sensors.th_temp if sensors is not None else None

    def _dhw_target_temp(self, status: ITSStatus) -> float | None:
        return status.t5s_def

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        # Boost (Eco/Disparo) and Silent mode are written through table 500.
        return EntityCapabilities(boost=LEGACY_BOOST_MUTE, mute=LEGACY_BOOST_MUTE)

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        base = super().project_state(status, sensors)
        boost = (
            len(status.raw_body) > KJR86T3_MODE_INDEX
            and status.raw_body[KJR86T3_MODE_INDEX] == KJR86T3_MODE_DISPARO
        )
        return dataclasses.replace(base, boost_enabled=boost)

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        return kjr86t3_climate_view(status)

    def diagnostic_table_probes(
        self,
    ) -> tuple[tuple[str, str, Callable[[bytes], str]], ...]:
        # Table 700 (error_info) carries fault codes in the 17186T3A Weex bundle (#330).
        return (
            (
                f"table_{KJR86T3_TABLE_ERROR_INFO}",
                build_kjr86t3_table_query(KJR86T3_TABLE_ERROR_INFO),
                lambda body: _classify_kjr86t3_table_reply(
                    body, KJR86T3_TABLE_ERROR_INFO
                ),
            ),
        )

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        return plan_kjr86t3_write(command, ctx)
