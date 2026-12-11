"""Tests for the iLetComfort config flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import TextSelector, TextSelectorType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import ApiError, AuthError
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    OPERATION_MODE_PHONE_APP,
    REGION_EU,
    REGION_US,
)

EMAIL = "user@example.com"
PASSWORD = "s3cret"

ONE_APPLIANCE = [
    {"applianceCode": "APPL1", "applianceName": "Heat Pump"},
]
TWO_APPLIANCES = [
    {"applianceCode": "APPL1", "applianceName": "Garage HP"},
    {"applianceCode": "APPL2", "applianceName": "House HP"},
]


def _patch_client(*, login_return=None, login_side_effect=None,
                  appliances=None, list_side_effect=None):
    """Patch ILetComfortClient used by the config flow.

    Returns the MagicMock class so callers can inspect constructor args.
    """
    mock_instance = MagicMock()

    if login_side_effect is not None:
        mock_instance.async_login = AsyncMock(side_effect=login_side_effect)
    else:
        mock_instance.async_login = AsyncMock(
            return_value=login_return or {"accessToken": "tok", "uid": "1"}
        )

    if list_side_effect is not None:
        mock_instance.async_list_appliances = AsyncMock(side_effect=list_side_effect)
    else:
        mock_instance.async_list_appliances = AsyncMock(return_value=appliances or [])

    mock_cls = MagicMock(return_value=mock_instance)
    return patch(
        "custom_components.iletcomfort.config_flow.ILetComfortClient",
        mock_cls,
    ), mock_cls, mock_instance


async def test_user_step_form_renders(hass: HomeAssistant):
    """Initial user step should render the form, no errors."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}


async def test_user_step_us_region_advances_to_device_step(hass: HomeAssistant):
    """Successful US login with one device → advance to device step."""
    patcher, mock_cls, mock_instance = _patch_client(
        appliances=ONE_APPLIANCE,
    )
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "device"
    # Client must be built with the US base URL.
    mock_cls.assert_called_once()
    kwargs = mock_cls.call_args.kwargs
    assert kwargs["api_base"] == "https://us.dollin.net"
    mock_instance.async_login.assert_called_once_with(EMAIL, PASSWORD)


async def test_user_step_eu_region_uses_eu_api_base(hass: HomeAssistant):
    """Selecting EU must route the client to eu.dollin.net."""
    patcher, mock_cls, _ = _patch_client(appliances=ONE_APPLIANCE)
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_EU,
            },
        )

    assert mock_cls.call_args.kwargs["api_base"] == "https://eu.dollin.net"


async def test_auth_error_maps_to_invalid_auth(hass: HomeAssistant):
    """AuthError from the client must produce 'invalid_auth', not 'cannot_connect'."""
    patcher, _, _ = _patch_client(login_side_effect=AuthError("bad password"))
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientConnectionError("connection refused"),
        TimeoutError("timed out"),
        aiohttp.ClientError("generic transport failure"),
    ],
)
async def test_network_errors_map_to_cannot_connect(
    hass: HomeAssistant, exc: Exception
):
    """aiohttp/TimeoutError transport failures from the client must produce 'cannot_connect'."""
    patcher, _, _ = _patch_client(login_side_effect=exc)
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["errors"] == {"base": "cannot_connect"}


async def test_api_error_maps_to_api_error(hass: HomeAssistant):
    """Non-auth API errors (e.g. signature failed) → api_error, not cannot_connect."""
    patcher, _, _ = _patch_client(
        login_side_effect=ApiError("code=3301, msg=Signature Failed")
    )
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["errors"] == {"base": "api_error"}


async def test_discovery_request_exception_maps_to_cannot_connect(
    hass: HomeAssistant,
):
    """Login OK but list_appliances raises RequestException → cannot_connect."""
    patcher, _, mock_instance = _patch_client()
    # Override discovery to raise after login succeeds.
    mock_instance.async_list_appliances.side_effect = (
        aiohttp.ClientConnectionError("transient")
    )
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_discovery_api_error_maps_to_api_error(hass: HomeAssistant):
    """Login OK but list_appliances raises ApiError → api_error, not cannot_connect."""
    patcher, _, mock_instance = _patch_client()
    mock_instance.async_list_appliances.side_effect = ApiError(
        "code=1214, msg=Unsupported"
    )
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "api_error"}


async def test_empty_appliance_list_shows_no_devices(hass: HomeAssistant):
    """Login succeeds but no appliances on account → 'no_devices'."""
    patcher, _, _ = _patch_client(appliances=[])
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "no_devices"}


async def test_device_step_creates_entry_with_full_data(hass: HomeAssistant):
    """Picking a device must create an entry with email/password/region/code."""
    patcher, _, _ = _patch_client(appliances=ONE_APPLIANCE)
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_EU,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_APPLIANCE_CODE: "APPL1"},
        )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["title"] == "iLetComfort (Heat Pump)"
    assert result["data"] == {
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: PASSWORD,
        CONF_REGION: REGION_EU,
        CONF_APPLIANCE_CODE: "APPL1",
    }


async def test_device_step_unique_id_is_email_plus_code(hass: HomeAssistant):
    """Unique ID format must be '<lowercase email>:<appliance code>'."""
    patcher, _, _ = _patch_client(appliances=ONE_APPLIANCE)
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: "User@Example.com",
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_APPLIANCE_CODE: "APPL1"},
        )

    entry = next(iter(hass.config_entries.async_entries(DOMAIN)))
    assert entry.unique_id == "user@example.com:APPL1"


async def test_multi_device_account_can_add_each_device_separately(
    hass: HomeAssistant,
):
    """Two devices on the same account → two entries with different unique IDs."""
    patcher, _, _ = _patch_client(appliances=TWO_APPLIANCES)
    with patcher:
        # First device
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_APPLIANCE_CODE: "APPL1"},
        )
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

        # Second device on same account
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_APPLIANCE_CODE: "APPL2"},
        )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    unique_ids = {e.unique_id for e in hass.config_entries.async_entries(DOMAIN)}
    assert unique_ids == {f"{EMAIL}:APPL1", f"{EMAIL}:APPL2"}


async def test_same_device_added_twice_aborts(hass: HomeAssistant):
    """Re-adding the same email+appliance must abort 'already_configured'."""
    # Pre-existing entry, v2 format.
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_REGION: REGION_US,
            CONF_APPLIANCE_CODE: "APPL1",
        },
        version=2,
    ).add_to_hass(hass)

    patcher, _, _ = _patch_client(appliances=ONE_APPLIANCE)
    with patcher:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_APPLIANCE_CODE: "APPL1"},
        )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- options flow: MQTT push toggle (issue #55) ------------------------------

async def test_options_flow_defaults_to_ha_primary_mode(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1", CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "init"
    schema_keys = {str(k.schema): k for k in result["data_schema"].schema}
    assert CONF_OPERATION_MODE in schema_keys
    assert schema_keys[CONF_OPERATION_MODE].default() == OPERATION_MODE_HA_PRIMARY


async def test_options_flow_selects_phone_app_mode(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1", CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP},
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_OPERATION_MODE] == OPERATION_MODE_PHONE_APP
    assert entry.options.get("energy_history_import") is False


async def test_legacy_push_option_defaults_to_phone_app_mode(
    hass: HomeAssistant,
):
    """The v0.9-v0.11 boolean option is represented by the new explicit mode."""
    from custom_components.iletcomfort.const import CONF_ENABLE_MQTT_PUSH

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_ENABLE_MQTT_PUSH: True},
        version=2,
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema_keys = {str(k.schema): k for k in result["data_schema"].schema}

    assert schema_keys[CONF_OPERATION_MODE].default() == OPERATION_MODE_PHONE_APP


async def test_reauth_flow_updates_credentials_and_reloads(hass: HomeAssistant):
    """Re-authentication updates password/region on the existing entry and reloads."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: "old-password",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    patcher, mock_cls, _ = _patch_client(appliances=ONE_APPLIANCE)
    with (
        patcher,
        patch.object(hass.config_entries, "async_reload", return_value=True) as mock_reload,
    ):
        result = await entry.start_reauth_flow(hass)
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: "new-password",
                CONF_REGION: REGION_EU,
            },
        )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-password"
    assert entry.data[CONF_REGION] == REGION_EU
    mock_cls.assert_called_once()
    assert mock_cls.call_args.kwargs["api_base"] == "https://eu.dollin.net"
    assert mock_cls.call_args.kwargs["websession"] is not None
    mock_reload.assert_called_once_with(entry.entry_id)


async def test_reauth_flow_aborts_on_unique_id_mismatch(hass: HomeAssistant):
    """Re-authentication with a different account aborts with unique_id_mismatch."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    patcher, _, _ = _patch_client(appliances=ONE_APPLIANCE)
    with patcher:
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: "other@example.com",
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"


async def test_reauth_flow_invalid_auth_and_missing_device(hass: HomeAssistant):
    """Re-authentication reports invalid_auth and device_not_found errors cleanly."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    patcher, _, _ = _patch_client(login_side_effect=AuthError("bad creds"))
    with patcher:
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: "wrong",
                CONF_REGION: REGION_US,
            },
        )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    patcher2, _, _ = _patch_client(
        appliances=[{"applianceCode": "OTHER_APPL", "applianceName": "Other"}]
    )
    with patcher2:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
            },
        )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "device_not_found"}


async def test_reconfigure_flow_updates_credentials_region_and_mode(hass: HomeAssistant):
    """Reconfiguration updates credentials, region, and operation mode without deleting entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY},
        version=2,
    )
    entry.add_to_hass(hass)

    patcher, mock_cls, _ = _patch_client(appliances=ONE_APPLIANCE)
    with (
        patcher,
        patch.object(hass.config_entries, "async_reload", return_value=True) as mock_reload,
    ):
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "reconfigure"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: "updated-password",
                CONF_REGION: REGION_EU,
                CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP,
            },
        )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "updated-password"
    assert entry.data[CONF_REGION] == REGION_EU
    assert entry.options[CONF_OPERATION_MODE] == OPERATION_MODE_PHONE_APP
    mock_cls.assert_called_once()
    assert mock_cls.call_args.kwargs["api_base"] == "https://eu.dollin.net"
    assert mock_cls.call_args.kwargs["websession"] is not None
    mock_reload.assert_called_once_with(entry.entry_id)


async def test_reconfigure_flow_aborts_on_unique_id_mismatch(hass: HomeAssistant):
    """Reconfiguration with a different account aborts with unique_id_mismatch."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    patcher, _, _ = _patch_client(appliances=ONE_APPLIANCE)
    with patcher:
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_EMAIL: "different@example.com",
                CONF_PASSWORD: PASSWORD,
                CONF_REGION: REGION_US,
                CONF_OPERATION_MODE: OPERATION_MODE_HA_PRIMARY,
            },
        )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"


def _assert_password_field_is_masked(result) -> None:
    """The password field must render as a masked password input (HACS review)."""
    fields = {str(k.schema): v for k, v in result["data_schema"].schema.items()}
    password = fields[CONF_PASSWORD]
    assert isinstance(password, TextSelector)
    assert password.config["type"] == TextSelectorType.PASSWORD


async def test_password_field_is_masked_in_user_reauth_and_reconfigure(
    hass: HomeAssistant,
):
    """User, reauth and reconfigure forms all mask the account password."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    _assert_password_field_is_masked(result)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{EMAIL}:APPL1",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_US,
        },
        version=2,
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    _assert_password_field_is_masked(result)

    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    _assert_password_field_is_masked(result)
