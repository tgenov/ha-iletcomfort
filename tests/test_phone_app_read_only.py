"""Phone app coexistence mode projects read-only entities (#266)."""

from __future__ import annotations

from dataclasses import fields

import pytest

from custom_components.iletcomfort.api import ITSSensors, decode_its_status
from custom_components.iletcomfort.protocols import (
    EntitySupport,
    ViewContext,
    get_adapter,
    project_climate_view,
    project_entity_capabilities,
    project_zone2_climate_view,
)
from custom_components.iletcomfort.protocols.atw import decode_atw_status
from custom_components.iletcomfort.protocols.views import PHONE_APP_READ_ONLY
from custom_components.iletcomfort.session import SessionPolicy, SessionPolicyError
from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_B
from tests.snapshot_helpers import make_state

ATW_SN8 = "171H120F"
AQUAPURA_SN8 = "171000AU"
KJRH_SN8 = "17100003"

# Kaisai #151: dual zone, heat + cool, DHW, both zones on.
KAISAI = bytes.fromhex(
    "01 1f 3f 00 03 03 23 19 2c 30 37 19 19 05 37 19 19 05 3c 22 3c 14 2c 00 80"
)


def _atw_state():
    return make_state(decode_atw_status(KAISAI), ITSSensors(), sn8=ATW_SN8)


def _legacy_state():
    body = bytearray(50)
    body[0], body[1], body[2], body[3] = 0x01, 0x01, 0x01, 0x4B  # Heat, 40 °C
    status = get_adapter(AQUAPURA_SN8).decode_status(decode_its_status(body))
    return make_state(status, ITSSensors(), sn8=AQUAPURA_SN8)


def _kjrh_state():
    status = get_adapter(KJRH_SN8).decode_status(
        decode_its_status(bytearray(KJRH120L_SNAPSHOT_B))
    )
    return make_state(status, ITSSensors(), sn8=KJRH_SN8)


PHONE = ViewContext(c3_basic_control=True, writes_allowed=False)
PRIMARY = ViewContext(c3_basic_control=True, writes_allowed=True)


def test_view_context_allows_writes_by_default() -> None:
    assert ViewContext().writes_allowed is True


def test_read_only_message_matches_the_session_refusal() -> None:
    with pytest.raises(SessionPolicyError) as err:
        SessionPolicy(operation_mode="phone_app").require_writable()
    assert str(err.value) == PHONE_APP_READ_ONLY


@pytest.mark.parametrize(
    ("sn8", "state_fn"),
    [
        (ATW_SN8, _atw_state),
        (AQUAPURA_SN8, _legacy_state),
        (KJRH_SN8, _kjrh_state),
        (None, lambda: None),  # sn8 unknown and no state yet
    ],
)
def test_phone_app_climate_view_is_read_only(sn8, state_fn) -> None:
    state = state_fn()
    writable = project_climate_view(sn8, state, PRIMARY)
    view = project_climate_view(sn8, state, PHONE)

    assert view.read_only_reason == PHONE_APP_READ_ONLY
    assert view.supports_target_temperature is False
    assert view.supports_turn_on_off is False
    assert view.hvac_modes == (writable.hvac_mode,)
    assert view.settable_hvac_modes == ()
    # What the card shows is unchanged.
    assert view.hvac_mode == writable.hvac_mode
    assert view.target_temperature == writable.target_temperature
    assert view.available == writable.available


def test_phone_app_zone2_view_is_read_only() -> None:
    state = _atw_state()
    view = project_zone2_climate_view(ATW_SN8, state, PHONE)
    shown = project_zone2_climate_view(ATW_SN8, state, PRIMARY)

    assert view.read_only_reason == PHONE_APP_READ_ONLY
    assert view.supports_target_temperature is False
    assert view.supports_turn_on_off is False
    assert view.hvac_mode == shown.hvac_mode
    assert view.target_temperature == shown.target_temperature


@pytest.mark.parametrize(
    ("sn8", "state_fn"),
    [(ATW_SN8, _atw_state), (AQUAPURA_SN8, _legacy_state), (KJRH_SN8, _kjrh_state)],
)
def test_phone_app_capabilities_are_never_writable(sn8, state_fn) -> None:
    ctx = ViewContext(
        c3_basic_control=True, kjrh120l_zone1_latched=True, writes_allowed=False
    )
    caps = project_entity_capabilities(sn8, state_fn(), ctx)
    for f in fields(caps):
        value = getattr(caps, f.name)
        if isinstance(value, EntitySupport):
            assert value.writable is False, f.name


def test_phone_app_does_not_offer_the_c3_opt_in_entities() -> None:
    """The C3 opt-in has no effect in phone-app mode (as if it were off)."""
    state = _atw_state()
    phone = project_entity_capabilities(ATW_SN8, state, PHONE)
    opt_in_off = project_entity_capabilities(
        ATW_SN8, state, ViewContext(c3_basic_control=False)
    )
    assert phone.c3_controls == opt_in_off.c3_controls
    assert phone.zone2_curve == opt_in_off.zone2_curve
    assert phone.fast_dhw.exists == opt_in_off.fast_dhw.exists
    assert phone.tbh == opt_in_off.tbh


def test_phone_app_keeps_removable_capabilities_unchanged() -> None:
    """Changing the mode must never let async_remove_unsupported delete entries."""
    for sn8, state_fn in ((AQUAPURA_SN8, _legacy_state), (KJRH_SN8, _kjrh_state)):
        state = state_fn()
        phone = project_entity_capabilities(sn8, state, PHONE)
        primary = project_entity_capabilities(sn8, state, PRIMARY)
        assert phone.boost.possible == primary.boost.possible
        assert phone.mute.possible == primary.mute.possible
        assert phone.boost.exists == primary.boost.exists
        assert phone.mute.exists == primary.mute.exists


@pytest.mark.parametrize(
    ("sn8", "state_fn"),
    [(ATW_SN8, _atw_state), (AQUAPURA_SN8, _legacy_state), (KJRH_SN8, _kjrh_state)],
)
def test_ha_primary_projections_are_unchanged(sn8, state_fn) -> None:
    state = state_fn()
    adapter = get_adapter(sn8)
    assert project_climate_view(sn8, state, PRIMARY) == adapter.climate_view(
        state.status, PRIMARY
    )
    assert project_zone2_climate_view(sn8, state, PRIMARY) == adapter.zone2_climate_view(
        state.status, PRIMARY
    )
    assert project_entity_capabilities(sn8, state, PRIMARY) == adapter.entity_capabilities(
        state.status, PRIMARY
    )


def test_unknown_sn8_in_phone_app_mode_does_not_wait_for_c3_opt_in_entities() -> None:
    """While sn8 is unknown, phone-app mode treats the C3 opt-in as off."""
    phone = project_entity_capabilities(None, None, PHONE)
    opt_in_off = project_entity_capabilities(None, None, ViewContext(c3_basic_control=False))
    primary = project_entity_capabilities(None, None, PRIMARY)

    assert phone.profile_settled is False
    for name in ("c3_controls", "zone2_curve", "fast_dhw", "tbh"):
        assert getattr(phone, name).possible == getattr(opt_in_off, name).possible
    # HA primary with the opt-in still keeps listening for them.
    assert primary.c3_controls.possible is True


# -- coordinator and entity wiring ---------------------------------------------------


def _coordinator(hass, mode: str):
    from unittest.mock import patch

    from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
    from tests.test_coordinator import _entry_operation_mode

    entry = _entry_operation_mode(mode)
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coordinator = ILetComfortCoordinator(hass, entry)
    return coordinator, cls.return_value


@pytest.mark.parametrize(("mode", "allowed"), [("phone_app", False), ("ha_primary", True)])
async def test_coordinator_view_context_follows_the_operation_mode(hass, mode, allowed):
    coordinator, _client = _coordinator(hass, mode)
    assert coordinator.view_context.writes_allowed is allowed


async def test_phone_app_climate_entity_shows_state_and_refuses_before_sending(hass):
    from homeassistant.components.climate import ClimateEntityFeature, HVACMode
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.iletcomfort.climate import ILetComfortClimate

    coordinator, client = _coordinator(hass, "phone_app")
    coordinator.data = _legacy_state()
    entity = ILetComfortClimate(coordinator)

    assert entity.supported_features == ClimateEntityFeature(0)
    assert entity.hvac_modes == [HVACMode.HEAT]
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.target_temperature == 40.0
    for call in (
        entity.async_set_temperature(temperature=45),
        entity.async_set_hvac_mode(HVACMode.OFF),
        entity.async_turn_off(),
    ):
        with pytest.raises(HomeAssistantError, match="phone app coexistence mode"):
            await call
    client.async_send_hex_command.assert_not_called()


async def test_phone_app_water_heater_has_no_controls(hass):
    from homeassistant.components.water_heater import WaterHeaterEntityFeature

    from custom_components.iletcomfort.water_heater import ILetComfortDhw

    coordinator, _client = _coordinator(hass, "phone_app")
    coordinator.data = _atw_state()
    coordinator.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
    entity = ILetComfortDhw(coordinator)

    assert coordinator.entity_capabilities.dhw_water_heater.exists is True
    assert entity.supported_features == WaterHeaterEntityFeature(0)
