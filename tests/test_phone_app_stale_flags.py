"""Phone app mode: the 0x04 flags after a long MQTT outage (#368).

Combined mode already marks the push energy flags (IBH Running, DHW Active,
Heating Active, TBH) unknown after an outage longer than the grace period,
until the next live 0x04 frame (#315). Phone app mode had no such rule, so
after a reconnect the entities showed the state from before the outage,
which can be wrong ("Principles", P2).
"""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.iletcomfort.const import OPERATION_MODE_PHONE_APP
from custom_components.iletcomfort.coordinator import (
    PUSH_OUTAGE_GRACE_SECONDS,
    ILetComfortCoordinator,
)
from custom_components.iletcomfort.health import AcquisitionHealthStateMachine
from tests.push_helpers import push_energy, push_link, start_fake_push
from tests.test_combined_availability import _coordinator, _frame

GRACE = PUSH_OUTAGE_GRACE_SECONDS


def _heating_frame() -> bytes:
    energy = bytearray(_frame("0x04"))
    energy[1] = 0x15  # IBH + DHW + heating
    return bytes(energy)


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _phone_app(hass: HomeAssistant) -> ILetComfortCoordinator:
    coordinator = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    await start_fake_push(coordinator)
    push_link(coordinator, True)
    push_energy(coordinator, _heating_frame())
    data = coordinator.data
    assert data.heating_active is True
    assert data.dhw_active is True
    assert data.ibh_running is True
    return coordinator


def _flags(coordinator: ILetComfortCoordinator) -> tuple[object, object, object]:
    data = coordinator.data
    return data.heating_active, data.dhw_active, data.ibh_running


async def test_a_long_outage_makes_the_flags_unknown_until_a_live_frame(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = await _phone_app(hass)
    total = coordinator.data.status.total_kwh

    push_link(coordinator, False)
    assert coordinator.last_update_success is False  # all entities unavailable
    await _tick(hass, freezer, GRACE + 1)
    push_link(coordinator, True)

    assert coordinator.last_update_success is True
    assert _flags(coordinator) == (None, None, None)
    assert coordinator.data.status.total_kwh == total  # counters unchanged
    assert coordinator.merge_snapshot.energy_flags_stale is True

    push_energy(coordinator, _heating_frame(), retain=True)  # a broker replay
    assert _flags(coordinator) == (None, None, None)

    push_energy(coordinator, _heating_frame())  # live
    assert _flags(coordinator) == (True, True, True)
    assert coordinator.merge_snapshot.energy_flags_stale is False


async def test_a_short_outage_keeps_the_flags(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = await _phone_app(hass)

    push_link(coordinator, False)
    await _tick(hass, freezer, GRACE - 1)
    push_link(coordinator, True)

    assert coordinator.last_update_success is True
    assert _flags(coordinator) == (True, True, True)


async def test_repeated_disconnects_count_from_the_first_one(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A second "down" event must not restart the outage clock."""
    coordinator = await _phone_app(hass)

    push_link(coordinator, False)
    await _tick(hass, freezer, GRACE - 10)
    push_link(coordinator, False)
    await _tick(hass, freezer, 20)
    push_link(coordinator, True)

    assert _flags(coordinator) == (None, None, None)


def test_reconnect_without_a_clock_keeps_the_old_behaviour() -> None:
    """Callers that pass no ``now`` keep the cached snapshot (no stale flags)."""
    sm = AcquisitionHealthStateMachine(operation_mode=OPERATION_MODE_PHONE_APP)
    sm.on_push_connected(False, sn8=None, cached_state=None, last_update_success=True)
    t = sm.on_push_connected(True, sn8=None, cached_state=None, last_update_success=False)
    assert t.state is None
    assert sm.merge_snapshot.energy_flags_stale is False
