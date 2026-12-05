"""ATW 0x10 / 0x0A fields matched to the wired controller (#341, #366, #118).

The Kanion S10kW-1N (sn8 171H120F, #341) sent two diagnostics files, each
within one minute of photos of the nine OPERATION PARAMETER #00 controller
pages (2026-12-01, 15:35 and 16:50 UTC). The frames below are the first 96
bytes of those 0x10 replies (the serial area from body[96] is zero in the
diagnostics) and the head of the 0x0A replies. The expected values are the
controller values.
"""

from __future__ import annotations

from datetime import UTC

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)

from custom_components.iletcomfort.api import ITSStatus, decode_its_sensors
from custom_components.iletcomfort.protocols import OverlayContext, get_adapter
from custom_components.iletcomfort.protocols.atw import (
    apply_atw_hmi_params,
    apply_atw_overlays,
    apply_atw_unit_params,
    decode_atw_status,
)
from custom_components.iletcomfort.protocols.profile import ATW_SN8, ModelProfile
from custom_components.iletcomfort.sensor import SENSOR_DESCRIPTIONS
from tests.snapshot_helpers import make_state
from tests.test_dialect_profiles import ATW_PLACEHOLDER_SENSORS_BODY


def _bytes(csv: str) -> bytes:
    return bytes(int(x, 16) for x in csv.split(","))


KANION_STATUS_0X01 = _bytes(
    "01,01,13,a0,03,03,26,1e,23,30,37,19,19,05,37,19,19,05,3c,22,3c,14,19,00,00,8f,00"
)

# Set a: diagnostics poll 15:35:43 UTC, photos 15:35:32–15:35:54 UTC.
KANION_0X10_A = _bytes(
    "10,1f,03,35,02,02,00,fe,00,31,22,26,7f,02,00,00,00,03,00,d9,00,60,0a,01,"
    "00,00,00,00,04,00,00,10,20,68,26,19,24,26,19,19,7f,7f,1e,09,10,08,34,fd,"
    "0f,20,04,25,0e,ff,ff,00,48,00,01,2e,48,19,00,05,05,00,00,00,00,02,d9,00,"
    "00,0c,11,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,63,40"
)
KANION_0X0A_A = _bytes("0a,38,0e,24,02,7f,02,c6,03,14")

# Set b: diagnostics poll 16:50:33 UTC, photos 16:50:48–16:51:13 UTC.
KANION_0X10_B = _bytes(
    "10,25,03,35,02,05,00,fe,00,2a,21,22,7f,02,00,00,00,03,00,de,01,30,0a,01,"
    "00,00,00,00,04,00,00,10,20,68,22,19,21,24,19,19,7f,7f,1e,08,5c,08,34,fe,"
    "0f,26,04,25,10,ff,ff,00,94,00,00,dc,48,19,00,05,05,00,00,00,00,02,da,00,"
    "00,0c,15,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,00,63,40"
)
KANION_0X0A_B = _bytes("0a,38,0e,6e,02,7f,02,c8,03,14")

# Controller value → (sensor key, expected value) per set.
PAIRED = {
    "a": (
        KANION_0X10_A,
        KANION_0X0A_A,
        {
            "heat_pump_capacity": 3.02,  # HEAT PUMP CAPACITY 3,02 kW
            "suction_temp": -3.0,  # Th COMP. SUCTION TEMP. -3 °C
            "compressor_target_freq": 32,  # IDU TARGET FREQUENCY 32 Hz
            "comp_run_time": 3620,  # COMP. RUN TIME 3620 MIN
            "fan_speed": 530,  # FAN SPEED 530 R/MIN
            "compressor_current": 3,  # COMP. CURRENT 3 A
            # Already decoded; confirmed by the same paired capture.
            "compressor_freq": 31,
            "water_flow": 0.72,
            "total_energy": 729,  # POWER CONSUM 729 kWh
            "comp_run_hours": 639,
        },
    ),
    "b": (
        KANION_0X10_B,
        KANION_0X0A_B,
        {
            "heat_pump_capacity": 2.2,
            "suction_temp": -2.0,
            "compressor_target_freq": 38,
            "comp_run_time": 3694,
            # The controller showed 520 R/MIN 34 s after the poll; the byte is 53.
            "fan_speed": 530,
            "compressor_current": 3,
            "compressor_freq": 37,
            "water_flow": 1.48,
            "total_energy": 730,
            "comp_run_hours": 639,
        },
    ),
}

NEW_KEYS = (
    "heat_pump_capacity",
    "suction_temp",
    "compressor_target_freq",
    "comp_run_time",
    "fan_speed",
    "compressor_current",
)

_BY_KEY = {desc.key: desc for desc in SENSOR_DESCRIPTIONS}


def _base():
    status = decode_atw_status(KANION_STATUS_0X01)
    sensors = get_adapter(ModelProfile.ATW).decode_sensors(
        decode_its_sensors(ATW_PLACEHOLDER_SENSORS_BODY), status
    )
    return status, sensors


def _state(unit_body: bytes, hmi_body: bytes):
    status, sensors = _base()
    status, sensors = apply_atw_unit_params(unit_body, status, sensors)
    status = apply_atw_hmi_params(hmi_body, status)
    return make_state(
        status,
        sensors,
        {
            0x01: KANION_STATUS_0X01,
            0x02: ATW_PLACEHOLDER_SENSORS_BODY,
            0x10: unit_body,
            0x0A: hmi_body,
        },
        sn8=ATW_SN8,
    )


@pytest.mark.parametrize("case", sorted(PAIRED))
def test_kanion_issue341_paired_controller_values(case: str) -> None:
    unit_body, hmi_body, expected = PAIRED[case]
    data = _state(unit_body, hmi_body)
    for key, value in expected.items():
        assert _BY_KEY[key].value_fn(data) == value, key


def test_new_sensor_descriptions() -> None:
    contract = {
        "heat_pump_capacity": (
            SensorDeviceClass.POWER,
            SensorStateClass.MEASUREMENT,
            UnitOfPower.KILO_WATT,
        ),
        "suction_temp": (
            SensorDeviceClass.TEMPERATURE,
            SensorStateClass.MEASUREMENT,
            UnitOfTemperature.CELSIUS,
        ),
        "compressor_target_freq": (
            SensorDeviceClass.FREQUENCY,
            SensorStateClass.MEASUREMENT,
            UnitOfFrequency.HERTZ,
        ),
        # A run timer of unknown reset behaviour: no TOTAL_INCREASING claim.
        "comp_run_time": (
            SensorDeviceClass.DURATION,
            SensorStateClass.MEASUREMENT,
            UnitOfTime.MINUTES,
        ),
        "fan_speed": (None, SensorStateClass.MEASUREMENT, REVOLUTIONS_PER_MINUTE),
        "compressor_current": (
            SensorDeviceClass.CURRENT,
            SensorStateClass.MEASUREMENT,
            UnitOfElectricCurrent.AMPERE,
        ),
    }
    for key, (device_class, state_class, unit) in contract.items():
        desc = _BY_KEY[key]
        assert desc.device_class == device_class, key
        assert desc.state_class == state_class, key
        assert desc.native_unit_of_measurement == unit, key
        assert desc.entity_category == EntityCategory.DIAGNOSTIC, key
        assert desc.entity_registry_enabled_default is False, key


def test_new_sensors_unknown_without_0x10_and_0x0a() -> None:
    status, sensors = _base()
    data = make_state(
        status,
        sensors,
        {0x01: KANION_STATUS_0X01, 0x02: ATW_PLACEHOLDER_SENSORS_BODY},
        sn8=ATW_SN8,
    )
    for key in NEW_KEYS:
        assert _BY_KEY[key].value_fn(data) is None, key


def test_new_sensors_unknown_on_a_cached_0x10_sensors_body_without_the_frame() -> None:
    """A degraded poll that keeps a cached 0x10 sensors body is not live (#169)."""
    status, sensors = _base()
    status, sensors = apply_atw_unit_params(KANION_0X10_A, status, sensors)
    data = make_state(
        status,
        sensors,
        {0x01: KANION_STATUS_0X01, 0x02: ATW_PLACEHOLDER_SENSORS_BODY},
        sn8=ATW_SN8,
    )
    for key in NEW_KEYS:
        assert _BY_KEY[key].value_fn(data) is None, key


def test_suction_temp_disconnected_sentinel_is_unknown() -> None:
    body = bytearray(KANION_0X10_A)
    body[47] = 0x7F
    status, sensors = _base()
    _, sensors = apply_atw_unit_params(bytes(body), status, sensors)
    assert sensors.suction_temp is None


def test_suction_temp_does_not_touch_the_dhw_tank_field() -> None:
    """Th (suction) is not th_temp (DHW tank in this integration)."""
    status, sensors = _base()
    _, out = apply_atw_unit_params(KANION_0X10_A, status, sensors)
    assert out.suction_temp == -3.0
    # cap_dhw is False on this unit, so the tank stays unknown.
    assert out.th_temp is None


def test_comp_run_minutes_sentinel_is_unknown() -> None:
    status, _ = _base()
    for raw in (b"\xff\xff",):
        body = KANION_0X0A_A[:2] + raw + KANION_0X0A_A[4:]
        assert apply_atw_hmi_params(body, status).comp_run_minutes is None
    # 0 is a real reading (compressor just started), not a sentinel.
    body = KANION_0X0A_A[:2] + b"\x00\x00" + KANION_0X0A_A[4:]
    assert apply_atw_hmi_params(body, status).comp_run_minutes == 0


@pytest.mark.parametrize(
    ("retained", "context"),
    [
        # A poll that reused 0x10/0x0A without asking again.
        (False, OverlayContext(regular_polling=True, reused_subtypes=frozenset({0x10, 0x0A}))),
        # A push rebuild in phone app mode (retained frames, no regular polling).
        (True, None),
    ],
)
def test_live_fields_are_not_applied_from_reused_or_retained_frames(
    retained: bool, context: OverlayContext | None
) -> None:
    status, sensors = _base()
    out_status, out_sensors = apply_atw_overlays(
        status,
        sensors,
        {0x10: KANION_0X10_A, 0x0A: KANION_0X0A_A},
        retained_subtypes=retained,
        energy_notify=None,
        context=context,
    )
    assert out_status.unit_capacity_kw is None
    assert out_status.comp_target_frq is None
    assert out_status.comp_current is None
    assert out_status.fan_speed_rpm is None
    assert out_status.comp_run_minutes is None
    assert out_sensors is not None
    assert out_sensors.suction_temp is None
    # The cumulative counters still apply.
    assert out_status.comp_total_run_hours == 639
    assert out_status.total_kwh == 729


def test_fresh_overlay_applies_live_fields() -> None:
    status, sensors = _base()
    out_status, out_sensors = apply_atw_overlays(
        status,
        sensors,
        {0x10: KANION_0X10_B, 0x0A: KANION_0X0A_B},
        retained_subtypes=False,
        energy_notify=None,
        context=OverlayContext(regular_polling=True),
    )
    assert out_status.unit_capacity_kw == 2.2
    assert out_status.comp_run_minutes == 3694
    assert out_sensors is not None
    assert out_sensors.suction_temp == -2.0


# -- the real push rebuild paths (phone app mode) ------------------------------


def _phone_app_setup():
    from datetime import datetime

    from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP
    from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
    from custom_components.iletcomfort.protocols import ProbeOutcome

    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=ATW_SN8
    )
    at = datetime(2026, 12, 1, 15, 35, 43, tzinfo=UTC)
    status = get_adapter(ATW_SN8).decode_status(ITSStatus(raw_body=KANION_STATUS_0X01))
    transition = sm.on_poll_complete(
        sn8=ATW_SN8,
        status=status,
        sensors=decode_its_sensors(ATW_PLACEHOLDER_SENSORS_BODY),
        raw_frames={
            0x01: KANION_STATUS_0X01,
            0x02: ATW_PLACEHOLDER_SENSORS_BODY,
            0x10: KANION_0X10_A,
            0x0A: KANION_0X0A_A,
        },
        status_received_at=at,
        probe_outcomes={0x10: ProbeOutcome(supported=True, requested=True)},
        poll_started_at=0.0,
    )
    assert transition.state is not None
    return sm, transition.state, at


def test_phone_app_setup_poll_publishes_the_live_values() -> None:
    _, setup, _ = _phone_app_setup()
    assert _BY_KEY["heat_pump_capacity"].value_fn(setup) == 3.02
    assert _BY_KEY["suction_temp"].value_fn(setup) == -3.0
    assert _BY_KEY["comp_run_time"].value_fn(setup) == 3620


def test_phone_app_energy_push_does_not_republish_setup_live_values() -> None:
    """A 0x04 push rebuilds on the cached snapshot: no stale live value (P2, #372)."""
    from datetime import timedelta

    sm, setup, at = _phone_app_setup()
    # Setup poll populates live 0x10 telemetry.
    assert setup.compressor_frequency == 31
    assert setup.compressor_running is True
    assert setup.exv_opening == 96
    assert setup.high_pressure == 2320
    assert setup.water_flow_m3h == 0.72
    assert setup.water_inlet_temp == 34.0
    assert setup.water_outlet_temp == 38.0
    assert setup.dc_current == 4

    body = bytearray(11)
    body[0] = 0x04
    body[1] = 0x01
    body[2:6] = (730).to_bytes(4, "big")
    body[6:10] = (3100).to_bytes(4, "big")
    body[10] = 0xFE  # -2 C fresh outdoor temp from 0x04
    transition = sm.on_push_energy(
        bytes(body),
        sn8=ATW_SN8,
        now=60.0,
        cached_state=setup,
        received_at=at + timedelta(minutes=1),
    )
    pushed = transition.state
    assert pushed is not None
    for key in NEW_KEYS:
        assert _BY_KEY[key].value_fn(pushed) is None, key
    # All other 0x10 live fields also go unknown (#372).
    assert pushed.compressor_frequency is None
    assert pushed.compressor_running is None
    assert pushed.exv_opening is None
    assert pushed.high_pressure is None
    assert pushed.water_flow_m3h is None
    assert pushed.water_inlet_temp is None
    assert pushed.water_outlet_temp is None
    assert pushed.condenser_temp is None
    assert pushed.dc_current is None
    assert pushed.dc_bus_voltage is None
    # Fresh 0x04 outdoor temp still applies.
    assert pushed.outdoor_temp == -2.0
    # The cumulative run-hours counter is kept.
    assert _BY_KEY["comp_run_hours"].value_fn(pushed) == 639


def test_phone_app_status_push_does_not_keep_setup_0x10_live_values() -> None:
    from datetime import timedelta

    sm, setup, at = _phone_app_setup()
    pushed_at = at + timedelta(minutes=1)
    transition, _ = sm.on_push_status(
        ITSStatus(raw_body=KANION_STATUS_0X01),
        sn8=ATW_SN8,
        now=60.0,
        cached_state=setup,
        received_at=pushed_at,
    )
    pushed = transition.state
    assert pushed is not None
    for key in NEW_KEYS:
        assert _BY_KEY[key].value_fn(pushed) is None, key
    assert pushed.compressor_frequency is None
    assert pushed.compressor_running is None
    assert pushed.exv_opening is None
    assert pushed.high_pressure is None
    assert pushed.water_flow_m3h is None
    assert pushed.water_inlet_temp is None
    assert pushed.water_outlet_temp is None
    assert pushed.outdoor_temp is None
    assert pushed.dc_current is None


def test_capacity_sentinel_is_unknown() -> None:
    body = bytearray(KANION_0X10_A)
    body[58:60] = b"\xff\xff"
    status, sensors = _base()
    out, _ = apply_atw_unit_params(bytes(body), status, sensors)
    assert out.unit_capacity_kw is None
