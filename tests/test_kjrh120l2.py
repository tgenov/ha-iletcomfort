"""KJRH-120L2 page dialect (sn8 17100007, Kaisai KHC-12RY3-B, #272).

Real reply frames captured on one unit through the iLetComfort (Dollin) cloud
on 2026-11-30 16:23 UTC with the compressor running, plus an older page-0x2010
frame (2026-11-29) with Zone 1 heating off. The values were compared with
controller photos taken at a different time (not a paired capture).

The paired-capture section at the end pins two records of a 2026-12-01 log with
controller photos taken in the same seconds.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.iletcomfort.api import (
    ILetComfortClient,
    ITSSensors,
    decode_its_sensors,
    decode_its_status,
)
from custom_components.iletcomfort.cloud import ApiError
from custom_components.iletcomfort.commands import (
    SetBoostCommand,
    SetDhwPowerCommand,
    SetDhwTargetCommand,
    SetEcoModeCommand,
    SetFastDhwCommand,
    SetHvacModeCommand,
    SetPowerCommand,
    SetSilentModeCommand,
    SetTargetTemperatureCommand,
    SetZoneCurveCommand,
    SetZonePowerCommand,
    SetZoneRunModeCommand,
    SetZoneTargetCommand,
)
from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.protocols import (
    UNSUPPORTED,
    ViewContext,
    WriteContext,
    WriteRefused,
    build_snapshot,
    flatten_status,
    get_adapter,
)
from custom_components.iletcomfort.protocols.codecs import extract_c3_body, parse_hex_response
from custom_components.iletcomfort.protocols.kjrh120l2 import (
    KJRH120L2_PAGE_CONFIG,
    KJRH120L2_PAGE_ENERGY,
    KJRH120L2_PAGE_TELEMETRY,
    KJRH120L2_RUN_MODE_SWITCH_REFUSED,
    KJRH120L2_UNSUPPORTED_WRITE,
    build_kjrh120l2_page_query,
    build_kjrh120l2_zone1_power_write,
    build_kjrh120l2_zone1_target_write,
    decode_kjrh120l2_sensors,
    decode_kjrh120l2_status,
    kjrh120l2_page_matches,
    kjrh120l2_status,
    parse_kjrh120l2_page_reply,
    verify_kjrh120l2_write,
)
from custom_components.iletcomfort.protocols.profile import (
    KJRH120L2_SN8,
    ModelProfile,
    resolve_profile,
)

PAGE_2010_HEATING = (
    "aa,7c,c3,00,00,00,00,00,00,03,00,20,10,ff,1c,ff,ff,00,ff,ff,01,ff,ff,03,02,"
    "8a,7f,ff,00,f0,7f,ff,00,ff,00,00,00,00,01,00,00,00,00,00,00,00,01,00,00,00,"
    "01,01,02,02,8a,01,5e,00,fa,00,32,02,8a,01,5e,00,fa,00,32,01,2c,00,aa,02,58,"
    "00,c8,00,00,00,01,00,06,ff,01,01,30,00,00,00,00,2f,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,00,00,ff,00,ff,ff,00,1a,0b,1e,11,21,ff,00,00,ff,00,f9"
)
PAGE_2010_OFF = (
    "aa,7c,c3,00,00,00,00,00,00,03,00,20,10,ff,1c,ff,ff,00,ff,ff,00,ff,ff,03,02,"
    "8a,7f,ff,00,f0,7f,ff,00,ff,00,00,00,00,01,00,00,00,00,00,00,00,01,00,00,00,"
    "01,01,02,02,8a,01,5e,00,fa,00,32,02,8a,01,5e,00,fa,00,32,01,2c,00,aa,02,58,"
    "00,c8,00,00,00,01,00,06,ff,01,01,30,00,00,00,00,2f,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,ff,ce,ff,00,ff,ff,00,1a,0b,1d,07,2f,ff,00,00,ff,00,2a"
)
PAGE_2F10 = (
    "aa,c0,c3,00,00,00,00,00,00,03,00,2f,10,ff,1c,ff,ff,00,ff,ff,2f,02,62,ff,e7,"
    "00,00,02,ee,02,03,02,19,00,04,00,e2,02,0d,00,00,01,fb,02,b6,00,00,00,00,01,"
    "4e,00,0a,ff,f1,30,00,b4,7f,ff,7f,ff,00,c5,01,fe,00,00,00,00,00,00,0d,0e,00,"
    "00,21,d1,00,00,0d,0c,00,00,21,cb,00,00,01,3f,00,00,01,1b,00,00,19,0e,00,00,"
    "03,75,1c,03,03,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,0d,00,01,0c,00,00,03,75,00,d8,00,00,00,00,00,00,00,00,01,28,00,"
    "00,01,cc,04,b0,00,01,00,01,01,00,00,00,00,00,00,00,00,00,03,7e,00,00,08,d9,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,35,01,27"
)
PAGE_2F12 = (
    "aa,9b,c3,00,00,00,00,00,00,03,00,2f,12,ff,1c,ff,ff,00,ff,ff,02,00,00,00,00,"
    "01,e6,01,01,01,44,00,00,00,96,00,0d,35,40,00,0d,33,4c,00,09,c9,78,00,05,19,"
    "78,00,05,18,b0,00,00,01,03,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,c2"
)
# The cloud echo of a query the controller does not answer (1-byte body).
ECHO = "aa,0b,c3,00,00,00,00,00,00,03,01,2e"

ADAPTER = get_adapter(KJRH120L2_SN8)


def _body(frame: str) -> bytes:
    _body_type, body = extract_c3_body(parse_hex_response(frame))
    return bytes(body)


CONFIG = _body(PAGE_2010_HEATING)
CONFIG_OFF = _body(PAGE_2010_OFF)
TELEMETRY = _body(PAGE_2F10)
ENERGY = _body(PAGE_2F12)


def _replies() -> dict[str, str]:
    return {
        build_kjrh120l2_page_query(KJRH120L2_PAGE_CONFIG): PAGE_2010_HEATING,
        build_kjrh120l2_page_query(KJRH120L2_PAGE_TELEMETRY): PAGE_2F10,
        build_kjrh120l2_page_query(KJRH120L2_PAGE_ENERGY): PAGE_2F12,
    }


def _client() -> ILetComfortClient:
    return ILetComfortClient(api_base="https://eu.dollin.net")


def _state(config: bytes = CONFIG, telemetry: bytes = TELEMETRY):
    status = decode_kjrh120l2_status(config, ENERGY)
    sensors = decode_kjrh120l2_sensors(telemetry)
    return build_snapshot(ADAPTER, status, sensors, {0x01: config})


# -- selection and frames ---------------------------------------------------------


def test_sn8_selects_the_kjrh120l2_dialect() -> None:
    assert resolve_profile(KJRH120L2_SN8) is ModelProfile.KJRH120L2
    assert ADAPTER.profile is ModelProfile.KJRH120L2


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        (0x2010, "aa14c300000000000003002010ff1cffff00ffffdf"),
        (0x2F10, "aa14c300000000000003002f10ff1cffff00ffffd0"),
        (0x2F12, "aa14c300000000000003002f12ff1cffff00ffffce"),
    ],
)
def test_page_query_matches_hardware_frame(page: int, expected: str) -> None:
    assert build_kjrh120l2_page_query(page) == expected


def test_page_match_rejects_echo_and_other_pages() -> None:
    assert kjrh120l2_page_matches(CONFIG, KJRH120L2_PAGE_CONFIG)
    assert not kjrh120l2_page_matches(CONFIG, KJRH120L2_PAGE_TELEMETRY)
    assert not kjrh120l2_page_matches(_body(ECHO), KJRH120L2_PAGE_CONFIG)
    assert not kjrh120l2_page_matches(CONFIG[:12], KJRH120L2_PAGE_CONFIG)


# -- decode -----------------------------------------------------------------------


def test_status_decode_heating() -> None:
    status = decode_kjrh120l2_status(CONFIG, ENERGY)
    assert status.mode == 1
    assert status.mode_name == "Heat"
    assert status.error_code == 0
    assert status.total_kwh == 3342.0
    assert status.total_thermal_kwh == 8656
    # 0x2010 has no compressor signal: unknown until the 0x2F10 overlay.
    assert status.comp_running is None
    assert status.comp_frq is None
    page = kjrh120l2_status(status)
    assert page is not None
    assert page.zone1_power is True
    assert page.run_mode == 3
    assert page.zone1_target == 65.0
    assert page.zone2_target is None  # 0x7fff
    assert page.room_target == 24.0
    assert page.dhw_target is None  # 0x7fff
    assert page.dhw_capable is False
    assert (page.zone1_heat_min, page.zone1_heat_max) == (35.0, 65.0)
    assert (page.zone1_cool_min, page.zone1_cool_max) == (5.0, 25.0)
    assert (page.room_min, page.room_max) == (17.0, 30.0)
    assert (page.dhw_min, page.dhw_max) == (20.0, 60.0)
    assert page.energy_page == ENERGY.hex()


def test_status_decode_zone1_off() -> None:
    status = decode_kjrh120l2_status(CONFIG_OFF, ENERGY)
    assert status.mode == 0
    assert status.mode_name == "Off"
    assert status.dialect_status is not None
    assert kjrh120l2_status(status).zone1_power is False
    assert kjrh120l2_status(status).zone1_target == 65.0


@pytest.mark.parametrize(
    ("run_mode", "mode", "name"),
    [(3, 1, "Heat"), (2, 2, "Cool"), (5, 3, "Auto")],
)
def test_status_decode_run_modes(run_mode: int, mode: int, name: str) -> None:
    config = bytearray(CONFIG)
    config[13] = run_mode
    status = decode_kjrh120l2_status(bytes(config), ENERGY)
    assert (status.mode, status.mode_name) == (mode, name)


def test_status_decode_unknown_run_mode_is_conservative() -> None:
    config = bytearray(CONFIG)
    config[13] = 0x07
    status = decode_kjrh120l2_status(bytes(config), ENERGY)
    assert status.mode == 0
    assert status.mode_name == "Unknown(7)"


@pytest.mark.parametrize("raw", [b"\x00\x00\x00\x00", b"\xff\xff\xff\xff"])
def test_energy_sentinels_stay_unknown(raw: bytes) -> None:
    energy = bytearray(ENERGY)
    energy[25:29] = raw
    energy[37:41] = raw
    status = decode_kjrh120l2_status(CONFIG, bytes(energy))
    assert status.total_kwh is None
    assert status.total_thermal_kwh is None


def test_sensors_decode() -> None:
    sensors = decode_kjrh120l2_sensors(TELEMETRY)
    assert sensors.raw_body == TELEMETRY
    assert sensors.t3_temp == -2.5
    assert sensors.t4_temp == 0.0
    assert sensors.twin_temp == 51.5
    assert sensors.twout_temp == 53.7
    assert sensors.odu_current == 4.0
    assert sensors.odu_voltage == 226
    assert sensors.water_flow == 197
    assert sensors.dc_voltage == 460
    assert sensors.dc_current == 12
    # DHW tank stays unknown on this non-DHW unit; 0x2F10 probes are decoded.
    assert sensors.th_temp is None
    assert sensors.tp_temp == 75.0
    assert sensors.tf_temp == 18.0
    assert sensors.t1_temp == 52.5
    assert sensors.t2_temp == 50.7
    assert sensors.t2b_temp == 69.4
    assert sensors.suction_temp == -1.5
    assert sensors.buffer_tank_temp == 29.6


def test_unused_temperature_marker_stays_unknown() -> None:
    telemetry = bytearray(TELEMETRY)
    telemetry[13:15] = b"\x7f\xff"
    telemetry[15:17] = b"\x80\x00"
    sensors = decode_kjrh120l2_sensors(bytes(telemetry))
    assert sensors.t3_temp is None
    assert sensors.t4_temp is None


# -- client reads -------------------------------------------------------------------


async def test_client_queries_route_to_page_reads() -> None:
    from unittest.mock import AsyncMock

    client = _client()
    replies = _replies()
    adapter = get_adapter(KJRH120L2_SN8)
    with patch.object(
        client,
        "async_send_hex_command",
        new_callable=AsyncMock,
        side_effect=lambda _code, cmd: replies[cmd],
    ) as send:
        status = await client.async_query_status("APPL1", adapter.plan_status_read())
        sensors = await client.async_query_sensors("APPL1", adapter.plan_sensors_read())
    assert status.raw_body == CONFIG
    assert status.total_kwh == 3342.0
    assert sensors.raw_body == TELEMETRY
    sent = [call.args[1] for call in send.call_args_list]
    assert sent == [
        build_kjrh120l2_page_query(0x2010),
        build_kjrh120l2_page_query(0x2F12),
        build_kjrh120l2_page_query(0x2F10),
    ]


@pytest.mark.parametrize(
    ("method", "plan_method"),
    [
        ("async_query_status", "plan_status_read"),
        ("async_query_sensors", "plan_sensors_read"),
    ],
)
async def test_echoed_page_query_raises(method: str, plan_method: str) -> None:
    from unittest.mock import AsyncMock

    client = _client()
    plan = getattr(get_adapter(KJRH120L2_SN8), plan_method)()
    with patch.object(
        client, "async_send_hex_command", new_callable=AsyncMock, return_value=ECHO
    ), pytest.raises(ApiError):
        await getattr(client, method)("APPL1", plan)


def test_page_mismatch_error_does_not_contain_the_reply() -> None:
    """A reply for another page must not put the frame in the log (#320)."""
    with pytest.raises(ApiError) as err:
        parse_kjrh120l2_page_reply(PAGE_2F10, KJRH120L2_PAGE_CONFIG)
    message = str(err.value)
    assert PAGE_2F10 not in message
    assert TELEMETRY.hex() not in message
    assert TELEMETRY.hex(",") not in message
    assert f"{len(TELEMETRY)} body bytes, starting 00,2f,10" in message


def test_page_echo_error_shows_the_short_body() -> None:
    with pytest.raises(ApiError) as err:
        parse_kjrh120l2_page_reply(ECHO, KJRH120L2_PAGE_CONFIG)
    message = str(err.value)
    assert ECHO not in message
    assert "1 body bytes, starting 01" in message


async def test_echoed_energy_page_keeps_configuration() -> None:
    """A 0x2F12 echo leaves energy unknown; the 0x2010 state is still read."""
    from unittest.mock import AsyncMock

    client = _client()
    replies = {
        build_kjrh120l2_page_query(0x2010): PAGE_2010_HEATING,
        build_kjrh120l2_page_query(0x2F12): ECHO,
    }
    with patch.object(
        client,
        "async_send_hex_command",
        new_callable=AsyncMock,
        side_effect=lambda _code, cmd: replies[cmd],
    ):
        status = await client.async_query_status(
            "APPL1", get_adapter(KJRH120L2_SN8).plan_status_read()
        )
    assert status.mode_name == "Heat"
    assert status.dialect_status is not None
    assert kjrh120l2_status(status).zone1_target == 65.0
    assert kjrh120l2_status(status).energy_page is None
    assert status.total_kwh is None
    assert status.total_thermal_kwh is None


# -- snapshot projections --------------------------------------------------------


def test_snapshot_projects_page_telemetry() -> None:
    state = _state()
    assert state.compressor_frequency == 47
    assert state.compressor_running is True
    assert state.fan_speed_rpm == 610
    assert state.high_pressure == 3340
    assert state.low_pressure == 100
    assert state.compressor_target_frequency == 48
    assert state.heat_pump_capacity_kw == 5.1
    assert state.compressor_run_hours == 885
    assert state.status.fan_total_run_hours == 894
    assert state.status.pump_system is True
    assert state.status.pump_outdoor is True
    assert state.ibh_running is False
    assert state.sensors is not None
    assert state.sensors.ibh1_total_run_hours == 0
    assert state.sensors.ibh2_total_run_hours == 0
    assert state.sensors.tbh_total_run_hours == 0
    assert state.sensors.ahs_total_run_hours == 53
    assert state.exv_opening == 216
    assert state.water_flow_m3h == 1.97
    assert state.dc_bus_voltage == 460
    assert state.dc_current == 12
    assert state.total_energy_kwh == 3342.0
    assert state.total_thermal_energy_kwh == 8656
    assert state.water_inlet_temp == 51.5
    assert state.water_outlet_temp == 53.7
    assert state.outdoor_temp == 0.0
    assert state.condenser_temp == -2.5
    assert state.sensors.tp_temp == 75.0
    assert state.sensors.t1_temp == 52.5
    assert state.sensors.t2_temp == 50.7
    assert state.sensors.t2b_temp == 69.4
    assert state.suction_temp == -1.5
    assert state.sensors.tf_temp == 18.0
    assert state.buffer_tank_temp == 29.6
    assert state.climate_current_temperature == 53.7
    assert state.dhw_tank_temp is None
    assert state.error_code == 0
    assert state.has_error is False
    assert state.variant == "kjrh120l2"
    # Snapshot building is idempotent (the push path rebuilds on it).
    again = build_snapshot(ADAPTER, state.status, state.sensors, state.raw_frames)
    assert again.status == state.status


def test_compressor_stopped_reads_off() -> None:
    telemetry = bytearray(TELEMETRY)
    telemetry[10] = 0
    state = _state(telemetry=bytes(telemetry))
    assert state.compressor_frequency == 0
    assert state.compressor_running is False


def test_run_hours_sentinels_stay_unknown() -> None:
    for raw in (b"\x00\x00\x00\x00", b"\xff\xff\xff\xff"):
        telemetry = bytearray(TELEMETRY)
        telemetry[88:92] = raw
        assert _state(telemetry=bytes(telemetry)).compressor_run_hours is None


def test_climate_current_temperature_falls_back_to_inlet() -> None:
    status = _state().status
    assert (
        ADAPTER.project_state(status, ITSSensors(twin_temp=40.0))
        .climate_current_temperature
        == 40.0
    )
    assert ADAPTER.project_state(status, None).climate_current_temperature is None


def test_overlay_ignores_a_non_page_sensors_body() -> None:
    status = decode_kjrh120l2_status(CONFIG, ENERGY)
    sensors = ITSSensors(raw_body=b"\x02" + bytes(60))
    state = build_snapshot(ADAPTER, status, sensors, {0x01: CONFIG})
    assert state.compressor_frequency is None
    assert state.compressor_running is None
    assert state.exv_opening is None


def test_extended_telemetry_stays_gated_on_other_dialects() -> None:
    # The same raw fields on a STANDARD snapshot stay unknown (no 0x10 frame).
    standard = get_adapter(None)
    status = decode_its_status(bytearray(CONFIG))
    status.exv_drg = 10
    status.total_thermal_kwh = 5
    sensors = decode_its_sensors(bytearray(b"\x02" + bytes(60)))
    sensors.water_flow = 100
    sensors.dc_voltage = 300
    sensors.dc_current = 3
    state = build_snapshot(standard, status, sensors, {})
    assert state.exv_opening is None
    assert state.water_flow_m3h is None
    assert state.dc_bus_voltage is None
    assert state.dc_current is None
    assert state.total_thermal_energy_kwh is None


def test_flags() -> None:
    assert ADAPTER.has_extended_telemetry({}) is True
    assert ADAPTER.periodic_status_push is False
    assert ADAPTER.accepts_status_push is False
    assert ADAPTER.push_energy is None
    assert ADAPTER.offers_c3_basic_control is False
    assert ADAPTER.latches_zone1_capability is False
    assert ADAPTER.optional_probes(_state().status, {}, zone1_latched=False) == ()


def test_diagnostics_flatten_keeps_the_page_struct() -> None:
    flat = flatten_status(_state().status)
    assert flat["kjrh120l2"]["zone1_target"] == 65.0
    assert flat["kjrh120l2"]["energy_page"] == ENERGY.hex()


# -- views -----------------------------------------------------------------------


def test_climate_view_is_a_writable_zone1_card() -> None:
    view = ADAPTER.climate_view(_state().status, ViewContext())
    assert view.hvac_mode == "heat"
    assert view.hvac_modes == ("off", "heat")
    assert view.target_temperature == 65.0
    assert (view.min_temp, view.max_temp) == (35.0, 65.0)
    assert view.supports_target_temperature is True
    assert view.read_only_reason is None


def test_climate_view_zone1_off() -> None:
    view = ADAPTER.climate_view(_state(config=CONFIG_OFF).status, ViewContext())
    assert view.hvac_mode == "off"
    assert view.target_temperature == 65.0


def test_climate_view_cool_uses_cool_limits() -> None:
    config = bytearray(CONFIG)
    config[13] = 2
    config[14:16] = (180).to_bytes(2, "big")
    view = ADAPTER.climate_view(decode_kjrh120l2_status(bytes(config), ENERGY), ViewContext())
    assert view.hvac_mode == "cool"
    assert view.hvac_modes == ("off", "heat", "cool")
    assert view.target_temperature == 18.0
    assert (view.min_temp, view.max_temp) == (5.0, 25.0)


def test_climate_view_without_status_uses_fallback_range() -> None:
    view = ADAPTER.climate_view(None, ViewContext())
    assert view.target_temperature is None
    assert (view.min_temp, view.max_temp) == (35.0, 65.0)


def test_climate_view_unknown_target_is_not_zero() -> None:
    config = bytearray(CONFIG)
    config[14:16] = b"\x7f\xff"
    view = ADAPTER.climate_view(decode_kjrh120l2_status(bytes(config), ENERGY), ViewContext())
    assert view.target_temperature is None


def test_invalid_limits_fall_back() -> None:
    config = bytearray(CONFIG)
    config[43:47] = b"\xff\xff\xff\xff"
    status = decode_kjrh120l2_status(bytes(config), ENERGY)
    view = ADAPTER.climate_view(status, ViewContext())
    assert (view.min_temp, view.max_temp) == (35.0, 65.0)


def test_no_optional_entities() -> None:
    caps = ADAPTER.entity_capabilities(_state().status, ViewContext())
    for name in (
        "boost",
        "mute",
        "zone2_climate",
        "dhw_water_heater",
        "c3_controls",
        "zone2_curve",
        "fast_dhw",
        "tbh",
        "kjrh120l_zone1",
        "push_operation",
    ):
        assert getattr(caps, name) == UNSUPPORTED, name
    zone2 = ADAPTER.zone2_climate_view(_state().status, ViewContext())
    assert zone2.available is False
    assert ADAPTER.project_state(_state().status, None).dhw_target_temp is None


# -- writes ----------------------------------------------------------------------
# Real write frames and replies captured on 2026-12-01 (19:21-19:22 UTC, #272).
WRITE_ZONE1_POWER_ON_HEX = "aa18c300000000000002002010ffffffff01ffff00000101f6"
WRITE_ZONE1_POWER_OFF_HEX = "aa18c300000000000002002010ffffffff01ffff00000100f7"
WRITE_ZONE1_TARGET_63_HEX = "aa19c300000000000002002010ffffffff01ffff000402027679"
WRITE_ZONE1_TARGET_64_HEX = "aa19c300000000000002002010ffffffff01ffff00040202806f"
WRITE_REPLY_TARGET_63 = (
    "aa,7c,c3,00,00,00,00,00,00,02,00,20,10,ff,1c,ff,ff,00,ff,ff,01,ff,ff,03,02,"
    "76,7f,ff,00,f0,7f,ff,00,ff,00,00,00,00,01,00,00,00,00,00,00,00,01,00,00,00,"
    "01,01,02,02,8a,01,5e,00,fa,00,32,02,8a,01,5e,00,fa,00,32,01,2c,00,aa,02,58,"
    "00,c8,00,00,00,01,00,06,ff,01,01,30,00,00,00,00,2f,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,ff,ec,ff,00,ff,ff,00,1a,0c,01,14,20,ff,00,00,ff,00,3d"
)


def test_write_frames_match_2026_12_01_hardware_capture() -> None:
    assert build_kjrh120l2_zone1_power_write(True) == WRITE_ZONE1_POWER_ON_HEX
    assert build_kjrh120l2_zone1_power_write(False) == WRITE_ZONE1_POWER_OFF_HEX
    assert build_kjrh120l2_zone1_target_write(63.0) == WRITE_ZONE1_TARGET_63_HEX
    assert build_kjrh120l2_zone1_target_write(64.0) == WRITE_ZONE1_TARGET_64_HEX


@pytest.mark.parametrize(
    ("command", "expected_hex"),
    [
        (SetPowerCommand(True), WRITE_ZONE1_POWER_ON_HEX),
        (SetPowerCommand(False), WRITE_ZONE1_POWER_OFF_HEX),
        (SetZonePowerCommand(1, True), WRITE_ZONE1_POWER_ON_HEX),
        (SetZonePowerCommand(1, False), WRITE_ZONE1_POWER_OFF_HEX),
        (SetHvacModeCommand("heat"), WRITE_ZONE1_POWER_ON_HEX),
        (SetHvacModeCommand("off"), WRITE_ZONE1_POWER_OFF_HEX),
        (SetTargetTemperatureCommand(63.0), WRITE_ZONE1_TARGET_63_HEX),
        (SetTargetTemperatureCommand(64.0), WRITE_ZONE1_TARGET_64_HEX),
        (SetZoneTargetCommand(1, 63.0), WRITE_ZONE1_TARGET_63_HEX),
        # Clamped to the unit's 35.0-65.0 C Zone 1 heat limits.
        (SetTargetTemperatureCommand(80.0), build_kjrh120l2_zone1_target_write(65.0)),
        (SetTargetTemperatureCommand(20.0), build_kjrh120l2_zone1_target_write(35.0)),
    ],
)
def test_validated_writes_plan_to_captured_frames(command, expected_hex: str) -> None:
    plan = ADAPTER.plan_write(command, WriteContext(status=_state().status))
    assert plan.command == expected_hex
    assert plan.verify is verify_kjrh120l2_write


def test_hvac_mode_refuses_unvalidated_run_mode_switch_and_missing_status() -> None:
    # Unit is in Heat (run_mode=3): switching to Cool is refused.
    with pytest.raises(WriteRefused, match="run mode"):
        ADAPTER.plan_write(
            SetHvacModeCommand("cool"), WriteContext(status=_state().status)
        )
    assert "#272" in KJRH120L2_RUN_MODE_SWITCH_REFUSED
    # Missing status refuses turning on in a mode (cannot verify current run_mode).
    with pytest.raises(WriteRefused, match="not reported its status"):
        ADAPTER.plan_write(SetHvacModeCommand("heat"), WriteContext(status=None))
    # When the unit is already in Cool (run_mode=2), "cool" turns Zone 1 on.
    cool_config = bytearray(CONFIG_OFF)
    cool_config[13] = 2
    cool_status = decode_kjrh120l2_status(bytes(cool_config), ENERGY)
    plan = ADAPTER.plan_write(
        SetHvacModeCommand("cool"), WriteContext(status=cool_status)
    )
    assert plan.command == WRITE_ZONE1_POWER_ON_HEX
    with pytest.raises(WriteRefused, match="run mode"):
        ADAPTER.plan_write(SetHvacModeCommand("heat"), WriteContext(status=cool_status))


def test_verify_write_accepts_page_2010_and_rejects_echo_or_wrong_page() -> None:
    verify_kjrh120l2_write(WRITE_ZONE1_TARGET_63_HEX, WRITE_REPLY_TARGET_63)
    with pytest.raises(ApiError, match="echoed back"):
        verify_kjrh120l2_write(WRITE_ZONE1_TARGET_63_HEX, WRITE_ZONE1_TARGET_63_HEX)
    with pytest.raises(ApiError, match="page 0x2010"):
        verify_kjrh120l2_write(WRITE_ZONE1_TARGET_63_HEX, PAGE_2F10)
    with pytest.raises(ApiError, match="page 0x2010"):
        verify_kjrh120l2_write(WRITE_ZONE1_TARGET_63_HEX, ECHO)
    with pytest.raises(ApiError, match="invalid hex"):
        verify_kjrh120l2_write(WRITE_ZONE1_TARGET_63_HEX, "not-hex")


@pytest.mark.parametrize(
    "command",
    [
        SetDhwTargetCommand(50),
        SetBoostCommand(True),
        SetSilentModeCommand(level=1),
        SetZonePowerCommand(2, True),
        SetZoneTargetCommand(2, 40),
        SetZoneRunModeCommand(zone=1, mode="cool"),
        SetZoneCurveCommand(1, True),
        SetDhwPowerCommand(True),
        SetEcoModeCommand(True),
        SetFastDhwCommand(True),
        SetHvacModeCommand("fan_only"),
    ],
)
def test_unvalidated_writes_are_refused(command) -> None:
    with pytest.raises(WriteRefused, match="KJRH-120L2"):
        ADAPTER.plan_write(command, WriteContext(status=_state().status))
    assert "#272" in KJRH120L2_UNSUPPORTED_WRITE


# -- push ------------------------------------------------------------------------


def test_status_push_keeps_the_page_state() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=KJRH120L2_SN8
    )
    cached = _state()
    transition, decoded = sm.on_push_status(
        decode_its_status(bytearray(b"\x01")),
        sn8=KJRH120L2_SN8,
        now=1.0,
        cached_state=cached,
    )
    assert transition.publish_state is False
    assert transition.state is None
    assert decoded is cached.status


# -- Home Assistant setup ----------------------------------------------------------


async def test_setup_exposes_read_only_page_entities(hass) -> None:
    import json
    from unittest.mock import AsyncMock

    from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.iletcomfort.const import (
        CONF_APPLIANCE_CODE,
        CONF_REGION,
        DOMAIN,
        REGION_US,
    )
    from custom_components.iletcomfort.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        client = cls.return_value
        client.access_token = "tok"
        client.async_login = AsyncMock(return_value={"accessToken": "tok"})
        client.async_list_appliances = AsyncMock(
            return_value=[{"applianceCode": "APPL1", "sn8": KJRH120L2_SN8}]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l2_status(CONFIG, ENERGY)
        )
        client.async_query_sensors = AsyncMock(
            return_value=decode_kjrh120l2_sensors(TELEMETRY)
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="user@example.com:APPL1",
            data={
                CONF_EMAIL: "user@example.com",
                CONF_PASSWORD: "secret",
                CONF_APPLIANCE_CODE: "APPL1",
                CONF_REGION: REGION_US,
            },
            version=2,
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        registry = er.async_get(hass)
        climate_id = registry.async_get_entity_id("climate", DOMAIN, "APPL1_climate")
        assert climate_id is not None
        climate = hass.states.get(climate_id)
        assert climate.state == "heat"
        assert climate.attributes["temperature"] == 65.0
        assert climate.attributes["current_temperature"] == 53.7
        assert registry.async_get_entity_id("switch", DOMAIN, "APPL1_boost") is None
        assert registry.async_get_entity_id("select", DOMAIN, "APPL1_mute") is None

        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator.data.compressor_frequency == 47
        assert coordinator.data.raw_frames == {0x01: CONFIG}
        client.async_send_hex_command.assert_not_called()

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        payload = json.loads(json.dumps(diagnostics))
        assert payload["protocol"]["resolved_profile"] == "kjrh120l2"
        assert payload["status"]["kjrh120l2"]["energy_page"] == ENERGY.hex()
        assert payload["sensors"]["raw_body"].startswith("00,2f,10")


async def test_climate_service_sends_validated_target_write(hass) -> None:
    from unittest.mock import AsyncMock

    from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.iletcomfort.const import (
        CONF_APPLIANCE_CODE,
        CONF_REGION,
        DOMAIN,
        REGION_US,
    )

    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
        ),
    ):
        client = cls.return_value
        client.access_token = "tok"
        client.async_login = AsyncMock(return_value={"accessToken": "tok"})
        client.async_list_appliances = AsyncMock(
            return_value=[{"applianceCode": "APPL1", "sn8": KJRH120L2_SN8}]
        )
        client.async_query_status = AsyncMock(
            return_value=decode_kjrh120l2_status(CONFIG, ENERGY)
        )
        client.async_query_sensors = AsyncMock(
            return_value=decode_kjrh120l2_sensors(TELEMETRY)
        )
        client.async_query_hex_command = AsyncMock(return_value=PAGE_2010_HEATING)
        client.async_send_hex_command = AsyncMock(return_value=WRITE_REPLY_TARGET_63)
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="user@example.com:APPL1",
            data={
                CONF_EMAIL: "user@example.com",
                CONF_PASSWORD: "secret",
                CONF_APPLIANCE_CODE: "APPL1",
                CONF_REGION: REGION_US,
            },
            version=2,
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        climate_id = er.async_get(hass).async_get_entity_id(
            "climate", DOMAIN, "APPL1_climate"
        )
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": climate_id, "temperature": 63},
            blocking=True,
        )
        sent = [call.args for call in client.async_send_hex_command.call_args_list]
        assert sent == [
            ("APPL1", build_kjrh120l2_page_query(KJRH120L2_PAGE_CONFIG)),
            ("APPL1", WRITE_ZONE1_TARGET_63_HEX),
        ]


# -- paired capture, 2026-12-01 ---------------------------------------------------
# The reporter's log of 2026-12-01 (18:05-18:11 UTC) with controller photos taken
# in the same seconds. Two records are pinned (times in UTC):
# - 18:07:47-52: the controller photo (2 s apart) shows target 65.0 and outlet
#   58.1; compressor stopped, pump running.
# - 18:10:51-56: Zone 1 power reads off and the compressor still runs down at
#   11 Hz. No controller screen shows Zone 1 power itself: its "Operating status"
#   also read Off at 18:05 while Zone 1 power was on, so it is another field.
# The parameter screens with the compressor running were not photographed with a
# frame, so the compressor-side values below are pinned as decoded, not as
# controller-confirmed.
PAIRED_TARGET65_2010 = (
    "aa,7c,c3,00,00,00,00,00,00,03,00,20,10,ff,1c,ff,ff,00,ff,ff,01,ff,ff,03,02,"
    "8a,7f,ff,00,f0,7f,ff,00,ff,00,00,00,00,01,00,00,00,00,00,00,00,01,00,00,00,"
    "01,01,02,02,8a,01,5e,00,fa,00,32,02,8a,01,5e,00,fa,00,32,01,2c,00,aa,02,58,"
    "00,c8,00,00,00,01,00,06,ff,01,01,30,00,00,00,00,2f,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,ff,ec,ff,00,ff,ff,00,1a,0c,01,13,11,ff,00,00,ff,00,38"
)
PAIRED_TARGET65_2F10 = (
    "aa,c0,c3,00,00,00,00,00,00,03,00,2f,10,ff,1c,ff,ff,00,ff,ff,00,00,00,00,00,"
    "ff,ec,00,d2,02,44,02,45,00,00,00,e6,02,2d,00,00,00,60,00,bb,00,00,00,00,00,"
    "48,00,0a,00,9b,00,00,50,7f,ff,7f,ff,00,f5,00,00,00,00,00,00,00,00,0d,28,00,"
    "00,21,f6,00,00,0d,26,00,00,21,f1,00,00,00,0a,00,00,00,00,00,00,19,24,00,00,"
    "03,7c,00,03,03,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,0c,00,00,03,7c,01,e0,00,00,00,00,00,00,00,00,01,32,00,"
    "00,02,3a,00,00,00,01,00,01,01,00,00,00,00,00,00,00,00,00,03,85,00,00,08,e5,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,37,01,93"
)
PAIRED_TARGET65_2F12 = (
    "aa,9b,c3,00,00,00,00,00,00,03,00,2f,12,ff,1c,ff,ff,00,ff,ff,02,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,0d,44,18,00,0d,42,24,00,09,d2,10,00,05,23,"
    "a0,00,05,22,d8,00,00,01,02,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,b4"
)
PAIRED_ZONE1_OFF_2010 = (
    "aa,7c,c3,00,00,00,00,00,00,03,00,20,10,ff,1c,ff,ff,00,ff,ff,00,ff,ff,03,02,"
    "80,7f,ff,00,f0,7f,ff,00,ff,00,00,00,00,01,00,00,00,00,00,00,00,01,00,00,00,"
    "01,01,02,02,8a,01,5e,00,fa,00,32,02,8a,01,5e,00,fa,00,32,01,2c,00,aa,02,58,"
    "00,c8,00,00,00,01,00,06,ff,01,01,30,00,00,00,00,2f,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,ff,ec,ff,00,ff,ff,00,1a,0c,01,13,14,ff,00,00,ff,00,40"
)
PAIRED_ZONE1_OFF_2F10 = (
    "aa,c0,c3,00,00,00,00,00,00,03,00,2f,10,ff,1c,ff,ff,00,ff,ff,0b,01,f4,ff,e2,"
    "ff,e2,02,08,02,3f,02,3f,00,00,00,e4,02,33,00,00,02,17,01,cb,00,00,00,00,00,"
    "93,00,0a,ff,f6,00,00,64,7f,ff,7f,ff,00,c2,00,00,00,00,00,00,00,00,0d,28,00,"
    "00,21,f6,00,00,0d,26,00,00,21,f1,00,00,00,76,00,00,00,00,00,00,19,24,00,00,"
    "03,7c,1a,03,03,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,01,0c,00,00,03,7c,01,d8,00,00,00,00,00,00,00,00,01,33,00,"
    "00,02,3a,02,9e,00,01,00,01,01,00,00,00,00,00,00,00,00,00,03,85,00,00,08,e5,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,37,01,1c"
)
PAIRED_ZONE1_OFF_2F12 = (
    "aa,9b,c3,00,00,00,00,00,00,03,00,2f,12,ff,1c,ff,ff,00,ff,ff,02,00,00,00,00,"
    "00,0a,00,00,00,10,00,00,00,3e,00,0d,44,18,00,0d,42,24,00,09,d2,10,00,05,23,"
    "a0,00,05,22,d8,00,00,01,02,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,5c"
)


def _paired_state(config: str, telemetry: str, energy: str):
    status = decode_kjrh120l2_status(_body(config), _body(energy))
    sensors = decode_kjrh120l2_sensors(_body(telemetry))
    return build_snapshot(ADAPTER, status, sensors, {0x01: _body(config)})


def test_paired_capture_target_and_outlet_match_the_controller() -> None:
    state = _paired_state(
        PAIRED_TARGET65_2010, PAIRED_TARGET65_2F10, PAIRED_TARGET65_2F12
    )
    page = kjrh120l2_status(state.status)
    assert page is not None
    # Controller photo, 2 s apart: Zona1 65.0 °C target, 58.1 °C outlet, -2 °C.
    assert page.zone1_power is True
    assert page.zone1_target == 65.0
    assert state.water_outlet_temp == 58.1
    assert state.climate_current_temperature == 58.1
    assert state.outdoor_temp == -2.0
    # Controller "Operating mode: Heating".
    assert state.status.mode_name == "Heat"
    # Decoded only (no controller value at this moment).
    assert state.water_inlet_temp == 58.0
    assert state.compressor_frequency == 0
    assert state.compressor_running is False
    assert state.water_flow_m3h == 2.45
    assert state.total_energy_kwh == 3368.0
    assert state.total_thermal_energy_kwh == 8694
    assert state.compressor_run_hours == 892
    view = ADAPTER.climate_view(state.status, ViewContext())
    assert view.hvac_mode == "heat"
    assert view.target_temperature == 65.0
    assert view.read_only_reason is None


def test_paired_capture_zone1_off_while_the_compressor_runs_down() -> None:
    state = _paired_state(
        PAIRED_ZONE1_OFF_2010, PAIRED_ZONE1_OFF_2F10, PAIRED_ZONE1_OFF_2F12
    )
    page = kjrh120l2_status(state.status)
    assert page is not None
    # Zone 1 power went from on (18:10:15) to off; decoded, no controller field.
    assert page.zone1_power is False
    assert state.status.mode_name == "Off"
    assert page.zone1_target == 64.0
    # Zone 1 off is not "compressor stopped": the compressor still turns.
    assert state.compressor_frequency == 11
    assert state.compressor_running is True
    assert state.high_pressure == 1470
    assert state.exv_opening == 472
    assert state.water_outlet_temp == 57.5
    assert state.outdoor_temp == -3.0
    # Raw 670 (6.70 A); the shared field is whole amperes.
    assert state.dc_current == 7
    assert state.climate_current_temperature == 57.5
    view = ADAPTER.climate_view(state.status, ViewContext())
    assert view.hvac_mode == "off"
    assert view.target_temperature == 64.0
    assert view.read_only_reason is None


def test_lua_audit_auto_mode_5_and_sentinels() -> None:
    """Verify IduMode Auto=5, 0x7FFF temp limit sentinel, and 0xFF u8 sentinel."""
    from custom_components.iletcomfort.protocols.kjrh120l2 import (
        apply_kjrh120l2_telemetry,
        kjrh120l2_status,
    )
    # Auto mode is 5 (IduMode), not 1 (wind).
    auto_cfg = bytearray(CONFIG)
    auto_cfg[13] = 5
    auto_status = decode_kjrh120l2_status(bytes(auto_cfg), ENERGY)
    assert auto_status.mode == 3
    assert auto_status.mode_name == "Auto"

    # Unused temp limit (0x7FFF) decodes as None, not 3276.7 C.
    unused_limit = bytearray(CONFIG)
    unused_limit[43:45] = b"\x7f\xff"  # zone1_heat_max
    unused_status = decode_kjrh120l2_status(bytes(unused_limit), ENERGY)
    assert unused_status.dialect_status is not None
    assert kjrh120l2_status(unused_status).zone1_heat_max is None

    # U8 invalid sentinel (0xFF) decodes as None for power, dhw_capable, and comp_frq.
    inv_cfg = bytearray(CONFIG)
    inv_cfg[10] = 0xFF  # zone1_power
    inv_cfg[30] = 0xFF  # dhw_capable
    inv_status = decode_kjrh120l2_status(bytes(inv_cfg), ENERGY)
    assert inv_status.dialect_status is not None
    assert kjrh120l2_status(inv_status).zone1_power is None
    assert kjrh120l2_status(inv_status).dhw_capable is None

    inv_telem = bytearray(TELEMETRY)
    inv_telem[10] = 0xFF  # comp_frq
    sensors = decode_kjrh120l2_sensors(bytes(inv_telem))
    overlaid = apply_kjrh120l2_telemetry(inv_status, sensors)
    assert overlaid.comp_frq is None
    assert overlaid.comp_running is None
