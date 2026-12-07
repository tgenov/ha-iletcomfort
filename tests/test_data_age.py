"""Last Status Update / Last Energy Update data-age sensors (#129)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from custom_components.iletcomfort.api import ApiError, ITSSensors, decode_its_status
from custom_components.iletcomfort.const import (
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
)
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from custom_components.iletcomfort.sensor import (
    DATA_AGE_SENSOR_DESCRIPTIONS,
    PUSH_DATA_AGE_SENSOR_DESCRIPTIONS,
    ILetComfortSensor,
)
from tests.push_helpers import push_energy
from tests.test_atw_push_faults_and_flags import (
    ENERGY_IDLE,
    SN8,
    STATUS_E8_CLEAR,
    STATUS_E8_SET,
    _decode,
)
from tests.test_push_operation_entities import _coordinator, setup_coordinator

T_POLL = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
T_ENERGY = datetime(2026, 11, 30, 13, 5, 25, tzinfo=UTC)
T_PUSH = datetime(2026, 11, 30, 13, 13, 7, tzinfo=UTC)


def _poll(sm: AcquisitionHealthStateMachine, received_at: datetime | None):
    return sm.on_poll_complete(
        sn8=SN8,
        status=_decode(STATUS_E8_CLEAR),
        sensors=ITSSensors(),
        raw_frames={0x01: STATUS_E8_CLEAR},
        status_received_at=received_at,
    ).state


def test_no_frame_means_unknown_age() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    state = _poll(sm, None)
    assert state is not None
    assert state.last_status_update is None
    assert state.last_status_source is None
    assert state.last_energy_update is None


def test_poll_then_pushes_stamp_each_frame_kind() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=SN8
    )
    polled = _poll(sm, T_POLL)
    assert polled is not None
    assert polled.last_status_update == T_POLL
    assert polled.last_status_source == "poll"
    assert polled.last_energy_update is None

    energy = sm.on_push_energy(
        ENERGY_IDLE, sn8=SN8, now=1.0, cached_state=polled, received_at=T_ENERGY
    ).state
    assert energy is not None
    # A 0x04 frame does not refresh the 0x01 values (tank, setpoints, fault).
    assert energy.last_status_update == T_POLL
    assert energy.last_status_source == "poll"
    assert energy.last_energy_update == T_ENERGY

    pushed, _ = sm.on_push_status(
        decode_its_status(bytearray(STATUS_E8_SET)),
        sn8=SN8,
        now=2.0,
        cached_state=energy,
        received_at=T_PUSH,
    )
    assert pushed.state is not None
    assert pushed.state.last_status_update == T_PUSH
    assert pushed.state.last_status_source == "push"
    assert pushed.state.last_energy_update == T_ENERGY


def test_failed_status_query_keeps_the_previous_status_time() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_HA_PRIMARY)
    _poll(sm, T_POLL)
    # Cache fallback: the coordinator passes no receive time.
    again = _poll(sm, None)
    assert again is not None
    assert again.last_status_update == T_POLL


def test_energy_push_on_a_dialect_without_0x04_is_not_stamped() -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    polled = sm.on_poll_complete(
        sn8=None,
        status=decode_its_status(bytearray(60)),
        sensors=ITSSensors(),
        raw_frames={},
        status_received_at=T_POLL,
    ).state
    transition = sm.on_push_energy(
        ENERGY_IDLE, sn8=None, now=1.0, cached_state=polled, received_at=T_ENERGY
    )
    assert transition.state is None
    assert polled is not None and polled.last_energy_update is None


# -- entities --------------------------------------------------------------------


def test_data_age_sensor_descriptions() -> None:
    for description in (*DATA_AGE_SENSOR_DESCRIPTIONS, *PUSH_DATA_AGE_SENSOR_DESCRIPTIONS):
        assert description.device_class is SensorDeviceClass.TIMESTAMP
        assert description.entity_category is EntityCategory.DIAGNOSTIC
    assert [d.key for d in DATA_AGE_SENSOR_DESCRIPTIONS] == ["last_status_update"]
    assert [d.key for d in PUSH_DATA_AGE_SENSOR_DESCRIPTIONS] == ["last_energy_update"]


async def test_last_status_update_sensor_value_and_source(hass: HomeAssistant) -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=SN8
    )
    coord = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    coord.data = _poll(sm, T_POLL)
    entity = ILetComfortSensor(coord, DATA_AGE_SENSOR_DESCRIPTIONS[0])
    assert entity.native_value == T_POLL
    assert entity.extra_state_attributes == {"source": "poll"}
    assert entity.unique_id == "APPL1_last_status_update"


async def test_last_status_update_without_a_frame_has_no_attributes(
    hass: HomeAssistant,
) -> None:
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    coord = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    coord.data = _poll(sm, None)
    entity = ILetComfortSensor(coord, DATA_AGE_SENSOR_DESCRIPTIONS[0])
    assert entity.native_value is None
    assert entity.extra_state_attributes is None


async def _setup_sensors(hass: HomeAssistant, mode: str, sn8: str) -> list[str]:
    from custom_components.iletcomfort import sensor

    coord = setup_coordinator(hass, mode, sn8)
    assert coord.energy_sync is None
    added: list[str] = []
    await sensor.async_setup_entry(
        hass, coord.entry, lambda entities: added.extend(e.unique_id for e in entities)
    )
    return added


async def test_setup_adds_last_energy_update_only_where_0x04_can_arrive(
    hass: HomeAssistant,
) -> None:
    phone = await _setup_sensors(hass, OPERATION_MODE_PHONE_APP, SN8)
    assert "APPL1_last_status_update" in phone
    assert "APPL1_last_energy_update" in phone

    primary = await _setup_sensors(hass, OPERATION_MODE_HA_PRIMARY, SN8)
    assert "APPL1_last_status_update" in primary
    assert "APPL1_last_energy_update" not in primary


async def test_coordinator_poll_passes_the_status_receive_time(
    hass: HomeAssistant,
) -> None:
    coord = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    coord.appliance_meta = {"applianceCode": "APPL1", "sn8": SN8}
    coord.client.async_query_status = AsyncMock(return_value=_decode(STATUS_E8_CLEAR))
    coord.client.async_query_sensors = AsyncMock(return_value=ITSSensors())
    with (
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch("custom_components.iletcomfort.coordinator.dt_util.utcnow", return_value=T_POLL),
    ):
        state = await coord._poll()
    assert state.last_status_update == T_POLL
    assert state.last_status_source == "poll"

    coord.data = state
    coord.client.async_query_status.side_effect = ApiError("cloud 502")
    with (
        patch("custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()),
        patch(
            "custom_components.iletcomfort.coordinator.dt_util.utcnow",
            return_value=T_PUSH,
        ),
    ):
        fallback = await coord._poll()
    assert fallback.last_status_update == T_POLL


async def test_diagnostics_show_the_frame_receive_times(hass: HomeAssistant) -> None:
    from custom_components.iletcomfort.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=SN8
    )
    polled = _poll(sm, T_POLL)
    coord = setup_coordinator(hass, OPERATION_MODE_PHONE_APP, SN8)
    coord.data = sm.on_push_energy(
        ENERGY_IDLE, sn8=SN8, now=1.0, cached_state=polled, received_at=T_ENERGY
    ).state

    result = await async_get_config_entry_diagnostics(hass, coord.entry)
    block = result["coordinator"]
    for key in ("last_status_update", "last_status_source", "last_energy_update"):
        assert isinstance(block[key], str) and block[key], key
    # Populated ISO 8601 values that parse back to the stamped times.
    assert datetime.fromisoformat(block["last_status_update"]) == T_POLL
    assert datetime.fromisoformat(block["last_energy_update"]) == T_ENERGY
    assert block["last_status_source"] == "poll"


def test_dropped_status_push_leaves_the_stamps_unchanged() -> None:
    sm = AcquisitionHealthStateMachine(
        operation_mode=OPERATION_MODE_PHONE_APP, initial_sn8=SN8
    )
    polled = _poll(sm, T_POLL)
    # No cached snapshot: the push is not applied, so it must not be stamped.
    dropped, _ = sm.on_push_status(
        decode_its_status(bytearray(STATUS_E8_SET)),
        sn8=SN8,
        now=1.0,
        cached_state=None,
        received_at=T_PUSH,
    )
    assert dropped.state is None
    later = sm.on_push_energy(
        ENERGY_IDLE, sn8=SN8, now=2.0, cached_state=polled, received_at=T_ENERGY
    ).state
    assert later is not None
    assert later.last_status_update == T_POLL
    assert later.last_status_source == "poll"


async def test_retained_energy_push_applies_values_without_a_new_time(
    hass: HomeAssistant,
) -> None:
    coord = setup_coordinator(hass, OPERATION_MODE_PHONE_APP, SN8)
    with patch(
        "custom_components.iletcomfort.coordinator.dt_util.utcnow",
        return_value=T_ENERGY,
    ):
        push_energy(coord, ENERGY_IDLE, retain=False)
    assert coord.data.last_energy_update == T_ENERGY

    replay = bytearray(ENERGY_IDLE)
    replay[1] = 0x14  # DHW + IBH
    with patch(
        "custom_components.iletcomfort.coordinator.dt_util.utcnow",
        return_value=T_PUSH,
    ):
        push_energy(coord, bytes(replay), retain=True)
    # The broker replay is applied, but it is not a new frame from the unit.
    assert coord.data.ibh_running is True
    assert coord.data.dhw_active is True
    assert coord.data.last_energy_update == T_ENERGY
