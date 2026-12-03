"""Availability in HA-primary mode with MQTT push (#315, epic #312).

- Overall availability follows polling only.
- An MQTT outage (or push not running) makes only the push-only data
  unavailable: DHW Active, Last Energy Update and, on ATW, IBH Running.
- A push never makes entities available again after a failed poll.
- Pushes never move the poll timer.
- Phone app mode is unchanged.
"""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
    PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS,
    ILetComfortBinarySensor,
)
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_HA_PRIMARY_PUSH,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
    REGION_US,
)
from custom_components.iletcomfort.coordinator import (
    PUSH_OUTAGE_GRACE_SECONDS,
    ILetComfortCoordinator,
)
from custom_components.iletcomfort.protocols import get_adapter
from custom_components.iletcomfort.sensor import (
    PUSH_DATA_AGE_SENSOR_DESCRIPTIONS,
    ILetComfortSensor,
)
from tests.push_helpers import (
    fake_push_client,
    push_energy,
    push_link,
    push_status,
    start_fake_push,
)
from tests.snapshot_helpers import make_state

ATW_SN8 = "171H120F"
_CORPUS = {
    case["id"]: case
    for case in json.loads(
        (Path(__file__).parent / "corpus" / "atw_171H120F.json").read_text()
    )
}
HYUNDAI = "atw_hyundai_25byte_e8_fault_push_issue129"


def _frame(subtype: str) -> bytes:
    return bytes.fromhex(_CORPUS[HYUNDAI]["frames"][subtype].replace(",", ""))


def _coordinator(
    hass: HomeAssistant, mode: str, *, push: bool = True, sn8: str = ATW_SN8
) -> ILetComfortCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:APPL1:{mode}:{push}:{sn8}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: mode, CONF_HA_PRIMARY_PUSH: push},
        version=2,
    )
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": sn8}
    status = get_adapter(sn8).decode_status(ITSStatus(raw_body=_frame("0x01")))
    coordinator.async_set_updated_data(make_state(status, ITSSensors(), sn8=sn8))
    return coordinator


async def _running(coordinator: ILetComfortCoordinator, *, connected: bool) -> None:
    """Run a fake push client, with the MQTT link up or down."""
    if not coordinator.push_supervisor.running:
        await start_fake_push(coordinator)
    push_link(coordinator, connected)


def _entities(coordinator: ILetComfortCoordinator) -> dict[str, object]:
    ibh = next(d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "ibh_running")
    error = next(d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "error")
    push_op = {d.key: d for d in PUSH_OPERATION_BINARY_SENSOR_DESCRIPTIONS}
    return {
        "ibh": ILetComfortBinarySensor(coordinator, ibh),
        "error": ILetComfortBinarySensor(coordinator, error),
        "dhw_active": ILetComfortBinarySensor(coordinator, push_op["dhw_active"]),
        "heating_active": ILetComfortBinarySensor(coordinator, push_op["heating_active"]),
        "last_energy": ILetComfortSensor(coordinator, PUSH_DATA_AGE_SENSOR_DESCRIPTIONS[0]),
    }


def _available(coordinator: ILetComfortCoordinator) -> dict[str, bool]:
    return {name: entity.available for name, entity in _entities(coordinator).items()}  # type: ignore[attr-defined]


# -- MQTT outage in combined mode ----------------------------------------------------

GRACE = PUSH_OUTAGE_GRACE_SECONDS


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _ibh_energy_frame() -> bytes:
    energy = bytearray(_frame("0x04"))
    energy[1] = 0x15  # IBH + DHW + heating
    return bytes(energy)


async def test_a_long_outage_makes_only_push_data_unavailable_after_the_grace(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    assert _available(coordinator) == {
        "ibh": True, "error": True, "dhw_active": True, "heating_active": True,
        "last_energy": True,
    }

    with patch.object(coordinator, "async_set_update_error") as set_error:
        push_link(coordinator, False)
        await _tick(hass, freezer, GRACE - 1)
        assert all(_available(coordinator).values())  # still in the grace period
        await _tick(hass, freezer, 2)
    set_error.assert_not_called()

    assert coordinator.last_update_success is True
    assert _available(coordinator) == {
        "ibh": False, "error": True, "dhw_active": False, "heating_active": False,
        "last_energy": False,
    }


async def test_a_short_reconnect_never_writes_an_unavailable_state(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The ~2 s rc=7 reconnects seen on #129 must not flap the entities."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    push_energy(coordinator, _ibh_energy_frame())
    seen: list[dict[str, bool]] = []
    coordinator.async_add_listener(lambda: seen.append(_available(coordinator)))

    push_link(coordinator, False)
    await _tick(hass, freezer, 2)
    push_link(coordinator, True)
    await _tick(hass, freezer, GRACE * 2)

    assert seen and all(all(state.values()) for state in seen)
    assert coordinator.data.ibh_running is True  # the flags are kept


async def test_after_a_long_outage_the_flags_are_unknown_until_the_next_0x04(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    push_energy(coordinator, _ibh_energy_frame())
    total = coordinator.data.status.total_kwh
    assert coordinator.data.ibh_running is True
    assert coordinator.data.heating_active is True

    push_link(coordinator, False)
    await _tick(hass, freezer, 90)
    push_link(coordinator, True)

    assert all(_available(coordinator).values())
    assert coordinator.data.ibh_running is None
    assert coordinator.data.dhw_active is None
    assert coordinator.data.heating_active is None
    assert coordinator.data.status.total_kwh == total  # counters unchanged

    push_energy(coordinator, _ibh_energy_frame())  # the next live frame
    assert coordinator.data.ibh_running is True
    assert coordinator.data.dhw_active is True
    assert coordinator.data.heating_active is True


async def test_a_retained_replay_after_a_long_outage_keeps_the_flags_unknown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A replay can be hours old (#334): only a live frame ends the stale state."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    push_energy(coordinator, _ibh_energy_frame())
    push_link(coordinator, False)
    await _tick(hass, freezer, 90)
    push_link(coordinator, True)
    assert coordinator.data.ibh_running is None

    push_energy(coordinator, _ibh_energy_frame(), retain=True)
    assert coordinator.data.ibh_running is None
    assert coordinator.data.dhw_active is None
    assert coordinator.data.heating_active is None  # no stale "on" (#129)

    push_energy(coordinator, _ibh_energy_frame())  # live
    assert coordinator.data.ibh_running is True
    assert coordinator.data.dhw_active is True
    assert coordinator.data.heating_active is True


async def test_a_poll_keeps_the_flags_unknown_after_a_long_outage(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    push_energy(coordinator, _ibh_energy_frame())
    push_link(coordinator, False)
    await _tick(hass, freezer, 90)
    push_link(coordinator, True)
    state = coordinator.data
    transition = coordinator.health_machine.on_poll_complete(
        sn8=ATW_SN8,
        status=state.status,
        sensors=ITSSensors(),
        raw_frames=dict(state.raw_frames),
        status_received_at=None,
    )
    assert transition.state is not None and transition.state.ibh_running is None


async def test_reconnect_restores_the_push_data(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=False)
    await _tick(hass, freezer, GRACE + 1)
    assert _available(coordinator)["dhw_active"] is False
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    push_link(coordinator, True)
    listener.assert_called()
    assert all(_available(coordinator).values())


async def test_push_not_running_makes_push_data_unavailable_after_the_grace(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Toggle on, but the client did not start (failed start, retry pending)."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    assert not coordinator.push_supervisor.running
    coordinator.push_supervisor.track_link()  # the end of each poll does this
    assert _available(coordinator)["dhw_active"] is True
    await _tick(hass, freezer, GRACE + 1)
    assert _available(coordinator)["dhw_active"] is False
    assert _available(coordinator)["ibh"] is False
    assert _available(coordinator)["error"] is True


async def test_the_grace_timer_ends_on_unload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    push_link(coordinator, False)
    assert coordinator.push_supervisor.grace_timer_pending
    await coordinator.async_stop_push()
    assert not coordinator.push_supervisor.grace_timer_pending


async def test_link_callbacks_from_an_old_client_are_ignored(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    stale = await start_fake_push(coordinator)
    await coordinator.push_supervisor.async_stop_client()
    current = await start_fake_push(coordinator)
    current["on_connected_change"](True)
    await hass.async_block_till_done()
    stale["on_connected_change"](False)
    await hass.async_block_till_done()
    assert coordinator.health_snapshot.mqtt_transport_connected is True
    current["on_connected_change"](False)
    await hass.async_block_till_done()
    assert coordinator.health_snapshot.mqtt_transport_connected is False


async def test_capabilities_are_cached_and_follow_the_link(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    first = coordinator.entity_capabilities
    assert coordinator.entity_capabilities is first
    push_link(coordinator, False)
    await _tick(hass, freezer, GRACE + 1)
    after = coordinator.entity_capabilities
    assert after is not first
    assert after.push_operation.available is False


async def test_plain_ha_primary_keeps_ibh_available(hass: HomeAssistant) -> None:
    """Without the push option nothing changes (IBH stays unknown, available)."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, push=False)
    assert coordinator.entity_capabilities.ibh_running.available is True
    assert not coordinator.entity_capabilities.push_operation.exists


async def test_other_dialects_keep_ibh_available(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY, sn8="171000AU")
    assert coordinator.entity_capabilities.ibh_running.available is True


# -- a push never hides a failed poll --------------------------------------------------


async def test_a_push_after_a_failed_poll_keeps_entities_unavailable(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    coordinator.async_set_update_error(UpdateFailed("poll failed"))
    assert coordinator.last_update_success is False

    energy = bytearray(_frame("0x04"))
    energy[1] = 0x10
    push_energy(coordinator, bytes(energy))
    push_status(coordinator, ITSStatus(raw_body=_frame("0x01")))

    assert coordinator.last_update_success is False
    assert not any(_available(coordinator).values())
    # The pushed data is kept for when the poll recovers.
    assert coordinator.data.ibh_running is True


async def test_a_push_after_a_good_poll_updates_entities(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    energy = bytearray(_frame("0x04"))
    energy[1] = 0x10
    push_energy(coordinator, bytes(energy))
    listener.assert_called()
    assert coordinator.last_update_success is True
    assert coordinator.data.ibh_running is True


async def test_a_retained_replay_does_not_change_last_energy_update(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    push_energy(coordinator, _frame("0x04"))
    first = coordinator.data.last_energy_update
    assert first is not None
    push_energy(coordinator, _frame("0x04"), retain=True)
    assert coordinator.data.last_energy_update == first


# -- pushes never move the poll timer --------------------------------------------------


async def test_frequent_pushes_do_not_starve_the_poll(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    await _running(coordinator, connected=True)
    polls = 0

    async def _fake_update() -> object:
        nonlocal polls
        polls += 1
        return coordinator.data

    coordinator._async_update_data = _fake_update  # type: ignore[method-assign]
    unsub = coordinator.async_add_listener(MagicMock())  # starts the schedule
    # A push every 20 s for 5 minutes; the poll interval is 60 s.
    for _ in range(15):
        freezer.tick(timedelta(seconds=20))
        push_energy(coordinator, _frame("0x04"))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    unsub()
    assert polls >= 4


# -- phone app mode is unchanged --------------------------------------------------------


async def test_phone_app_disconnect_still_marks_everything_unavailable(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    await _running(coordinator, connected=True)
    push_link(coordinator, False)
    assert coordinator.last_update_success is False


async def test_phone_app_push_still_restores_success(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    await _running(coordinator, connected=True)
    coordinator.async_set_update_error(UpdateFailed("x"))
    push_energy(coordinator, _frame("0x04"))
    assert coordinator.last_update_success is True
    assert coordinator.view_context.push_live is True


# -- final round: dialect gating, setup failure, real client wiring --------------------


async def test_no_outage_is_armed_before_push_applies_to_the_dialect(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """While sn8 is unknown push cannot start; that is not an outage."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    coordinator.appliance_meta = {"applianceCode": "APPL1"}  # sn8 unknown
    assert coordinator.sn8 is None
    coordinator.push_supervisor.track_link()
    assert not coordinator.push_supervisor.grace_timer_pending
    await _tick(hass, freezer, 90)
    assert coordinator.push_outage_exceeded is False

    coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
    caps = coordinator.entity_capabilities
    assert caps.push_operation.available is True
    assert caps.ibh_running.available is True


async def test_a_failed_setup_stops_push(hass: HomeAssistant) -> None:
    from custom_components.iletcomfort import async_setup_entry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id="user@example.com:APPL1:setup-fail",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY, CONF_HA_PRIMARY_PUSH: True},
        version=2,
    )
    entry.add_to_hass(hass)
    stopped: list[ILetComfortCoordinator] = []

    async def _stop(self: ILetComfortCoordinator) -> None:
        stopped.append(self)

    with (
        patch.object(ILetComfortCoordinator, "async_first_refresh_with_login"),
        patch.object(ILetComfortCoordinator, "async_stop_push", _stop),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=RuntimeError("platform failed"),
        ),
        pytest.raises(RuntimeError),
    ):
        await async_setup_entry(hass, entry)

    assert len(stopped) == 1
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


def _start_real_client(coordinator: ILetComfortCoordinator):
    """Run the push supervisor's async_start with a fake client class; return its kwargs."""
    return fake_push_client()


async def test_client_link_events_carry_the_token_and_old_ones_are_dropped(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    captured, fake = _start_real_client(coordinator)
    with fake:
        await coordinator.push_supervisor.async_start()
    on_link = captured["on_connected_change"]
    on_link(True)  # type: ignore[operator]
    await hass.async_block_till_done()
    assert coordinator.health_snapshot.mqtt_transport_connected is True

    await coordinator.push_supervisor.async_stop_client()
    after_stop = coordinator.health_snapshot.mqtt_transport_connected
    on_link(False)  # type: ignore[operator]  # the old client disconnects late
    await hass.async_block_till_done()
    assert coordinator.health_snapshot.mqtt_transport_connected == after_stop


async def test_long_outage_and_reconnect_through_the_client_callbacks(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    captured, fake = _start_real_client(coordinator)
    with fake:
        await coordinator.push_supervisor.async_start()
    on_link = captured["on_connected_change"]
    on_energy = captured["on_energy"]
    on_link(True)  # type: ignore[operator]
    await hass.async_block_till_done()
    on_energy(_ibh_energy_frame(), False)  # type: ignore[operator]
    await hass.async_block_till_done()
    assert coordinator.data.ibh_running is True

    on_link(False)  # type: ignore[operator]
    await hass.async_block_till_done()
    await _tick(hass, freezer, 90)
    assert _available(coordinator)["dhw_active"] is False
    on_link(True)  # type: ignore[operator]
    await hass.async_block_till_done()

    assert all(_available(coordinator).values())
    assert coordinator.data.ibh_running is None
    on_energy(_ibh_energy_frame(), False)  # type: ignore[operator]
    await hass.async_block_till_done()
    assert coordinator.data.ibh_running is True


# -- Frames from a stopped push client (#346) ----------------------------------------


def _pushed_status() -> ITSStatus:
    return ITSStatus(raw_body=_frame("0x01"))


def _push_effects(coordinator: ILetComfortCoordinator) -> tuple[object, ...]:
    """Everything a status or energy frame can change on the coordinator."""
    return (
        coordinator.data,
        coordinator.health_snapshot,
        coordinator.push_supervisor.last_live_push_at,
        coordinator.atw_energy_notify,
    )


async def _queue_frames_then(
    hass: HomeAssistant, coordinator: ILetComfortCoordinator, stop: str
) -> tuple[tuple[object, ...], tuple[object, ...]]:
    """Queue a status and an energy frame, stop push, then let the loop run them.

    The client callbacks queue with ``call_soon_threadsafe``; the stop does
    not yield to the loop (the fake client stops at once), so the frames run
    after the stop, as when paho delivers them just before an unload.
    """
    captured, fake = _start_real_client(coordinator)
    with fake:
        await coordinator.push_supervisor.async_start()
    captured["on_connected_change"](True)  # type: ignore[operator]
    await hass.async_block_till_done()

    captured["on_status"](_pushed_status())  # type: ignore[operator]
    captured["on_energy"](_ibh_energy_frame(), False)  # type: ignore[operator]
    if stop == "client":
        await coordinator.push_supervisor.async_stop_client()
    else:
        await coordinator.async_stop_push()
    before = _push_effects(coordinator)
    await hass.async_block_till_done()
    return before, _push_effects(coordinator)


async def test_frames_queued_before_a_client_stop_are_dropped(
    hass: HomeAssistant,
) -> None:
    """A dialect change or client restart stops the client (#346)."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    before, after = await _queue_frames_then(hass, coordinator, "client")
    assert after == before
    assert coordinator.data.ibh_running is None


async def test_frames_queued_before_unload_are_dropped(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    before, after = await _queue_frames_then(hass, coordinator, "unload")
    assert after == before
    assert coordinator.data.ibh_running is None


async def test_frames_queued_before_unload_are_dropped_in_phone_app_mode(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OPERATION_MODE_PHONE_APP)
    before, after = await _queue_frames_then(hass, coordinator, "unload")
    assert after == before
    assert coordinator.data.ibh_running is None


async def test_frames_from_an_old_client_are_dropped_after_a_restart(
    hass: HomeAssistant,
) -> None:
    """A frame from the stopped client must not count for the new client."""
    coordinator = _coordinator(hass, OPERATION_MODE_HA_PRIMARY)
    old, fake = _start_real_client(coordinator)
    with fake:
        await coordinator.push_supervisor.async_start()
    await coordinator.push_supervisor.async_stop_client()
    new, fake = _start_real_client(coordinator)
    with fake:
        await coordinator.push_supervisor.async_start()
    new["on_connected_change"](True)  # type: ignore[operator]
    await hass.async_block_till_done()

    before = _push_effects(coordinator)
    old["on_status"](_pushed_status())  # type: ignore[operator]
    old["on_energy"](_ibh_energy_frame(), False)  # type: ignore[operator]
    await hass.async_block_till_done()
    assert _push_effects(coordinator) == before

    new["on_energy"](_ibh_energy_frame(), False)  # type: ignore[operator]
    await hass.async_block_till_done()
    assert coordinator.data.ibh_running is True


@pytest.mark.parametrize("mode", [OPERATION_MODE_HA_PRIMARY, OPERATION_MODE_PHONE_APP])
async def test_frames_from_the_current_client_still_apply(
    hass: HomeAssistant, mode: str
) -> None:
    coordinator = _coordinator(hass, mode)
    captured, fake = _start_real_client(coordinator)
    with fake:
        await coordinator.push_supervisor.async_start()
    captured["on_connected_change"](True)  # type: ignore[operator]
    await hass.async_block_till_done()
    data = coordinator.data

    captured["on_status"](_pushed_status())  # type: ignore[operator]
    await hass.async_block_till_done()
    assert coordinator.data is not data
    assert coordinator.health_snapshot.last_push_status_at is not None
    assert coordinator.health_snapshot.mqtt_status_fresh is None
    assert coordinator.push_supervisor.last_live_push_at is not None

    captured["on_energy"](_ibh_energy_frame(), False)  # type: ignore[operator]
    await hass.async_block_till_done()
    assert coordinator.data.ibh_running is True
