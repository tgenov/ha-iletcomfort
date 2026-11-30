"""ATW fault code and MQTT 0x04 operation flags (#129, Hyundai HPSI-Split 12 kW).

Frames are from the reporter's v0.36.0 debug log (29/30 November 2026),
captured in phone app coexistence mode during a DHW disinfection cycle.
"""

from __future__ import annotations

from custom_components.iletcomfort.api import ITSSensors, decode_its_status
from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP
from custom_components.iletcomfort.error_codes import ERROR_CODES
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.protocols import build_snapshot, get_adapter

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
    assert status.c3_basic is not None
    assert status.error_code == 69
    assert ERROR_CODES[69]["panel"] == "E8"


def test_atw_c3_basic_error_code_clears() -> None:
    assert _decode(STATUS_E8_CLEAR).error_code == 0


def test_atw_non_c3_frame_keeps_error_code_zero() -> None:
    # Auto mode ([4] not 2/3) has no C3 basic match: no evidence for [23].
    body = bytearray(STATUS_E8_SET)
    body[4] = 0x01
    status = _decode(bytes(body))
    assert status.c3_basic is None
    assert status.error_code == 0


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
