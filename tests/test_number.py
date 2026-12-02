"""Tests for KJRH-120L dual-variant DHW setpoint control (issue #5)."""

from unittest.mock import MagicMock

from custom_components.iletcomfort.api import ITSSensors
from custom_components.iletcomfort.protocols.kjrh120l import decode_kjrh120l_status
from custom_components.iletcomfort.protocols.profile import KJRH120L_SN8
from custom_components.iletcomfort.number import ILetComfortKjrh120lDhwSetpoint
from custom_components.iletcomfort.protocols import ViewContext, project_entity_capabilities
from tests.write_helpers import bind_write_path, sent_commands
from tests.snapshot_helpers import make_state


def _entity() -> ILetComfortKjrh120lDhwSetpoint:
    body = bytearray(20)
    body[0] = 0x01
    body[8] = body[9] = body[10] = 0x01
    body[12] = 19
    body[15] = 51
    coordinator = MagicMock()
    coordinator.appliance_code = "APPL1"
    coordinator.sn8 = KJRH120L_SN8
    coordinator.appliance_meta = {"sn8": KJRH120L_SN8}
    coordinator.data = make_state(decode_kjrh120l_status(body), ITSSensors(), sn8=KJRH120L_SN8)
    coordinator.c3_basic_controllable = None
    return ILetComfortKjrh120lDhwSetpoint(bind_write_path(coordinator))


async def test_dhw_number_reads_and_writes_confirmed_dhw_setpoint():
    entity = _entity()

    assert entity.native_value == 51.0
    await entity.async_set_native_value(55)

    assert sent_commands(entity.coordinator) == ["00070137ff"]


async def test_dhw_number_clamps_to_validated_range():
    entity = _entity()

    await entity.async_set_native_value(99)

    assert sent_commands(entity.coordinator) == ["0007013cff"]


def test_pure_dhw_kjrh_does_not_create_separate_number():
    entity = _entity()
    body = bytearray(entity.coordinator.data.status.raw_body)
    body[8] = body[9] = 0
    entity.coordinator.data = make_state(decode_kjrh120l_status(body), entity.coordinator.data.sensors, sn8=KJRH120L_SN8)

    caps = project_entity_capabilities(
        KJRH120L_SN8, entity.coordinator.data, ViewContext(kjrh120l_zone1_latched=False)
    )
    assert not caps.kjrh120l_zone1.exists


async def test_dhw_number_uses_live_body_47_48_bounds():
    entity = _entity()
    body = bytearray(50)
    body[0] = 0x01
    body[8] = body[9] = body[10] = 0x01
    body[12] = 19
    body[15] = 51
    body[47] = 70  # dhw_max_set_temp
    body[48] = 20  # dhw_min_set_temp
    entity.coordinator.data = make_state(
        decode_kjrh120l_status(body), ITSSensors(), sn8=KJRH120L_SN8
    )

    assert entity.native_min_value == 20.0
    assert entity.native_max_value == 70.0
    await entity.async_set_native_value(68)
    await entity.async_set_native_value(99)
    await entity.async_set_native_value(10)

    assert sent_commands(entity.coordinator) == [
        "00070144ff",
        "00070146ff",
        "00070114ff",
    ]


def test_dhw_number_falls_back_on_ff_or_invalid_bounds():
    entity = _entity()
    body = bytearray(50)
    body[0] = 0x01
    body[8] = body[9] = body[10] = 0x01
    body[47] = 0xFF
    body[48] = 0xFF
    entity.coordinator.data = make_state(
        decode_kjrh120l_status(body), ITSSensors(), sn8=KJRH120L_SN8
    )

    assert entity.coordinator.data.status.kjrh120l is not None
    assert entity.coordinator.data.status.kjrh120l.dhw_max is None
    assert entity.coordinator.data.status.kjrh120l.dhw_min is None
    assert entity.native_min_value == 35.0
    assert entity.native_max_value == 60.0
