"""KJR-86T3 table dialect (sn8 17186T3A, AQS Energie AQUAPURA variant, #126).

Real reply bodies captured from one unit; the ODU serial in table 1000 is
zeroed. Values were cross-checked against the official app at the same moment.
The write frames are the exact ones validated on that unit.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from custom_components.iletcomfort.api import ILetComfortClient, decode_its_status
from custom_components.iletcomfort.cloud import ApiError
from custom_components.iletcomfort.commands import (
    SetBoostCommand,
    SetDhwTargetCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetSilentModeCommand,
    SetTargetTemperatureCommand,
)
from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.protocols import (
    UNSUPPORTED,
    ViewContext,
    WriteContext,
    WriteRefused,
    async_run_write_plan,
    build_snapshot,
    get_adapter,
)
from custom_components.iletcomfort.protocols.kjr86t3 import (
    KJR86T3_FIRMWARE_END,
    KJR86T3_FIRMWARE_START,
    KJR86T3_MASK_START,
    build_kjr86t3_boost_write,
    build_kjr86t3_power_write,
    build_kjr86t3_settings_write,
    build_kjr86t3_table_query,
    build_kjr86t3_tlv_write,
    decode_kjr86t3_sensors,
    decode_kjr86t3_status,
    kjr86t3_table_matches,
    parse_kjr86t3_table_reply,
    redact_kjr86t3_frame,
)
from custom_components.iletcomfort.protocols.profile import (
    KJR86T3_SN8,
    ModelProfile,
    resolve_profile,
)

TABLE_500 = bytes.fromhex(
    "0001f4ffff83ff00ffffff15ff0140022600ffff01ffff00ff000032ffffffff"
    "ffffff00"
)
TABLE_900 = bytes.fromhex(
    "000384ffff83ff00ffffff150000000000ff000001ff0000000000ffffff023f"
    "2f0000000000000000000000ffffffffffffffff"
)
TABLE_1000 = bytes.fromhex(
    "0003e8ffff83ff00ffffff0fffff00000000ff01e0ffffffff00000000ffff00"
    "eaffffffff0000ffffffff00e400b100a700c1ffffffffffff7fff7fff7fffff"
    "ffffffffff0000ffffffffffff003200647fff00000000cff4ffffffffffffff"
    "ffffffffffffffffff0000028d0000028d00000000ffffffff00ffffff000000"
    "0000000000000000000000000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000000"
    "0000000000000000000000000056380000000000000000000000000000ffff00"
    "00"
)

# #130 (second unit, firmware V10). Table 1000 bytes 157..178 held the unit
# serial in ASCII; it is replaced here by a fake string of the same length.
ISSUE130_TABLE_1000 = bytes.fromhex(
    "0003e8ffff83ff00ffffff0fffff00000000ff01e0ffffffff00000000ffff00"
    "eeffffffff0000ffffffff01ae011d00ae008dffffffffffff7fff7fff7fffff"
    "ffffffffff0000ffffffffffff003200647fff000000005239ffffffffffffff"
    "ffffffffffffffffff000000ec000000e900000009ffffffff00ffffff000000"
    "0000000000000000000000000000000000000000000000000000000000544553"
    "5453455249414c30313233343536373839414200000000000000000000000000"
    "0000000000000000000000000056313000000000000000000000000000ffff00"
    "00"
)
ISSUE130_TABLE_500 = bytes.fromhex(
    "0001f4ffff83ff00ffffff15ff014001cc00ffff00ffff00ff000032ffffffff"
    "ffffff00"
)
FAKE_SERIAL = b"TESTSERIAL0123456789AB"

ADAPTER = get_adapter(KJR86T3_SN8)


def _frame(body: bytes) -> str:
    header = bytes([0xAA, 0x00, 0xC3, 0, 0, 0, 0, 0, 0, 0x03])
    return (header + body + b"\x00").hex()


def _client() -> ILetComfortClient:
    return ILetComfortClient(api_base="https://eu.dollin.net")


def _replies() -> dict[str, str]:
    return {
        build_kjr86t3_table_query(500): _frame(TABLE_500),
        build_kjr86t3_table_query(900): _frame(TABLE_900),
        build_kjr86t3_table_query(1000): _frame(TABLE_1000),
    }


def _state(settings: bytes = TABLE_500):
    status = decode_kjr86t3_status(settings, TABLE_1000)
    sensors = decode_kjr86t3_sensors(TABLE_1000, TABLE_900)
    return build_snapshot(ADAPTER, status, sensors, {0x01: settings})


# -- selection and reads --------------------------------------------------------


def test_sn8_selects_the_kjr86t3_dialect() -> None:
    assert resolve_profile(KJR86T3_SN8) is ModelProfile.KJR86T3
    assert ADAPTER.profile is ModelProfile.KJR86T3


def test_table_query_matches_hardware_validated_frame() -> None:
    # The device only answers the zero-padded 16-byte body; this exact frame
    # returned table 500 on hardware.
    assert (
        build_kjr86t3_table_query(500)
        == "aa1ac3000000000000030101f4000000000000000000000000002a"
    )


def test_table_match_rejects_echoed_request() -> None:
    echoed = bytes.fromhex(build_kjr86t3_table_query(500))[10:-1]
    assert not kjr86t3_table_matches(echoed, 500)
    assert kjr86t3_table_matches(TABLE_500, 500)
    assert not kjr86t3_table_matches(TABLE_500, 900)


def test_status_decode() -> None:
    status = decode_kjr86t3_status(TABLE_500, TABLE_1000)
    assert status.mode == 1
    assert status.t5s_def == 55.0
    assert status.set_temperature == 55
    assert status.total_kwh == 532.36
    # No fault field is mapped in the tables: unknown, not 0 (#319).
    assert status.error_code is None
    assert status.mute_valid is False
    # Not exposed by this controller: unknown rather than a fake 0/False.
    assert status.comp_running is None
    # No IBH signal is mapped from these tables (#130): unknown, not False.
    assert status.ibh_running is None
    assert status.comp_frq is None


def test_ibh_running_is_unknown_in_published_state() -> None:
    # #130: "IBH Running" showed "Not running" on a KJR-86T3 unit.
    assert _state().ibh_running is None


def test_error_is_unknown_in_published_state() -> None:
    # #319: no fault field is mapped, so "Error" must not show OK.
    state = _state()
    assert state.error_code is None
    assert state.has_error is None


def test_status_decode_power_off_and_silence() -> None:
    body = bytearray(TABLE_500)
    body[13] = 0x00
    body[17] = 0x01
    status = decode_kjr86t3_status(body, TABLE_1000)
    assert status.mode == 0
    assert status.mode_name == "Off"
    assert status.mute_valid is True


def test_zero_energy_counter_stays_unknown() -> None:
    params = bytearray(TABLE_1000)
    params[85:89] = b"\x00\x00\x00\x00"
    assert decode_kjr86t3_status(TABLE_500, params).total_kwh is None


def test_sensors_decode() -> None:
    sensors = decode_kjr86t3_sensors(TABLE_1000, TABLE_900)
    assert sensors.th_temp == 57.5  # DHW tank, routed to the tank sensor
    assert sensors.t4_temp == 19.3
    assert sensors.t3_temp == 16.7
    assert sensors.tp_temp == 22.8
    assert sensors.odu_voltage == 234
    assert sensors.twin_temp is None
    assert sensors.tf_temp is None


def test_issue130_second_unit_matches_the_app() -> None:
    """#130 values agree with the app at the same moment (16:58 vs 17:03)."""
    status = decode_kjr86t3_status(ISSUE130_TABLE_500, ISSUE130_TABLE_1000)
    assert status.t5s_def == 46.0  # app: set temp 46 °C
    assert status.total_kwh == 210.49  # app: total 210.49 kWh
    sensors = decode_kjr86t3_sensors(ISSUE130_TABLE_1000, TABLE_900)
    assert sensors.t4_temp == 14.1  # app: ambient 14 °C
    assert sensors.tp_temp == 43.0
    assert sensors.t3_temp == 17.4
    assert sensors.odu_voltage == 238


def test_table_1000_serial_is_not_kept() -> None:
    """The unit serial in table 1000 never reaches raw_body (diagnostics, #130)."""
    assert FAKE_SERIAL in ISSUE130_TABLE_1000
    sensors = decode_kjr86t3_sensors(ISSUE130_TABLE_1000, TABLE_900)
    raw = bytes(sensors.raw_body)
    assert len(raw) == len(ISSUE130_TABLE_1000)
    assert FAKE_SERIAL not in raw
    # Everything before the string area is kept (all decoded fields are there).
    assert raw[:KJR86T3_MASK_START] == ISSUE130_TABLE_1000[:KJR86T3_MASK_START]
    # Only the firmware string is kept in the string area.
    assert raw[KJR86T3_FIRMWARE_START:KJR86T3_FIRMWARE_END].rstrip(b"\0") == b"V10"
    rest = raw[KJR86T3_MASK_START:KJR86T3_FIRMWARE_START] + raw[KJR86T3_FIRMWARE_END:]
    assert rest == bytes(len(rest))


def test_short_table_1000_is_masked_without_error() -> None:
    short = ISSUE130_TABLE_1000[:170]
    raw = bytes(decode_kjr86t3_sensors(short, TABLE_900).raw_body)
    assert len(raw) == 170
    assert FAKE_SERIAL[:10] not in raw


def _table_frame(body: bytes) -> bytes:
    frame = bytes([0xAA, (len(body) + 10) & 0xFF, 0xC3, 0, 0, 0, 0, 0, 0, 0x03])
    frame += body
    return frame + bytes([(~sum(frame[1:]) + 1) & 0xFF])


def test_redact_frame_masks_only_table_1000_replies() -> None:
    frame = _table_frame(ISSUE130_TABLE_1000)
    redacted = redact_kjr86t3_frame(frame)
    assert FAKE_SERIAL in frame
    assert FAKE_SERIAL not in redacted
    assert len(redacted) == len(frame)
    assert b"V10" in redacted
    other = _table_frame(TABLE_900)
    assert redact_kjr86t3_frame(other) is other
    assert redact_kjr86t3_frame(b"\xaa\x0b") == b"\xaa\x0b"


def test_table_mismatch_error_does_not_contain_the_reply() -> None:
    """A table 1000 reply for another query must not put the serial in the log."""
    response_hex = _table_frame(ISSUE130_TABLE_1000).hex()
    with pytest.raises(ApiError) as err:
        parse_kjr86t3_table_reply(response_hex, 900)
    message = str(err.value)
    assert FAKE_SERIAL.hex() not in message
    assert response_hex not in message
    assert "225 body bytes, starting 00,03,e8" in message


async def test_client_queries_route_to_table_reads() -> None:
    from unittest.mock import AsyncMock

    client = _client()
    replies = _replies()
    adapter = get_adapter(KJR86T3_SN8)
    with patch.object(
        client,
        "async_send_hex_command",
        new_callable=AsyncMock,
        side_effect=lambda _code, cmd: replies[cmd],
    ) as send:
        status = await client.async_query_status("APPL1", adapter.plan_status_read())
        sensors = await client.async_query_sensors("APPL1", adapter.plan_sensors_read())
    assert status.t5s_def == 55.0
    assert sensors.th_temp == 57.5
    sent = [call.args[1] for call in send.call_args_list]
    assert sent == [
        build_kjr86t3_table_query(500),
        build_kjr86t3_table_query(1000),
        build_kjr86t3_table_query(1000),
        build_kjr86t3_table_query(900),
    ]


async def test_echoed_table_query_raises() -> None:
    from unittest.mock import AsyncMock

    client = _client()
    with patch.object(
        client,
        "async_send_hex_command",
        new_callable=AsyncMock,
        side_effect=lambda _code, cmd: cmd,
    ), pytest.raises(ApiError):
        await client.async_query_status("APPL1", get_adapter(KJR86T3_SN8).plan_status_read())


# -- projections ------------------------------------------------------------------


def test_snapshot_projects_tank_setpoint_and_silence() -> None:
    state = _state()
    assert state.climate_current_temperature == 57.5
    assert state.dhw_tank_temp == 57.5
    assert state.active_setpoint == 55.0
    assert state.silent_level == 0
    assert state.boost_enabled is False

    silent = bytearray(TABLE_500)
    silent[17] = 0x01
    assert _state(bytes(silent)).silent_level == 1

    disparo = bytearray(TABLE_500)
    disparo[14] = 0x80
    assert _state(bytes(disparo)).boost_enabled is True

    both = bytearray(TABLE_500)
    both[14] = 0x80
    both[17] = 0x01
    both_state = _state(bytes(both))
    assert both_state.boost_enabled is True
    assert both_state.silent_level == 1


def test_climate_view_supports_power_and_dhw_setpoint() -> None:
    view = ADAPTER.climate_view(_state().status, ViewContext())
    assert view.hvac_mode == "heat"
    assert view.hvac_modes == ("off", "heat")
    assert view.target_temperature == 55.0
    assert (view.min_temp, view.max_temp) == (38.0, 70.0)
    assert view.supports_target_temperature is True
    assert view.supports_turn_on_off is True


def test_entity_capabilities_expose_boost_and_silent() -> None:
    caps = ADAPTER.entity_capabilities(_state().status, ViewContext())
    assert caps.mute.exists and caps.mute.writable
    assert caps.boost.exists and caps.boost.writable
    assert caps.dhw_water_heater == UNSUPPORTED


# -- writes -----------------------------------------------------------------------


def test_settings_write_matches_hardware_frames() -> None:
    # These exact frames moved the setpoint 55 -> 54 -> 55 C on the device.
    assert build_kjr86t3_settings_write(setpoint=55) == (
        "aa2ec3000000000000020001f4ffff83ff00ffffff0226"
        "ffffffffffffffffffffffffffffffffffffffffffffff8a"
    )
    frame = bytes.fromhex(build_kjr86t3_settings_write(setpoint=54, silence=False))
    body = frame[10:-1]
    assert len(body) == 36
    assert body[11:14] == bytes([0x02, 0x1C, 0x00])  # setpoint 54.0, silence off
    assert sum(frame[1:]) & 0xFF == 0


def test_settings_write_rejects_out_of_range() -> None:
    with pytest.raises(ValueError):
        build_kjr86t3_settings_write(setpoint=75)
    with pytest.raises(ValueError):
        build_kjr86t3_settings_write()


def test_tlv_writes_match_mitmproxy_captures() -> None:
    # Exact app frames captured on an Aquapura Split Green 17186T3A (jgvsaramago).
    assert (
        build_kjr86t3_power_write(True)
        == "aa18c3000000000000020001f4ffffffff01ffff000b010126"
    )
    assert (
        build_kjr86t3_power_write(False)
        == "aa18c3000000000000020001f4ffffffff01ffff000b010027"
    )
    assert (
        build_kjr86t3_boost_write(True)
        == "aa18c3000000000000020001f4ffffffff01ffff000c0180a6"
    )
    assert (
        build_kjr86t3_boost_write(False)
        == "aa18c3000000000000020001f4ffffffff01ffff000c0140e6"
    )
    with pytest.raises(ValueError):
        build_kjr86t3_tlv_write(500, 0x0B, b"")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (SetPowerCommand(True), build_kjr86t3_power_write(True)),
        (SetPowerCommand(False), build_kjr86t3_power_write(False)),
        (SetHvacModeCommand("heat"), build_kjr86t3_power_write(True)),
        (SetHvacModeCommand("off"), build_kjr86t3_power_write(False)),
        (SetBoostCommand(True), build_kjr86t3_boost_write(True)),
        (SetBoostCommand(False), build_kjr86t3_boost_write(False)),
        (SetTargetTemperatureCommand(54), build_kjr86t3_settings_write(setpoint=54)),
        (SetDhwTargetCommand(54.4), build_kjr86t3_settings_write(setpoint=54)),
        # Clamped to the table-100 range the climate entity shows.
        (SetTargetTemperatureCommand(80), build_kjr86t3_settings_write(setpoint=70)),
        (SetSilentModeCommand(level=1), build_kjr86t3_settings_write(silence=True)),
        (SetSilentModeCommand(level=0), build_kjr86t3_settings_write(silence=False)),
        (SetSilentModeCommand(enabled=True), build_kjr86t3_settings_write(silence=True)),
    ],
)
def test_plan_write(command, expected) -> None:
    plan = ADAPTER.plan_write(command, WriteContext(status=_state().status))
    assert plan.command == expected


@pytest.mark.parametrize(
    "command",
    [
        SetHvacModeCommand("cool"),
        SetHvacModeCommand("fan_only"),
        SetSilentModeCommand(level=2),
    ],
)
def test_unvalidated_writes_are_refused(command) -> None:
    with pytest.raises(WriteRefused):
        ADAPTER.plan_write(command, WriteContext(status=_state().status))


async def test_write_accepts_table_reply_and_rejects_echo() -> None:
    async def _return_table_500(_cmd: str) -> str:
        return _frame(TABLE_500)

    async def _echo(cmd: str) -> str:
        return cmd

    async def _comma_echo(cmd: str) -> str:
        return ",".join(f"{b:02x}" for b in bytes.fromhex(cmd))

    async def _return_table_900(_cmd: str) -> str:
        return _frame(TABLE_900)

    plan = ADAPTER.plan_write(SetTargetTemperatureCommand(54), WriteContext())
    result = await async_run_write_plan(plan, _return_table_500)
    assert result["sent"] == build_kjr86t3_settings_write(setpoint=54)

    with pytest.raises(ApiError, match="echoed"):
        await async_run_write_plan(plan, _echo)

    # Comma-separated echo from the Dollin cloud must also be rejected.
    with pytest.raises(ApiError, match="echoed"):
        await async_run_write_plan(plan, _comma_echo)

    # Non-table-500 reply is also rejected.
    with pytest.raises(ApiError, match="table 500"):
        await async_run_write_plan(plan, _return_table_900)

    # TLV writes (power / boost) accept updated table-500 replies and reject echoes.
    tlv_plan = ADAPTER.plan_write(SetPowerCommand(True), WriteContext())
    tlv_result = await async_run_write_plan(tlv_plan, _return_table_500)
    assert tlv_result["sent"] == build_kjr86t3_power_write(True)
    with pytest.raises(ApiError, match="echoed"):
        await async_run_write_plan(tlv_plan, _echo)


# -- push ------------------------------------------------------------------------


def test_status_push_keeps_the_table_state() -> None:
    """A 0x01 push must not replace the table 500/1000 status (#308).

    The frame is a full-length STANDARD 0x01 body with the IBH and compressor
    bits set (status byte 13). Decoded with the STANDARD layout, it would
    publish fields that this controller does not have.
    """
    assert ADAPTER.accepts_status_push is False
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=KJR86T3_SN8
    )
    cached = _state()
    frame = bytearray(60)
    frame[0] = 0x01
    frame[14] = 0xFF  # status byte 13 (body[0] is the subtype)
    pushed = decode_its_status(frame)
    assert pushed.ibh_running is True  # what would leak without the gate

    polled_at = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    sm.on_poll_complete(
        sn8=KJR86T3_SN8,
        status=cached.status,
        sensors=cached.sensors,
        raw_frames=dict(cached.raw_frames),
        status_received_at=polled_at,
    )

    transition, decoded = sm.on_push_status(
        pushed,
        sn8=KJR86T3_SN8,
        now=1.0,
        cached_state=cached,
        received_at=polled_at + timedelta(minutes=5),
    )
    assert transition.publish_state is False
    assert transition.state is None
    assert decoded is cached.status

    # The ignored push does not change the status receive time.
    after = sm.on_poll_complete(
        sn8=KJR86T3_SN8,
        status=cached.status,
        sensors=cached.sensors,
        raw_frames=dict(cached.raw_frames),
    )
    assert after.state is not None
    assert after.state.status_received_at == polled_at
    assert after.state.status_source == "poll"
