"""Tests for sn8-gated model decode profiles (issues #22 and #12).

Different C3 heat-pump models pack their status/sensor frames differently, but
the cloud metadata exposes no device-class field — both an air-to-water (ATW)
unit and an air-to-air unit report ``applianceType="0xC3"`` /
``modelNumber="0"``. The only differentiator is the 8-char ``sn8`` model-code
serial prefix, so model-specific decoding is gated on an sn8 lookup table.

These tests pin:
- STANDARD (unknown / None sn8): byte-for-byte identical to the legacy decode.
- ATW (sn8 ``171H120F``, issue #22): the 25-byte status layout.
- AQUAPURA (sn8 ``171000AU``, issue #12): tank temp sourced from
  ``status.box_bottom_temp`` and surfaced on ``th_temp`` (the "DHW Tank
  Temperature" sensor) instead of ``sensors.twin_temp``.
"""

from __future__ import annotations

import dataclasses

import pytest

from custom_components.iletcomfort.api import (
    ILetComfortClient,
    ITSSensors,
    build_c3_query,
    decode_its_sensors,
    decode_its_status,
)
from custom_components.iletcomfort.protocols import get_adapter
from custom_components.iletcomfort.protocols.atw import (
    atw_sensors_are_placeholder,
    decode_atw_status,
)
from custom_components.iletcomfort.protocols.kjrh120l import (
    build_kjrh120l_set_temperature,
    decode_kjrh120l_status,
    kjrh120l_status,
    KJRH120L_DHW_OFF,
    KJRH120L_DHW_ON,
    KJRH120L_TEMP_MAX,
    KJRH120L_TEMP_MIN,
)
from custom_components.iletcomfort.protocols.profile import (
    AQUAPURA_SN8,
    ATW_SN8,
    KJRH120L2_SN8,
    KJRH120L_SN8,
    ModelProfile,
    resolve_profile,
)
from tests.snapshot_helpers import make_state
from tests.test_atw_active_schedule import NORDIS_75_BYTE_SCHEDULE


def _make_client() -> ILetComfortClient:
    return ILetComfortClient(api_base="https://us.dollin.net")


def _c3_frame(body: bytes) -> str:
    header = bytes([0xAA, 0x00, 0xC3, 0, 0, 0, 0, 0, 0, 0x04])
    return (header + body + b"\x00").hex()


def _bytes(csv: str) -> bytes:
    return bytes(int(x, 16) for x in csv.split(","))


# --- The five real ATW (Italtherm, sn8 171H120F) status frames, issue #22 ---
ATW_FRAMES = {
    "state1": _bytes(
        "01,08,07,68,03,03,1e,28,32,2a,37,19,19,05,41,23,19,05,3c,22,3c,14,2e,00,80"
    ),
    "state2": _bytes(
        "01,0d,07,68,03,03,1e,28,32,3a,37,19,19,05,41,23,19,05,3c,22,3c,14,2e,00,80"
    ),
    "state3": _bytes(
        "01,0c,07,68,03,03,1e,28,2d,28,37,19,19,05,41,23,19,05,3c,22,3c,14,2e,00,80"
    ),
    "state4": _bytes(
        "01,0c,07,68,03,03,1e,28,32,28,37,19,19,05,41,23,19,05,3c,22,3c,14,2d,00,80"
    ),
    "state5": _bytes(
        "01,08,07,68,03,03,1e,28,32,28,37,19,19,05,41,23,19,05,3c,22,3c,14,2d,00,80"
    ),
}

# Expected per-frame values (DHW setpoint, Zone-1 setpoint °C, DHW tank °C).
ATW_EXPECTED = {
    "state1": (50, 21.0, 46.0),
    "state2": (50, 29.0, 46.0),
    "state3": (45, 20.0, 46.0),
    "state4": (50, 20.0, 45.0),
    "state5": (50, 20.0, 45.0),
}

# Galmet Prima 8GT, sn8 171H120F (issue #38). Unlike the 25-byte Italtherm
# layout above, this variant emits a 27-byte status body. Same-moment official
# app readings independently establish Zone-1 target 25/28 C respectively.
GALMET_ATW_STATUS_FRAMES = {
    "target25": _bytes(
        "01,05,15,a0,03,03,19,1e,2c,30,37,19,19,05,37,19,19,05,3c,22,3c,14,27,00,e0,03,03"
    ),
    "target28": _bytes(
        "01,05,15,a0,03,03,1c,1e,2c,30,37,19,19,05,37,19,19,05,3c,22,3c,14,28,00,e0,03,03"
    ),
}

# NØRDIS Optimus Pro, sn8 171H120F (issue #132): the same 27-byte layout with
# different bytes at [2] and the [24:27] tail. Both captures were taken while
# the official app showed Zone-1 Heating: target 33 C / DHW 50 C / tank 46 C
# (#132) and target 35 C / DHW 60 C / tank 57 C a minute later (second unit).
NORDIS_ATW_STATUS_FRAMES = {
    "issue132": _bytes(
        "01,0d,15,a0,03,03,21,1e,32,30,37,19,19,05,37,19,19,05,3c,22,3c,14,2e,00,60,04,03"
    ),
    "unit2": _bytes(
        "01,0d,17,a0,03,03,23,1e,3c,30,37,19,19,05,37,19,19,05,3c,22,3c,14,3a,00,40,05,00"
    ),
}

# 25-byte status frames from other 171H120F brands (Rotenso #124, Kaisai #123).
ATW_25_BYTE_STATUS_FRAMES = {
    "rotenso": _bytes(
        "01,0d,15,90,03,03,28,1e,32,30,41,23,19,05,37,19,19,05,3c,22,3c,14,32,00,80"
    ),
    "kaisai": _bytes(
        "01,08,11,50,03,03,23,28,32,30,41,23,19,05,41,23,19,05,3c,22,3c,14,19,00,80"
    ),
}

# Galmet Prima 8GT, sn8 171H120F (issue #38). The cloud returned this repeated
# template instead of live sensor telemetry while the official app showed live
# Zone-1 water and outdoor readings. It must not surface as measurements.
ATW_PLACEHOLDER_SENSORS_BODY = _bytes(
    "02,00,03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,"
    "03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,00,03,1e,"
    "00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,"
    "00,00,03,1e,00,00,00,00,03,1e,00,00,00,00"
)

# Further non-telemetry variants of the same repeated-group template. Rotenso
# (#124) and Kaisai (#123): 38 bytes, constant 0x28, no separator. NØRDIS:
# Galmet's 75-byte shape, but four groups carry non-zero bytes (they read like
# hh,00,hh,00 time slots); the app's live water 26 C / outdoor 8 C appear nowhere.
ATW_TEMPLATE_SENSOR_VARIANTS = {
    "rotenso_kaisai": _bytes(
        "02,00,03,28,00,00,00,00,03,28,00,00,00,00,03,28,00,00,00,00,"
        "03,28,00,00,00,00,03,28,00,00,00,00,03,28,00,00,00,00"
    ),
    "nordis": _bytes(
        "02,00,03,1e,04,00,0a,00,03,1e,16,00,02,00,03,1e,0f,00,14,00,"
        "03,1e,05,00,14,00,03,1e,00,00,00,00,03,1e,00,00,00,00,00,03,1e,"
        "00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,"
        "00,00,03,1e,00,00,00,00,03,1e,00,00,00,00"
    ),
    # Airwell Wellea M (#128): 38-byte schedule frame with non-zero slot mask
    # (0x0a) and mixed 03/05 active time slots.
    "airwell_active_schedule": _bytes(
        "02,0a,03,28,05,00,0c,00,05,36,16,00,06,00,03,28,0c,00,10,00,"
        "05,34,11,00,14,00,03,28,16,00,05,00,03,28,00,00,00,00"
    ),
    # Sinclair MSH-100IB-3/9 (#150): 38-byte schedule frame where slot 1 holds
    # an active 05,32 window (11:00-15:00) while remaining slots are 03,28.
    "sinclair_active_schedule": _bytes(
        "02,00,05,32,0b,00,0f,00,03,28,12,00,16,1e,03,28,00,00,00,00,"
        "03,28,00,00,00,00,03,28,00,00,00,00,03,28,00,00,00,00"
    ),
    # Western MONO 2 (#124 Comment 1): 75-byte template with 02,0c (Cool 12 C) slots.
    "western_cool_template": _bytes(
        "02,00,02,0c,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00,"
        "02,0c,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00,00,"
        "02,0c,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00,"
        "02,0c,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00"
    ),
    # Kosner ATW (#134): 38-byte schedule mixing 03,19 / 03,28 (07:30->00:00) / 02,0c.
    "kosner_mixed_cool_schedule": _bytes(
        "02,00,03,19,00,00,00,00,03,28,07,1e,00,00,02,0c,00,00,00,00,"
        "02,0c,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00"
    ),
}


# ---------------------------------------------------------------------------
# Profile resolution
# ---------------------------------------------------------------------------

def test_resolve_profile_known_sn8():
    assert resolve_profile(ATW_SN8) is ModelProfile.ATW
    assert resolve_profile(AQUAPURA_SN8) is ModelProfile.AQUAPURA


def test_resolve_profile_unknown_or_none_falls_back_to_standard():
    assert resolve_profile(None) is ModelProfile.STANDARD
    assert resolve_profile("") is ModelProfile.STANDARD
    assert resolve_profile("UNKNOWN8") is ModelProfile.STANDARD
    assert resolve_profile("00000000") is ModelProfile.STANDARD


def test_resolve_profile_kjrh120l_sn8():
    """The KJRH-120L sn8 (17100003, issues #21/#5) resolves to its profile."""
    assert KJRH120L_SN8 == "17100003"
    assert resolve_profile(KJRH120L_SN8) is ModelProfile.KJRH120L


def test_kjrh120l2_sn8_selects_the_read_only_page_dialect():
    """The 120L2 answers page queries, not the C3 0x01 query (#272)."""
    assert KJRH120L2_SN8 == "17100007"
    assert resolve_profile(KJRH120L2_SN8) is ModelProfile.KJRH120L2


# ---------------------------------------------------------------------------
# Query command encoding (KJRH-120L short form, issues #21 / #5)
# ---------------------------------------------------------------------------

def test_build_query_kjrh120l_short_form():
    """KJRH-120L's cloud rejects the long C3 query (code 1214); its app uses a
    short ``ffff<ss><ss><ss>ff`` form (subtype byte repeated 3×)."""
    assert get_adapter(ModelProfile.KJRH120L).build_query(0x01) == "ffff010101ff"
    assert get_adapter(ModelProfile.KJRH120L).build_query(0x02) == "ffff020202ff"


@pytest.mark.parametrize("subtype", [0x01, 0x02])
def test_build_query_standard_matches_build_c3_query(subtype):
    """STANDARD must emit the legacy long C3 query frame, byte-for-byte."""
    assert get_adapter(ModelProfile.STANDARD).build_query(subtype) == build_c3_query(subtype)


@pytest.mark.parametrize("profile", [ModelProfile.ATW, ModelProfile.AQUAPURA])
@pytest.mark.parametrize("subtype", [0x01, 0x02])
def test_build_query_other_profiles_use_long_frame(profile, subtype):
    """Other model profiles keep the standard long C3 query frame, unchanged."""
    assert get_adapter(profile).build_query(subtype) == build_c3_query(subtype)


# --- KJRH-120L short WRITE commands (issue #35) ---------------------------
# The KJRH-120L's cloud rejects the standard 62-byte C3 SET frame (same reason
# its long query was rejected). The official app uses short literal write
# commands of shape ``00 <field> 01 <value> ff`` (no checksum byte; the cloud
# does the framing). Captured from the app's proxy traffic with code:0 replies:
#   set DHW setpoint to T °C  → 0007 01 <T:1 byte hex> ff   (field 0x07)
#   DHW power ON              → 00020101ff                  (field 0x02)
#   DHW power OFF             → 00020100ff


def test_build_kjrh120l_set_temperature_matches_captured_commands():
    """Confirmed captures: T=60 → 0007013cff, T=49 → 00070131ff."""
    assert build_kjrh120l_set_temperature(60) == "0007013cff"
    assert build_kjrh120l_set_temperature(49) == "00070131ff"


def test_build_kjrh120l_set_temperature_two_hex_digits():
    """Single-digit values are zero-padded to two hex digits (e.g. 9 → 09)."""
    assert build_kjrh120l_set_temperature(9) == "00070109ff"
    assert build_kjrh120l_set_temperature(15) == "0007010fff"


def test_kjrh120l_dhw_power_constants():
    """DHW power on/off are the literal captured command strings."""
    assert KJRH120L_DHW_ON == "00020101ff"
    assert KJRH120L_DHW_OFF == "00020100ff"


# ---------------------------------------------------------------------------
# ATW status layout (issue #22)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", list(ATW_FRAMES))
def test_atw_decode_field_mappings(name):
    """Each captured ATW frame decodes to the validated DHW/zone-1/tank values."""
    dhw_set, zone1, tank = ATW_EXPECTED[name]
    status = decode_atw_status(ATW_FRAMES[name])

    # DHW setpoint = byte[8], direct value (NOT offset-decoded).
    assert status.set_temperature == dhw_set
    # Zone-1 / climate target setpoint = byte[9] / 2 (0.5° resolution),
    # surfaced via t5s_def so the climate entity reads it unchanged.
    assert status.t5s_def == zone1
    # DHW tank current temp = byte[22], direct value, surfaced via box_bottom_temp.
    assert status.box_bottom_temp == tank
    # byte[24] = 0x80 is a flags/MSB byte, not an error code; the app shows no
    # fault, so the ATW profile must report no error.
    assert status.error_code == 0
    # No confirmed running signal in these frames → conservatively not running.
    assert not status.comp_running


def test_atw_space_heat_demand_flag():
    """byte[1] bit0 marks space-heat demand; only state2 has it set."""
    assert decode_atw_status(ATW_FRAMES["state2"]).status_flags_raw & 0x01
    for name in ("state1", "state3", "state4", "state5"):
        assert not (decode_atw_status(ATW_FRAMES[name]).status_flags_raw & 0x01)


@pytest.mark.parametrize(
    ("name", "expected_target"),
    [("target25", 25.0), ("target28", 28.0)],
)
def test_galmet_atw_status_uses_direct_zone1_target(name, expected_target):
    """The 27-byte Galmet layout carries Zone-1 target directly at byte 6."""
    status = decode_atw_status(GALMET_ATW_STATUS_FRAMES[name])

    assert status.t5s_def == expected_target
    assert status.set_temperature == 44


@pytest.mark.parametrize(
    "body",
    [
        _bytes(
            "01,05,15,a0,03,03,23,1e,2c,30,37,19,19,05,37,19,19,05,"
            "3c,22,3c,14,2c,00,e0,03,03"
        ),
        _bytes(
            "01,05,15,a0,03,03,1c,1e,2c,30,37,19,19,05,37,19,19,05,"
            "3c,22,3c,14,2c,00,e0,03,03"
        ),
        _bytes(
            "01,04,15,a0,03,03,1c,1e,2c,30,37,19,19,05,37,19,19,05,"
            "3c,22,3c,14,2c,00,e0,03,03"
        ),
    ],
)
def test_galmet_atw_does_not_invent_compressor_telemetry(body):
    """Validated Galmet frames cannot support a running/frequency value."""
    status = decode_atw_status(body)

    assert status.comp_running is None
    assert status.comp_frq is None


@pytest.mark.parametrize(
    ("name", "target", "dhw_set", "tank"),
    [("issue132", 33.0, 50, 46.0), ("unit2", 35.0, 60, 58.0)],
)
def test_nordis_27_byte_status_uses_validated_27_byte_layout(name, target, dhw_set, tank):
    """NØRDIS 27-byte frames decode like Galmet despite a different tail (#132)."""
    status = decode_atw_status(NORDIS_ATW_STATUS_FRAMES[name])

    assert status.mode_name == "Heat"
    assert status.t5s_def == target
    assert status.set_temperature == dhw_set
    assert status.box_bottom_temp == tank
    assert status.error_code == 0
    assert status.comp_running is None
    assert status.comp_frq is None


def test_nordis_27_byte_status_zone1_off_when_power_bit_clear():
    """Bit 0 of byte[1] is Zone-1 power on the 27-byte layout."""
    body = bytearray(NORDIS_ATW_STATUS_FRAMES["unit2"])
    body[1] = 0x0C

    assert decode_atw_status(bytes(body)).mode_name == "Off"


def test_25_byte_atw_frames_decode_via_c3_basic_layout():
    """All valid C3Basic 171H120F frames use Zone-1 power and cap_water selector."""
    body = ATW_25_BYTE_STATUS_FRAMES["kaisai"]
    status = decode_atw_status(body)

    # Kaisai [2]=0x11 has zone1_water_temp=True -> body[6] (35 °C), zone1_power=False.
    assert status.t5s_def == float(body[6])
    assert status.mode_name == "Off"
    assert status.comp_running is None
    assert status.comp_frq is None


def test_25_byte_rotenso_frame_decodes_zone1_power_and_water_target():
    """Rotenso [2]=0x15 (#124): Zone-1 power + zone1_water_temp selects body[6]."""
    body = ATW_25_BYTE_STATUS_FRAMES["rotenso"]
    status = decode_atw_status(body)

    assert status.t5s_def == float(body[6])
    assert status.mode_name == "Heat"
    assert status.comp_running is None


@pytest.mark.parametrize("mask", [0x05, 0x11, 0x13, 0x73])
def test_other_25_byte_capability_masks_decode_zone1_power_and_setpoint(mask):
    body = bytearray(ATW_25_BYTE_STATUS_FRAMES["rotenso"])
    body[2] = mask
    status = decode_atw_status(bytes(body))

    assert status.mode_name == "Heat"
    expected_target = float(body[6]) if (mask & 0x10) else body[9] / 2
    assert status.t5s_def == expected_target
    assert status.comp_running is None


def test_atw_profile_applied_to_status_object():
    """The ATW adapter decode_status re-decodes the frame via the ATW layout."""
    std = decode_its_status(ATW_FRAMES["state1"])
    # The STANDARD decode misreads this frame.
    assert std.error_code == 128
    assert std.set_temperature == 3

    atw = get_adapter(ModelProfile.ATW).decode_status(std)
    # Mode is Off because Italtherm state1 has zone1_power=False (body[4]=3 Heat).
    assert atw.mode_name == "Off"
    assert atw.set_temperature == 50
    assert atw.t5s_def == 21.0
    assert atw.box_bottom_temp == 46.0
    assert atw.error_code == 0
    assert atw.comp_running is None


def test_atw_tank_temp_routed_to_th_temp_not_twin_temp():
    """For ATW the DHW tank reading (byte[22]) surfaces on ``th_temp``.

    ``th_temp`` backs the "DHW Tank Temperature" sensor. ``twin_temp`` (the
    "Water Inlet Temperature" sensor) must be left honest — these units have no
    real inlet reading — so the override must NOT populate it.
    """
    sensors = decode_its_sensors(bytes([0x02]) + bytes(48))
    status = decode_atw_status(ATW_FRAMES["state1"])
    out = get_adapter(ModelProfile.ATW).decode_sensors(sensors, status)
    assert out.th_temp == 46.0
    # Water Inlet stays untouched (None/0); never the tank value.
    assert out.twin_temp != 46.0
    assert out.twin_temp == sensors.twin_temp


def test_atw_placeholder_sensors_are_unavailable():
    """A documented ATW template is not live sensor telemetry (issue #38)."""
    sensors = decode_its_sensors(ATW_PLACEHOLDER_SENSORS_BODY)
    status = decode_atw_status(ATW_FRAMES["state1"])

    out = get_adapter(ModelProfile.ATW).decode_sensors(sensors, status)

    assert out.th_temp == 46.0  # Proven status-derived DHW tank temperature.
    assert out.t4_temp is None
    assert out.twin_temp is None
    assert out.twout_temp is None
    assert out.odu_current is None
    assert out.odu_voltage is None


@pytest.mark.parametrize("name", list(ATW_TEMPLATE_SENSOR_VARIANTS))
def test_atw_template_sensor_variants_are_unavailable(name):
    """Repeated ``03,<c>`` group templates are not telemetry (#123, #124, #132)."""
    sensors = decode_its_sensors(ATW_TEMPLATE_SENSOR_VARIANTS[name])
    status = decode_atw_status(NORDIS_ATW_STATUS_FRAMES["unit2"])

    out = get_adapter(ModelProfile.ATW).decode_sensors(sensors, status)

    assert out.th_temp == 58.0
    for field in ("t4_temp", "t2_temp", "twin_temp", "twout_temp", "t1_temp"):
        assert getattr(out, field) is None
    assert out.odu_current is None
    assert out.odu_voltage is None


@pytest.mark.parametrize(
    "body",
    [
        # Group constants differ.
        _bytes(
            "02,00,03,1e,00,00,00,00,03,28,00,00,00,00,03,1e,00,00,00,00,"
            "03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00"
        ),
        # Idle slot tag (0x05) is not an allowed idle mode tag (0x02/0x03).
        _bytes(
            "02,00,03,1e,00,00,00,00,05,1e,00,00,00,00,03,1e,00,00,00,00,"
            "03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00"
        ),
        # More than two distinct idle headers even with an active slot.
        _bytes(
            "02,00,03,19,00,00,00,00,03,28,07,1e,00,00,02,0c,00,00,00,00,"
            "03,20,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00"
        ),
        # Disallowed tag byte (0x04) in a schedule slot.
        _bytes(
            "02,00,04,19,00,00,00,00,03,28,07,1e,00,00,02,0c,00,00,00,00,"
            "02,0c,00,00,00,00,02,0c,00,00,00,00,02,0c,00,00,00,00"
        ),
        # Fewer than six groups.
        _bytes("02,00,03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00"),
        # Trailing bytes that are not a whole group.
        ATW_PLACEHOLDER_SENSORS_BODY + bytes([0x03, 0x1E, 0x00]),
        # Active schedule shape with out-of-range hour (25:00) is not a schedule.
        _bytes(
            "02,0a,03,28,19,00,0c,00,05,36,16,00,06,00,03,28,0c,00,10,00,"
            "05,34,11,00,14,00,03,28,16,00,05,00,03,28,00,00,00,00"
        ),
        # Slot mask byte above the 6-slot range (0x40).
        _bytes(
            "02,40,03,28,05,00,0c,00,05,36,16,00,06,00,03,28,0c,00,10,00,"
            "05,34,11,00,14,00,03,28,16,00,05,00,03,28,00,00,00,00"
        ),
    ],
)
def test_atw_sensor_frames_outside_template_shape_are_preserved(body):
    """Only frames made entirely of the repeated group are treated as templates."""
    assert atw_sensors_are_placeholder(body) is False


def test_atw_non_placeholder_sensors_are_preserved():
    """Only the confirmed non-telemetry template is suppressed (issue #38)."""
    sensors = decode_its_sensors(bytes([0x02]) + bytes([0x23] * 48))
    status = decode_atw_status(ATW_FRAMES["state1"])

    out = get_adapter(ModelProfile.ATW).decode_sensors(sensors, status)

    assert out.t4_temp == 0.0
    assert out.twin_temp == 0.0
    assert out.odu_voltage == 35
    assert out.th_temp == 46.0


def test_atw_placeholder_keeps_raw_evidence_but_suppresses_all_sensor_entities():
    """Diagnostics retain the frame while every template-derived entity is honest."""
    sensors = decode_its_sensors(ATW_PLACEHOLDER_SENSORS_BODY)
    out = get_adapter(ModelProfile.ATW).decode_sensors(
        sensors,
        decode_atw_status(ATW_FRAMES["state1"]),
    )

    assert out.raw_body == ATW_PLACEHOLDER_SENSORS_BODY
    assert out.tf_temp is None
    assert out.tp_temp is None
    assert out.t3_temp is None
    assert out.t2_temp is None
    assert out.t2b_temp is None
    assert out.t1_temp is None


# Kanion S10kW-1N (#341): 75-byte 0x02 template with two schedule-like slots.
KANION_ATW_PLACEHOLDER_SENSORS_BODY = _bytes(
    "02,00,03,1e,0d,00,0f,00,03,1e,07,00,16,00,03,1e,00,00,00,00,03,1e,00,00,"
    "00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,00,03,1e,00,00,00,00,03,1e,00,"
    "00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,00,00,00,03,1e,00,"
    "00,00,00"
)


@pytest.mark.parametrize(
    "body",
    [
        ATW_PLACEHOLDER_SENSORS_BODY,
        KANION_ATW_PLACEHOLDER_SENSORS_BODY,
        NORDIS_75_BYTE_SCHEDULE,
        *ATW_TEMPLATE_SENSOR_VARIANTS.values(),
    ],
)
def test_atw_placeholder_decodes_no_field_from_the_template(body):
    """No ITSSensors field comes from a 0x02 template (#341).

    Before #341 the template set the firmware versions (device ``sw_version``
    "2000-00-00 v0") and diagnostics-only fields (water flow, DC values, online
    unit count); it could also set the legacy Silent/Boost flags.
    """
    assert atw_sensors_are_placeholder(body) is True
    status = decode_atw_status(ATW_FRAMES["state1"])
    out = get_adapter(ModelProfile.ATW).decode_sensors(
        decode_its_sensors(body), status
    )

    expected = dataclasses.replace(
        ITSSensors(), raw_body=body, th_temp=status.box_bottom_temp
    )
    assert out == expected
    state = make_state(status, out, sn8=ATW_SN8)
    assert state.odu_firmware_version is None


@pytest.mark.parametrize("name", list(ATW_FRAMES))
def test_atw_dhw_tank_sensor_value_fn_returns_tank_temp(name):
    """The ``dhw_tank`` sensor ``value_fn`` (th_temp) returns the tank temp."""
    from custom_components.iletcomfort.sensor import SENSOR_DESCRIPTIONS

    _, _, tank = ATW_EXPECTED[name]
    sensors = decode_its_sensors(bytes([0x02]) + bytes(48))
    status = decode_atw_status(ATW_FRAMES[name])
    out = get_adapter(ModelProfile.ATW).decode_sensors(sensors, status)

    state = make_state(status, out, sn8=ATW_SN8)
    dhw = next(d for d in SENSOR_DESCRIPTIONS if d.key == "dhw_tank")
    assert dhw.value_fn(state) == tank
    # The Water Inlet sensor must not carry the tank value.
    water_inlet = next(d for d in SENSOR_DESCRIPTIONS if d.key == "water_inlet")
    assert water_inlet.value_fn(state) != tank


# ---------------------------------------------------------------------------
# AQUAPURA water temperature source (issue #12)
# ---------------------------------------------------------------------------

# Representative AQUAPURA status frame: byte[17] = 0x4b → 75 → 75-35 = 40.0 °C
# is box_bottom_temp (water tank temp shown by the app). twin_temp source bytes
# are the 0x23 null-fill that decodes to 0 °C — the bug being fixed.
def _aquapura_status_body() -> bytes:
    body = bytearray([0x23] * 50)
    body[0] = 0x01
    body[17] = 0x4b  # status byte[17] = box_bottom_temp raw → 40.0 °C
    return bytes(body)


def _aquapura_sensors_body() -> bytes:
    # twin_temp = sensors byte[24] (d+23 region); 0x23 → 0x23-0x23... arranged
    # so twin_temp decodes to 0 °C. t4_temp byte[22]=0x36 → 19 °C (sanity).
    body = bytearray([0x23] * 50)
    body[0] = 0x02
    body[22] = 0x36  # t4_temp raw 0x36 = 54 → 19 °C
    body[25] = 0x23  # twin_temp raw 0x23 = 35 → 0.0 °C
    return bytes(body)


def test_aquapura_tank_temp_from_box_bottom_temp_on_th_temp():
    """AQUAPURA tank temp must source box_bottom_temp and surface on th_temp.

    The "DHW Tank Temperature" sensor reads ``th_temp``; ``twin_temp`` (Water
    Inlet) must stay honest — this model has no real inlet reading.
    """
    status = decode_its_status(_aquapura_status_body())
    sensors = decode_its_sensors(_aquapura_sensors_body())

    # Baseline: twin_temp decodes to 0 while box_bottom_temp holds 40 °C.
    assert sensors.twin_temp == 0.0
    assert status.box_bottom_temp == 40.0

    out = get_adapter(ModelProfile.AQUAPURA).decode_sensors(sensors, status)
    assert out.th_temp == 40.0
    # Water Inlet left honest: not populated with the tank value, and unknown
    # (not 0.0 °C) because the whole body[23..27] block is 0x23 null-fill.
    assert out.twin_temp is None


def test_aquapura_ambient_unchanged():
    """The AQUAPURA override must not disturb the (already-correct) ambient temp."""
    status = decode_its_status(_aquapura_status_body())
    sensors = decode_its_sensors(_aquapura_sensors_body())
    out = get_adapter(ModelProfile.AQUAPURA).decode_sensors(sensors, status)
    assert out.t4_temp == 19.0


def test_aquapura_51byte_lua_layout_fixes():
    """Verify AQUAPURA 51-byte status & sensor fixes (T_0000_C3_171000AU.lua)."""
    adapter = get_adapter(ModelProfile.AQUAPURA)

    # Real #12 standby frame: body[42]=0x02 (standby), body[43]=0x00 (0 Hz),
    # body[2]=0x02 (DHW), body[50]=0x00 (pumps off), 0x02 body[4..5]=0x0002 (2h IBH1).
    s01 = bytes.fromhex(
        "010102506e375a371426372528000000004b283a37002637003a00000000000000000000"
        "01e000000000020000000352000000"
    )
    s02 = bytes.fromhex(
        "02010000000200000000000001000000121200000035362323232323000000002cc11d2c"
        "c11d2f331e00000000000000000000"
    )
    status = adapter.decode_status(decode_its_status(s01))
    sensors = adapter.decode_sensors(decode_its_sensors(s02), status)
    assert status.comp_frq == 0  # not 512 Hz
    assert status.fan_speed_rpm == 0
    assert status.comp_run_minutes == 0
    assert status.comp_running is False
    assert status.pump_outdoor is False
    assert status.mode_name == "DHW"
    assert status.error_code == 0
    assert sensors.ibh1_total_run_hours == 2
    assert sensors.suction_temp == 18.0

    # Real running frame: body[16]=0x80 (compSta), body[43]=0x27 (39 Hz),
    # body[50]=0x01 (pumpOSta), 0x02 body[28]=0x00 (0 A), body[29..30]=0x00dd (221 V).
    r01 = bytes.fromhex(
        "010100454b2d3f370f23372528c0000080232d3f37002337003f000000000000012c0000"
        "00680a9604060027000000a8000001"
    )
    r02 = bytes.fromhex(
        "0201000000000000000000000102001b411000010033383f624344ef0000dd0031370c31"
        "370c31370700000172000000000000"
    )
    rstatus = adapter.decode_status(decode_its_status(r01))
    rsensors = adapter.decode_sensors(decode_its_sensors(r02), rstatus)
    assert rstatus.comp_frq == 39
    assert rstatus.fan_speed_rpm == 300
    assert rstatus.comp_run_minutes == 0
    assert rstatus.comp_running is True
    assert rstatus.pump_outdoor is True
    assert rstatus.force_heat_valid is True
    assert rstatus.mute_valid is True
    assert rsensors.odu_current == 0.0
    assert rsensors.odu_voltage == 221
    assert rsensors.suction_temp == 16.0

    # Error code is body[15], enable flags are body[24] (never report enable as fault).
    # 0xFFFF in body[32..33] / body[34..35] stays unknown (None).
    fault_body = bytearray(s01)
    fault_body[15] = 0x12
    fault_body[24] = 0x80
    fault_body[32:36] = b"\xff\xff\xff\xff"
    fstatus = adapter.decode_status(decode_its_status(fault_body))
    assert fstatus.error_code == 0x12
    assert fstatus.enable_flags_1 == 0x80
    assert fstatus.fan_speed_rpm is None
    assert fstatus.comp_run_minutes is None

    # Live non-zero compRunTim in body[34..35] (u16 BE).
    run_body = bytearray(r01)
    run_body[34:36] = (45).to_bytes(2, "big")
    run_status = adapter.decode_status(decode_its_status(run_body))
    assert run_status.comp_run_minutes == 45


def test_aquapura_51byte_write_preserves_dhw_mode_bounds_and_echo_bytes():
    """Verify AQUAPURA SET frame echoes true offsets, enable flags, and DHW mode (Lua L7539)."""
    from custom_components.iletcomfort.api import ApiError
    from custom_components.iletcomfort.commands import SetTargetTemperatureCommand
    from custom_components.iletcomfort.protocols.aquapura import encode_aquapura_set
    from custom_components.iletcomfort.protocols.write import WriteContext

    # Real #12 frame: body[2]=0x02 (DHW), body[4]=0x6e (max 75C), body[5]=0x37 (min 20C),
    # body[18]=0x28 (ptcTemp), body[19]=0x3a (trValue), body[20]=0x37 (sterilizeHour),
    # body[21]=0x00, body[22]=0x26, body[23]=0x37, body[25]=0x3a (workTempLimit).
    body = bytearray.fromhex(
        "010102506e375a371426372528000000004b283a37002637003a00000000000000000000"
        "01e000000000020000000352000000"
    )
    body[24] = 0x90  # sterilizeEn (0x80) | openPTC (0x10)
    body[26:31] = bytes([0x34, 0x25, 0x34, 0x2a, 0x01])  # vacation start/end/mode

    adapter = get_adapter(ModelProfile.AQUAPURA)
    status = adapter.decode_status(decode_its_status(bytes(body)))
    assert adapter.climate_temp_bounds(status, None) == (20.0, 75.0)

    plan = adapter.plan_write(
        SetTargetTemperatureCommand(50),
        WriteContext(status=status),
    )
    frame_hex = plan.resolve(bytes(body))
    frame = bytes.fromhex(frame_hex)
    assert len(frame) == 62
    assert frame[12] == 0x02  # DHW preserved, NOT corrupted to Cool (0x03)
    assert frame[13] == 50 + 35  # 50 °C accepted within live 20–75 °C bounds
    assert frame[14] == 0x28  # ptcTemp from body[18], NOT t5sMin (0x37)
    assert frame[15] == 0x3A  # trValue from body[19], NOT t5sDef (0x5a)
    assert frame[16] == 0x37  # sterilizeHour from body[20]
    assert frame[17] == 0x00  # sterilizeMinute from body[21]
    assert frame[18] == 0x26  # sterilizeTs from body[22]
    assert frame[19] == 0x37  # sterilizeCycle from body[23]
    assert frame[20:25] == bytes([0x34, 0x25, 0x34, 0x2a, 0x01])  # vacation dates/mode
    assert frame[27] == 0x90  # enable flags from body[24] preserved, NOT zeroed
    assert frame[28] == 0x3A  # heatPumpWorkTempLimit from body[25]
    assert frame[61] == (~sum(frame[1:61]) + 1) & 0xFF

    # Out-of-range temperature rejected against live bounds (20-75 °C).
    with pytest.raises(ValueError, match="20-75C"):
        encode_aquapura_set(bytes(body), temperature=80)

    # Auto mode (5) refused when no explicit mode is requested.
    auto_body = bytearray(body)
    auto_body[2] = 5
    with pytest.raises(ApiError, match="Auto mode"):
        encode_aquapura_set(bytes(auto_body), temperature=50)


# ---------------------------------------------------------------------------
# KJRH-120L decode (sn8 17100003, issues #21 / #5)
# ---------------------------------------------------------------------------
#
# Real STATUS (0x01) frame — device Off, app shows DHW setpoint 60 °C. The
# STANDARD decoder misreads this 95-byte frame and emits garbage:
#   set_temperature=66, t5s_def=-35, error_code=1 (fake fault),
#   comp_running=True (it's Off), total_kwh=1340, comp_frq=6425, sensors -35.
# decode_kjrh120l_status surfaces only the CONFIRMED fields:
#   - power/mode from body[10] (0x00 → Off; non-zero → On/Heat). body[2] stays
#     0x00 even when the unit is on, so it is NOT the power byte (issue #35).
#   - DHW setpoint from body[15] (direct °C; 0x3c → 60), surfaced via t5s_def so
#     the climate target_temperature reads it.
#   - error_code = None, comp_running = None (unknown, #319/#231); everything
#     else left at defaults.
#
# This is the OFF capture: body[10] = 0x00, setpoint body[15] = 0x3c (60 °C).
KJRH120L_STATUS_BODY = _bytes(
    "01,fe,00,00,00,42,00,56,00,00,00,03,41,1e,30,3c,00,00,00,00,00,00,01,"
    "00,01,00,00,00,01,00,00,00,00,00,01,02,02,4b,23,19,05,37,19,19,05,3c,"
    "22,46,14,13,00,01,01,02,03,01,01,e7,2f,ff,ff,ff,ff,ff,ff,ff,ff,ff,ff,"
    "ff,30,ff,ff,ff,ff,00,00,00,01,00,00,00,00,00,17,07,14,0f,20,00,00,00,"
    "00,00,ff"
)

# Real ON capture — body[10] = 0x01 (the only state byte that flips vs the OFF
# frame besides the setpoint and timestamp tail), setpoint body[15] = 0x41 (65).
KJRH120L_STATUS_BODY_ON = _bytes(
    "01,fe,00,00,00,42,00,56,00,00,01,03,41,1e,30,41,00,00,00,00,00,00,01,"
    "00,01,00,00,00,01,00,00,00,00,00,01,02,02,4b,23,19,05,37,19,19,05,3c,"
    "22,46,14,13,00,01,01,02,03,01,01,e7,2f,ff,ff,ff,ff,ff,ff,ff,ff,ff,ff,"
    "ff,30,ff,ff,ff,ff,00,00,00,01,00,00,00,00,00,17,07,14,0f,20,00,00,00,"
    "00,00,ff"
)

# Real SENSORS (0x02) frame — static/cached; carries NO live temps. Water and
# outdoor temps never appear in any byte across states, so they are not
# decodable for this model and must be suppressed (left None / unavailable).
KJRH120L_SENSORS_BODY = _bytes(
    "02,fe,00,46,00,9f,00,5a,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,"
    "00,00,00,00,00,00,00,00,32,00,00,00,00,00,00,00,00,01,41,13,00,00,00,"
    "32,14,00,ff"
)


def test_kjrh120l_status_surfaces_confirmed_setpoint_only():
    """The KJRH-120L status decode surfaces only confirmed fields (setpoint 60)."""
    status = decode_kjrh120l_status(KJRH120L_STATUS_BODY)

    # body[10] = power (0x00 → Off → mode 0).
    assert status.mode == 0
    assert status.mode_name == "Off"
    # body[15] = DHW setpoint, direct °C (0x3c = 60). Surfaced via t5s_def so the
    # climate target_temperature (t5s_def if not None) shows 60.0.
    assert status.t5s_def == 60.0
    assert status.set_temperature == 60
    # STANDARD's error_code=1 is a misread. No fault byte is mapped, so the
    # code is unknown, not 0 (#319). No compressor-running signal is confirmed
    # in this frame, so it is unknown, not False.
    assert status.error_code is None
    assert status.comp_running is None
    # raw_body preserved.
    assert status.raw_body == bytes(KJRH120L_STATUS_BODY)
    # The bogus fields the STANDARD decode produced must NOT be populated.
    assert status.total_kwh is None
    assert status.comp_frq is None
    # body[24] == 1 (dhw_enable) and body[49] == 0x13 -> (19 + 60) = 79.0 °C (#131).
    assert status.box_bottom_temp == 79.0
    assert status.tr_temperature is None
    assert status.ptc_temperature is None
    assert status.exv_drg is None
    assert status.comp_total_run_hours is None
    assert status.pressure_h is None
    assert status.pressure_l is None


def test_kjrh120l_status_setpoint_tracks_body15():
    """body[15] is THE setpoint: 0x41 → 65 °C in an earlier captured state."""
    body = bytearray(KJRH120L_STATUS_BODY)
    body[15] = 0x41
    status = decode_kjrh120l_status(bytes(body))
    assert status.t5s_def == 65.0
    assert status.set_temperature == 65


def test_kjrh120l_dual_variant_splits_zone1_and_dhw_setpoints():
    """Validated dual-unit frame maps body[12] to Zone-1 and body[15] to DHW."""
    body = bytearray(KJRH120L_STATUS_BODY_ON)
    body[8] = 0x01
    body[9] = 0x01
    body[12] = 19
    body[15] = 51

    status = decode_kjrh120l_status(body)

    assert status.t5s_def == 19.0
    assert status.set_temperature == 19
    assert status.kjrh120l.dhw_setpoint == 51.0


def test_kjrh120l_status_power_off_from_body10():
    """OFF capture: body[10] == 0x00 → mode 0 / "Off" (climate hvac OFF)."""
    status = decode_kjrh120l_status(KJRH120L_STATUS_BODY)
    assert status.mode == 0
    assert status.mode_name == "Off"


def test_kjrh120l_status_power_on_from_body10():
    """ON capture: body[10] == 0x01 → non-off heating mode so HA shows it on.

    mode 1 maps to HVACMode.HEAT in climate.py (_QUERY_MODE_TO_HVAC), which is a
    non-off state — this is what makes the climate card read ON and the Off
    button usable. body[15] = 0x41 → 65 °C setpoint in this capture.
    """
    status = decode_kjrh120l_status(KJRH120L_STATUS_BODY_ON)
    assert status.mode == 1
    assert status.mode != 0  # explicitly NOT off
    assert status.mode_name == "Heat"
    assert status.t5s_def == 65.0
    assert status.set_temperature == 65
    # Power-on is not a compressor-running signal; none is confirmed, so unknown.
    assert status.comp_running is None
    assert status.error_code is None


def test_kjrh120l_status_power_byte_is_body10_not_body2():
    """body[2] stays 0x00 in both captures; only body[10] flips with power."""
    assert KJRH120L_STATUS_BODY[2] == 0x00
    assert KJRH120L_STATUS_BODY_ON[2] == 0x00
    assert KJRH120L_STATUS_BODY[10] == 0x00
    assert KJRH120L_STATUS_BODY_ON[10] == 0x01
    assert decode_kjrh120l_status(KJRH120L_STATUS_BODY).mode == 0
    assert decode_kjrh120l_status(KJRH120L_STATUS_BODY_ON).mode == 1


def test_kjrh120l_status_short_frame_is_safe():
    """A frame too short to carry body[15]/body[10] decodes safe, no crash."""
    status = decode_kjrh120l_status(bytes([0x01, 0x00]))
    assert status.error_code is None
    assert status.t5s_def is None
    # Defaults to Off when the power byte is absent.
    assert status.mode == 0


def test_kjrh120l_temp_range_is_20_to_70():
    """Setpoint clamp widened to the app-allowed 20–70 °C (issue #35)."""
    assert KJRH120L_TEMP_MIN == 20
    assert KJRH120L_TEMP_MAX == 70


def test_kjrh120l_profile_applied_to_status_object():
    """The KJRH-120L adapter decode_status re-decodes the frame via the KJRH layout."""
    std = decode_its_status(KJRH120L_STATUS_BODY)
    # Confirm the STANDARD decode misreads this frame (the garbage being fixed).
    assert std.set_temperature == 66
    assert std.t5s_def == -35.0
    assert std.error_code == 1
    assert std.comp_running is True
    assert std.total_kwh == 1340
    assert std.comp_frq == 6425

    kjrh = get_adapter(ModelProfile.KJRH120L).decode_status(std)
    assert kjrh.mode_name == "Off"
    assert kjrh.t5s_def == 60.0
    assert kjrh.set_temperature == 60
    assert kjrh.error_code is None
    assert kjrh.comp_running is None
    assert kjrh.ibh_running is None
    assert kjrh.total_kwh is None
    assert kjrh.comp_frq is None
    assert kjrh.box_bottom_temp == 79.0


def test_kjrh120l_climate_target_temperature_shows_setpoint():
    """climate target_temperature (t5s_def if not None) shows the DHW setpoint."""
    status = decode_kjrh120l_status(KJRH120L_STATUS_BODY)
    target = status.t5s_def if status.t5s_def is not None else float(status.set_temperature)
    assert target == 60.0


def test_kjrh120l_sensors_temps_suppressed_except_confirmed_outdoor():
    """Unmapped sensors-frame temps stay None while body[57] surfaces t4_temp.

    The 0x02 sensors frame is static/cached, so its fields are suppressed; the
    confirmed outdoor ambient temperature from status body[57] (raw - 196;
    #148/#142/#136/#119) is routed into ``t4_temp``.
    """
    sensors = decode_its_sensors(KJRH120L_SENSORS_BODY)
    status = decode_kjrh120l_status(KJRH120L_STATUS_BODY)
    out = get_adapter(ModelProfile.KJRH120L).decode_sensors(sensors, status)

    assert out.t3_temp is None
    # KJRH120L_STATUS_BODY[57] = 0xe7 (231) → 231 - 196 = 35.0 °C
    assert out.t4_temp == 35.0
    assert out.t2_temp is None
    assert out.t2b_temp is None
    assert out.twin_temp is None
    assert out.twout_temp is None
    assert out.t1_temp is None
    # raw_body preserved.
    assert out.raw_body == sensors.raw_body


@pytest.mark.parametrize(
    ("raw_t4", "expected"),
    [
        (0xD0, 12.0),  # #148 Snapshot A (fullQuery t4=12)
        (0xCC, 8.0),   # #148 Snapshot B (fullQuery t4=8)
        (0xCE, 10.0),  # #142 Inventor MX290-10S & #136 Mundoclima (app 10 °C)
        (0xCD, 9.0),   # #119 Airwell Wellea 07:12
        (0xD9, 21.0),  # #119 Airwell Wellea 10:25
        (0xBF, -5.0),  # sub-zero outdoor temp (-5 °C)
        (0xFF, None),  # disconnected/fill sentinel
        (0x00, None),  # zero-fill outside plausible range
    ],
)
def test_kjrh120l_outdoor_temp_from_status_body57(raw_t4, expected):
    body = bytearray(KJRH120L_STATUS_BODY)
    body[57] = raw_t4
    status = decode_kjrh120l_status(bytes(body))
    sensors = get_adapter(ModelProfile.KJRH120L).decode_sensors(
        decode_its_sensors(KJRH120L_SENSORS_BODY),
        status,
    )

    assert status.kjrh120l.outdoor_temp == expected
    assert sensors.t4_temp == expected


def test_kjrh120l_short_status_leaves_outdoor_temp_none():
    status = decode_kjrh120l_status(KJRH120L_STATUS_BODY[:57])
    sensors = get_adapter(ModelProfile.KJRH120L).decode_sensors(
        decode_its_sensors(KJRH120L_SENSORS_BODY),
        status,
    )

    assert kjrh120l_status(status).outdoor_temp is None
    assert sensors.t4_temp is None


# ---------------------------------------------------------------------------
# STANDARD regression — unknown / None sn8 must decode exactly as before
# ---------------------------------------------------------------------------

# Reuse the real MSC-70D2N8-A frames (issue #11) already pinned in test_api.py.
ISSUE_11_STATUS_BODY = _bytes(
    "01,01,01,42,4b,2d,3f,37,0f,23,37,25,28,c0,00,00,80,23,2d,3f,37,00,"
    "23,37,00,3f,00,00,00,00,00,00,01,c2,00,00,01,00,0a,dc,04,e2,00,33,"
    "00,00,00,16,00,00,01"
)
ISSUE_11_SENSORS_BODY = _bytes(
    "02,01,00,00,00,00,00,00,00,00,00,00,01,02,00,29,49,12,00,01,00,33,"
    "3e,41,69,40,42,ef,04,00,eb,03,31,37,0c,31,37,0c,31,67,23,00,00,01,"
    "72,00,00,00,00,00,00"
)


def test_standard_profile_status_applies_51byte_lua_layout():
    """STANDARD profile applies 51-byte Lua offsets and leaves shorter frames unchanged."""
    legacy = decode_its_status(ISSUE_11_STATUS_BODY)
    out = get_adapter(ModelProfile.STANDARD).decode_status(legacy)
    assert out.mode == 1
    assert out.mode_name == "Heat"
    assert out.status_flags_raw == 0x80
    assert out.comp_running is True
    assert out.comp_frq == 51
    assert out.fan_speed_rpm == 450
    assert out.comp_run_minutes == 0
    assert out.pump_outdoor is True
    assert out.error_code == 0

    short_legacy = decode_its_status(ISSUE_11_STATUS_BODY[:20])
    assert get_adapter(ModelProfile.STANDARD).decode_status(short_legacy) is short_legacy


@pytest.mark.parametrize("sn8", [None, "", "UNKNOWN8", "00000000"])
def test_standard_profile_sensors_apply_51byte_lua_layout_for_unknown_sn8(sn8):
    """An unknown/None sn8 resolves to STANDARD and applies 51-byte sensor offsets."""
    profile = resolve_profile(sn8)
    status = decode_its_status(ISSUE_11_STATUS_BODY)
    sensors = decode_its_sensors(ISSUE_11_SENSORS_BODY)
    out = get_adapter(profile).decode_sensors(sensors, status)
    assert out.twin_temp == sensors.twin_temp
    assert out.odu_current == 4.0
    assert out.odu_voltage == 235
    assert out.suction_temp == 18.0


def test_query_status_standard_path_unchanged_with_unknown_sn8():
    """query_status with an unknown sn8 returns the identical legacy decode."""
    client = _make_client()
    with patch_send(client, _c3_frame(ISSUE_11_STATUS_BODY)):
        std = client.query_status("APPL1")
        with_sn8 = client.query_status("APPL1", sn8="UNKNOWN8")

    assert with_sn8.set_temperature == std.set_temperature
    assert with_sn8.error_code == std.error_code
    assert with_sn8.comp_running == std.comp_running


def test_query_status_atw_routes_through_atw_layout():
    """query_status with the ATW sn8 applies the ATW status layout."""
    client = _make_client()
    with patch_send(client, _c3_frame(ATW_FRAMES["state1"])):
        status = client.query_status("APPL1", sn8=ATW_SN8)

    assert status.set_temperature == 50
    assert status.t5s_def == 21.0
    assert status.box_bottom_temp == 46.0
    assert status.error_code == 0
    assert not status.comp_running


# Small context-manager helper to patch send_hex_command without importing
# unittest.mock at module top (keeps the import block focused on the SUT).
def patch_send(client, return_value):
    from unittest.mock import patch

    return patch.object(client, "send_hex_command", return_value=return_value)


# ---------------------------------------------------------------------------
# KJRH-120L Zone 1 setpoint, run mode and Zone 1 power (app capture 2026-11-12
# and 2026-11-14)
# ---------------------------------------------------------------------------

from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A, KJRH120L_SNAPSHOT_B  # noqa: E402


def _with(body: bytes, **index_values: int) -> bytes:
    out = bytearray(body)
    for key, value in index_values.items():
        out[int(key.lstrip("b"))] = value
    return bytes(out)


def test_kjrh120l_zone1_builders_match_app_capture():
    from custom_components.iletcomfort.protocols.kjrh120l import (
        build_kjrh120l_run_mode,
        build_kjrh120l_zone1_power,
        build_kjrh120l_zone1_setpoint,
        KJRH120L_RUN_MODE_COOL,
        KJRH120L_RUN_MODE_HEAT,
    )

    assert build_kjrh120l_zone1_setpoint(51) == "00040133ff"
    assert build_kjrh120l_zone1_setpoint(63) == "0004013fff"
    assert build_kjrh120l_zone1_setpoint(50) == "00040132ff"
    assert build_kjrh120l_run_mode(KJRH120L_RUN_MODE_COOL, 50) == "00030102ff00040132ff"
    assert build_kjrh120l_run_mode(KJRH120L_RUN_MODE_HEAT, 50) == "00030103ff00040132ff"
    assert build_kjrh120l_zone1_power(True) == "00000101ff"
    assert build_kjrh120l_zone1_power(False) == "00000100ff"


@pytest.mark.parametrize("value", [-1, 256, 1000, 50.5, True, None, "50"])
def test_kjrh120l_zone1_setpoint_builder_rejects_values_outside_one_byte(value):
    from custom_components.iletcomfort.protocols.kjrh120l import build_kjrh120l_zone1_setpoint

    with pytest.raises(ValueError):
        build_kjrh120l_zone1_setpoint(value)


@pytest.mark.parametrize(
    ("run_mode", "setpoint"),
    [(1, 50), (0, 50), (4, 50), (256, 50), (2, 256), (3, -1), (3, None)],
)
def test_kjrh120l_run_mode_builder_rejects_uncaptured_modes_and_bad_setpoints(
    run_mode, setpoint
):
    from custom_components.iletcomfort.protocols.kjrh120l import build_kjrh120l_run_mode

    with pytest.raises(ValueError):
        build_kjrh120l_run_mode(run_mode, setpoint)


@pytest.mark.parametrize("value", [None, 1, 0, "on"])
def test_kjrh120l_zone1_power_builder_requires_bool(value):
    from custom_components.iletcomfort.protocols.kjrh120l import build_kjrh120l_zone1_power

    with pytest.raises(ValueError):
        build_kjrh120l_zone1_power(value)


def test_kjrh120l_decode_snapshot_a_zone1_fields():
    from custom_components.iletcomfort.protocols.kjrh120l import kjrh120l_zone1_range

    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)

    assert status.kjrh120l.zone1_power is True
    assert status.kjrh120l.run_mode == 3
    assert status.kjrh120l.zone1_setpoint == 50.0
    assert status.kjrh120l.zone1_heat_max == 75
    assert status.kjrh120l.zone1_heat_min == 35
    assert status.kjrh120l.zone1_cool_max == 25
    assert status.kjrh120l.zone1_cool_min == 5
    assert kjrh120l_zone1_range(status) == (35, 75)
    assert kjrh120l_zone1_range(status, 2) == (5, 25)
    # Existing fields keep their behaviour: dual gate holds, DHW is body[15].
    assert status.t5s_def == 50.0
    assert status.kjrh120l.dhw_setpoint == 40.0


def test_kjrh120l_decode_snapshot_b_zone_off_still_decodes_zone1_fields():
    from custom_components.iletcomfort.protocols.kjrh120l import (
        kjrh120l_has_zone1,
        kjrh120l_zone1_range,
    )

    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_B)

    assert not kjrh120l_has_zone1(KJRH120L_SNAPSHOT_B)
    assert status.kjrh120l.zone1_power is False
    assert status.kjrh120l.run_mode == 3
    assert status.kjrh120l.zone1_setpoint == 37.0
    assert kjrh120l_zone1_range(status) == (35, 75)
    # Existing fields unchanged: with the dual gate false, body[15] stays the
    # climate setpoint and the DHW number field stays empty.
    assert status.t5s_def == 35.0
    assert kjrh120l_status(status).dhw_setpoint is None


def test_kjrh120l_decode_cool_mode_uses_cool_range():
    from custom_components.iletcomfort.protocols.kjrh120l import kjrh120l_zone1_range

    status = decode_kjrh120l_status(_with(KJRH120L_SNAPSHOT_A, b11=2, b12=20))

    assert status.kjrh120l.run_mode == 2
    assert kjrh120l_zone1_range(status) == (5, 25)


def test_kjrh120l_zone1_fields_absent_on_short_frame():
    from custom_components.iletcomfort.protocols.kjrh120l import kjrh120l_zone1_range

    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A[:40])

    assert status.kjrh120l.zone1_setpoint == 50.0
    assert kjrh120l_status(status).zone1_cool_min is None
    assert kjrh120l_zone1_range(status) is None
    assert kjrh120l_status(decode_kjrh120l_status(bytes([0x01, 0x00]))).run_mode is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"b11": 1},  # run mode not heat or cool
        {"b11": 0},
        {"b11": 4},
        {"b37": 35, "b38": 35},  # heat min == max
        {"b37": 30, "b38": 35},  # heat min > max
    ],
)
def test_kjrh120l_zone1_range_missing_for_malformed_current_mode(overrides):
    from custom_components.iletcomfort.protocols.kjrh120l import kjrh120l_zone1_range

    status = decode_kjrh120l_status(_with(KJRH120L_SNAPSHOT_A, **overrides))

    assert kjrh120l_zone1_range(status) is None


@pytest.mark.parametrize(
    ("low", "high"),
    [(float("nan"), 75), (35, float("inf")), (-1, 75), (35, 256), (None, 75)],
)
def test_kjrh120l_zone1_range_rejects_non_finite_and_non_byte_limits(low, high):
    import dataclasses

    from custom_components.iletcomfort.protocols.kjrh120l import kjrh120l_zone1_range

    decoded = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)
    status = dataclasses.replace(
        decoded,
        kjrh120l=dataclasses.replace(
            decoded.kjrh120l, zone1_heat_min=low, zone1_heat_max=high
        ),
    )

    assert kjrh120l_zone1_range(status) is None


def test_kjrh120l_mode_change_heat_to_cool_clamps_into_cool_range():
    """Reviewer P1: Heat 50 with cool range 5-25 must send 25, never 50."""
    from custom_components.iletcomfort.protocols.kjrh120l import (
        build_kjrh120l_run_mode,
        kjrh120l_mode_change_setpoint,
        KJRH120L_RUN_MODE_COOL,
    )

    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)
    target = kjrh120l_mode_change_setpoint(status, KJRH120L_RUN_MODE_COOL)

    assert target == 25
    assert build_kjrh120l_run_mode(KJRH120L_RUN_MODE_COOL, target) == "00030102ff00040119ff"


def test_kjrh120l_mode_change_cool_to_heat_clamps_up_into_heat_range():
    from custom_components.iletcomfort.protocols.kjrh120l import (
        kjrh120l_mode_change_setpoint,
        KJRH120L_RUN_MODE_HEAT,
    )

    status = decode_kjrh120l_status(_with(KJRH120L_SNAPSHOT_A, b11=2, b12=20))

    assert kjrh120l_mode_change_setpoint(status, KJRH120L_RUN_MODE_HEAT) == 35


def test_kjrh120l_mode_change_keeps_setpoint_inside_destination_range():
    from custom_components.iletcomfort.protocols.kjrh120l import (
        kjrh120l_mode_change_setpoint,
        KJRH120L_RUN_MODE_HEAT,
    )

    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)

    assert kjrh120l_mode_change_setpoint(status, KJRH120L_RUN_MODE_HEAT) == 50


@pytest.mark.parametrize(
    "body",
    [
        _with(KJRH120L_SNAPSHOT_A, b39=5, b40=25),  # cool range inverted
        _with(KJRH120L_SNAPSHOT_A, b39=5, b40=5),  # cool min == max
        KJRH120L_SNAPSHOT_A[:12],  # setpoint byte missing
        KJRH120L_SNAPSHOT_A[:39],  # cool limits missing
    ],
)
def test_kjrh120l_mode_change_refused_without_setpoint_or_destination_range(body):
    from custom_components.iletcomfort.protocols.kjrh120l import (
        kjrh120l_mode_change_setpoint,
        KJRH120L_RUN_MODE_COOL,
    )

    with pytest.raises(ValueError):
        kjrh120l_mode_change_setpoint(
            decode_kjrh120l_status(body), KJRH120L_RUN_MODE_COOL
        )


def test_kjrh120l_mode_change_refuses_uncaptured_destination_mode():
    from custom_components.iletcomfort.protocols.kjrh120l import kjrh120l_mode_change_setpoint

    with pytest.raises(ValueError):
        kjrh120l_mode_change_setpoint(decode_kjrh120l_status(KJRH120L_SNAPSHOT_A), 1)
