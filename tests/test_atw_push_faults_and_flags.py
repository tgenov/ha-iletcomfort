"""ATW fault code and MQTT 0x04 operation flags (#129, Hyundai HPSI-Split 12 kW).

Frames are from the reporter's v0.36.0 debug log (29/30 November 2026),
captured in phone app coexistence mode during a DHW disinfection cycle.
"""

from __future__ import annotations

import pytest

from custom_components.iletcomfort.api import ITSSensors, decode_its_status
from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP
from custom_components.iletcomfort.error_codes import ERROR_CODES
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.protocols import build_snapshot, get_adapter
from custom_components.iletcomfort.protocols.atw import atw_c3_basic, atw_features

SN8 = "171H120F"

# 0x01 status pushes. 14:13:07 carries body[23] = 0x45 (69 = panel E8, water
# flow fault). 14:18:06 is identical except body[23] = 0x00 (the fault
# self-recovers after 5 minutes).
STATUS_E8_SET = bytes.fromhex(
    "0101759003032f1e323041231905371919053c223c14414500"
)
STATUS_E8_CLEAR = bytes.fromhex(
    "0101759003032f1e323041231905371919053c223c14410000"
)

_ENERGY_TAIL = (
    "2f1e3230ffff01" + "00" * 147 + "ee" + "00" * 15 + "1e0000"
)


def _energy(flags: int) -> bytes:
    """0x04 (C3EnergyBody) push body with the 29/30 Nov counters."""
    return bytes.fromhex(f"04{flags:02x}0000379600007ec6fa" + _ENERGY_TAIL)


ENERGY_HEAT_IBH = _energy(0x11)  # 06:53:25, heating + IBH
ENERGY_DHW = _energy(0x04)  # 12:07:43, DHW
ENERGY_DHW_IBH = _energy(0x14)  # 12:12:45, DHW + IBH
ENERGY_IDLE = _energy(0x00)  # 14:05:25, idle


def _decode(body: bytes):
    return get_adapter(SN8).decode_status(decode_its_status(bytearray(body)))


# -- item 1: error code ------------------------------------------------------


def test_atw_c3_basic_error_code_is_decoded_from_body_23() -> None:
    status = _decode(STATUS_E8_SET)
    assert atw_c3_basic(status) is not None
    assert status.error_code == 69
    assert ERROR_CODES[69]["panel"] == "E8"


def test_atw_c3_basic_error_code_clears() -> None:
    assert _decode(STATUS_E8_CLEAR).error_code == 0


def test_atw_non_c3_frame_reports_error_code_unknown() -> None:
    # Unknown mode ([4] not 1/2/3) has no C3 basic match: no evidence for [23] (P2).
    body = bytearray(STATUS_E8_SET)
    body[4] = 0x07
    status = _decode(bytes(body))
    assert atw_c3_basic(status) is None
    assert status.error_code is None


def test_push_status_shows_then_clears_the_fault() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=SN8
    )
    initial = build_snapshot(
        get_adapter(SN8), _decode(STATUS_E8_CLEAR), ITSSensors(), {}
    )
    assert initial.error_code == 0 and initial.has_error is False

    t_set, _ = sm.on_push_status(
        decode_its_status(bytearray(STATUS_E8_SET)),
        sn8=SN8,
        now=1.0,
        cached_state=initial,
    )
    assert t_set.state is not None
    assert t_set.state.error_code == 69
    assert t_set.state.has_error is True

    t_clear, _ = sm.on_push_status(
        decode_its_status(bytearray(STATUS_E8_CLEAR)),
        sn8=SN8,
        now=2.0,
        cached_state=t_set.state,
    )
    assert t_clear.state is not None
    assert t_clear.state.error_code == 0
    assert t_clear.state.has_error is False


# -- item 2: 0x04 operation flags ----------------------------------------------


def _atw_state(status_body: bytes = STATUS_E8_CLEAR, energy: bytes | None = None):
    raw_frames = {0x01: status_body}
    if energy is not None:
        raw_frames[0x04] = energy
    return build_snapshot(get_adapter(SN8), _decode(status_body), ITSSensors(), raw_frames)


def test_atw_ibh_and_dhw_are_unknown_until_a_0x04_frame() -> None:
    state = _atw_state()
    assert state.ibh_running is None
    assert state.dhw_active is None
    assert state.heating_active is None
    assert state.tbh_running is None


@pytest.mark.parametrize(
    ("flags", "expected"),
    [(0x00, False), (0x01, True), (0x11, True), (0x04, False), (0x14, False)],
)
def test_0x04_heating_bit_sets_heating_active(flags: int, expected: bool) -> None:
    """0x04 body[1] & 0x01 is the heating operation (#129, 2026-12-01).

    It lags Zone-1 power at heating start, so it is not Zone-1 power; it is
    never the compressor state (AGENTS.md "Principles", P1/P6).
    """
    state = _atw_state(energy=_energy(flags))
    assert state.heating_active is expected
    assert state.compressor_running is None


def test_0x04_heating_with_ibh_sets_ibh_running() -> None:
    state = _atw_state(energy=ENERGY_HEAT_IBH)
    assert state.ibh_running is True
    assert state.dhw_active is False
    assert atw_features(state.status).operation_flags == 0x11
    assert atw_features(state.status).tbh_running is False


def test_0x04_voltage0_decodes_body_156_and_skips_sentinels() -> None:
    """0x04 body[156] = voltage0 (T_0000_C3_171H120F.lua L4363; 232-240 V on #129)."""
    frame = bytearray(160)
    frame[: len(ENERGY_HEAT_IBH)] = ENERGY_HEAT_IBH
    frame[156] = 236
    state = _atw_state(energy=bytes(frame))
    assert state.odu_voltage == 236

    for sentinel in (0, 0xFF):
        bad = bytearray(frame)
        bad[156] = sentinel
        bad_state = _atw_state(energy=bytes(bad))
        assert bad_state.odu_voltage is None


def test_0x04_dhw_and_dhw_with_ibh() -> None:
    dhw = _atw_state(energy=ENERGY_DHW)
    assert dhw.dhw_active is True
    assert dhw.ibh_running is False

    dhw_ibh = _atw_state(energy=ENERGY_DHW_IBH)
    assert dhw_ibh.dhw_active is True
    assert dhw_ibh.ibh_running is True


def test_0x04_idle_clears_the_flags() -> None:
    state = _atw_state(energy=ENERGY_IDLE)
    assert state.ibh_running is False
    assert state.dhw_active is False
    assert state.heating_active is False
    assert atw_features(state.status).tbh_running is False


def test_0x04_tbh_bit_is_decoded_for_diagnostics() -> None:
    state = _atw_state(energy=_energy(0x08))
    assert atw_features(state.status).tbh_running is True
    assert state.tbh_running is True
    assert state.compressor_running is None

    # Paired #190 capture: 0x04 -> 0x0c (DHW + TBH) flips tbh_running without affecting comp_running.
    dhw_tbh = _atw_state(energy=_energy(0x0C))
    assert dhw_tbh.dhw_active is True
    assert dhw_tbh.tbh_running is True
    assert dhw_tbh.ibh_running is False
    assert dhw_tbh.compressor_running is None


def test_flags_survive_a_later_0x01_push_and_follow_the_newest_0x04() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=SN8
    )
    state = _atw_state()
    t1 = sm.on_push_energy(ENERGY_DHW_IBH, sn8=SN8, now=1.0, cached_state=state)
    assert t1.state is not None
    assert t1.state.ibh_running is True and t1.state.dhw_active is True

    t2, _ = sm.on_push_status(
        decode_its_status(bytearray(STATUS_E8_SET)),
        sn8=SN8,
        now=2.0,
        cached_state=t1.state,
    )
    assert t2.state is not None
    assert t2.state.ibh_running is True and t2.state.dhw_active is True

    t3 = sm.on_push_energy(ENERGY_IDLE, sn8=SN8, now=3.0, cached_state=t2.state)
    assert t3.state is not None
    assert t3.state.ibh_running is False and t3.state.dhw_active is False


def test_standard_ibh_running_is_unchanged() -> None:
    # STANDARD keeps its own ITS decode (status byte 13 bit 0x02) and never
    # reports unknown.
    std = build_snapshot(get_adapter(None), decode_its_status(bytearray(60)), None, {})
    assert std.ibh_running is False
    assert std.dhw_active is None
