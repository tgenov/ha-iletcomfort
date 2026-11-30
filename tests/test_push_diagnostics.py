"""MQTT push health in diagnostics and the push-start Repair issue (#316, epic #312)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort import async_unload_entry, const
from custom_components.iletcomfort.api import ITSSensors, ITSStatus
from custom_components.iletcomfort.cloud import AppCert, DollinCloudClient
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
    PUSH_START_REPAIR_ID,
    ILetComfortCoordinator,
)
from custom_components.iletcomfort.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.iletcomfort.mqtt_credentials import MqttCredentialRotator
from custom_components.iletcomfort.session import (
    AuthError,
    DollinSessionManager,
    MemoryTokenStore,
)
from tests.snapshot_helpers import make_state

ATW_SN8 = "171H120F"
APPLIANCE_CODE = "153931629126443"
PUSH_CLS = "custom_components.iletcomfort.coordinator.ILetComfortPushClient"
MONOTONIC = "custom_components.iletcomfort.coordinator.time.monotonic"
SECRET = "SECRET-TOKEN-abc123"


@pytest.fixture(autouse=True)
def _primary_push_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """The feature is hidden until epic #312 is done (#317 flips it)."""
    monkeypatch.setattr(const, "PRIMARY_PUSH_AVAILABLE", True)


def _coordinator(
    hass: HomeAssistant,
    mode: str = OPERATION_MODE_HA_PRIMARY,
    *,
    push: bool | None = True,
    sn8: str | None = ATW_SN8,
) -> tuple[ILetComfortCoordinator, MockConfigEntry]:
    options: dict = {CONF_OPERATION_MODE: mode}
    if push is not None:
        options[CONF_HA_PRIMARY_PUSH] = push
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:{APPLIANCE_CODE}:{mode}:{push}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: APPLIANCE_CODE,
            CONF_REGION: REGION_US,
        },
        options=options,
        version=2,
    )
    entry.add_to_hass(hass)
    coordinator = ILetComfortCoordinator(hass, entry)
    if sn8 is not None:
        coordinator.appliance_meta = {"applianceCode": APPLIANCE_CODE, "sn8": sn8}
    coordinator.async_set_updated_data(
        make_state(ITSStatus(mode=1), ITSSensors(), sn8=coordinator.sn8)
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return coordinator, entry


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, PUSH_START_REPAIR_ID.format(entry_id=entry.entry_id)
    )


class _RejectedMint(AuthError):
    """A mint error whose message carries a secret that must never leak."""


# -- Repair issue ---------------------------------------------------------------


async def test_failed_start_in_ha_primary_creates_repair_and_success_clears_it(
    hass: HomeAssistant,
) -> None:
    coordinator, entry = _coordinator(hass)
    now = [1000.0]
    with patch(PUSH_CLS) as push_cls, patch(MONOTONIC, side_effect=lambda: now[0]):
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
        issue = _issue(hass, entry)
        assert issue is not None
        assert issue.translation_key == "push_start_failed"
        assert issue.severity == ir.IssueSeverity.WARNING
        assert not issue.is_fixable
        # Polling continues, entities stay available.
        assert coordinator.last_update_success is True

        now[0] += 3601
        push_cls.return_value.async_start = AsyncMock()
        coordinator.schedule_push_sync()
        await hass.async_block_till_done()
    assert _issue(hass, entry) is None


async def test_phone_app_start_failure_creates_no_push_repair(hass: HomeAssistant) -> None:
    coordinator, entry = _coordinator(hass, OPERATION_MODE_PHONE_APP, push=None)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
    assert _issue(hass, entry) is None


async def test_toggle_off_clears_a_stale_push_repair(hass: HomeAssistant) -> None:
    """A Repair left from an earlier run is removed once push is not requested."""
    _, entry = _coordinator(hass, push=False)
    ir.async_create_issue(
        hass,
        DOMAIN,
        PUSH_START_REPAIR_ID.format(entry_id=entry.entry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="push_start_failed",
    )
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_sync_push()
    assert _issue(hass, entry) is None


async def test_dialect_change_away_from_atw_clears_push_repair(hass: HomeAssistant) -> None:
    coordinator, entry = _coordinator(hass)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
        assert _issue(hass, entry) is not None
        coordinator.appliance_meta = {"applianceCode": APPLIANCE_CODE, "sn8": "171000AU"}
        await coordinator.async_sync_push()
    assert _issue(hass, entry) is None


async def test_poll_after_dialect_change_clears_push_repair(hass: HomeAssistant) -> None:
    """The poll path (schedule_push_sync) clears the Repair, not only a sync call."""
    coordinator, entry = _coordinator(hass)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
    assert _issue(hass, entry) is not None
    coordinator.appliance_meta = {"applianceCode": APPLIANCE_CODE, "sn8": "171000AU"}
    coordinator.schedule_push_sync()
    assert _issue(hass, entry) is None
    assert coordinator.push_diagnostics()["last_start_error"] is None


async def test_unload_removes_push_repair(hass: HomeAssistant) -> None:
    coordinator, entry = _coordinator(hass)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
    assert _issue(hass, entry) is not None
    coordinator.energy_sync = None
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry)
    assert _issue(hass, entry) is None


# -- diagnostics ------------------------------------------------------------------


async def test_diagnostics_push_block_after_failed_start_has_no_secret(
    hass: HomeAssistant,
) -> None:
    coordinator, entry = _coordinator(hass)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(
            side_effect=_RejectedMint(f"token {SECRET} rejected", code=14005)
        )
        await coordinator.async_sync_push()

    result = await async_get_config_entry_diagnostics(hass, entry)
    push = result["coordinator"]["push"]
    assert push["requested"] is True
    assert push["running"] is False
    assert push["last_start_error"] == {"type": "_RejectedMint", "code": 14005}
    retry = datetime.fromisoformat(push["next_start_retry_at"])
    assert timedelta(minutes=59) < retry - datetime.now(timezone.utc) <= timedelta(hours=1)
    assert push["certificate_expires_at"] is None
    dumped = json.dumps(result)
    assert SECRET not in dumped
    assert APPLIANCE_CODE not in dumped


async def test_diagnostics_push_block_while_running(hass: HomeAssistant) -> None:
    coordinator, entry = _coordinator(hass)
    expires = datetime(2027, 1, 1, tzinfo=timezone.utc)
    with patch(PUSH_CLS) as push_cls:
        client = push_cls.return_value
        client.async_start = AsyncMock()
        type(client).certificate_expires_at = PropertyMock(return_value=expires)
        await coordinator.async_sync_push()
        coordinator._apply_push_connected(True)
        coordinator._apply_push_energy(bytes([0x04]) + bytes(20))

        result = await async_get_config_entry_diagnostics(hass, entry)
    push = result["coordinator"]["push"]
    assert push == {
        "requested": True,
        "wanted": True,
        "running": True,
        "mqtt_transport_connected": True,
        "mqtt_status_fresh": push["mqtt_status_fresh"],
        "seconds_since_last_push": push["seconds_since_last_push"],
        "certificate_expires_at": "2027-01-01T00:00:00+00:00",
        "last_start_error": None,
        "next_start_retry_at": None,
        "retry_due": False,
        "last_renewal_error": None,
        "last_renewal_failed_at": None,
    }
    assert push["seconds_since_last_push"] is not None
    assert 0 <= push["seconds_since_last_push"] < 5
    json.dumps(result)


async def test_diagnostics_push_block_without_push(hass: HomeAssistant) -> None:
    _, entry = _coordinator(hass, push=False)
    result = await async_get_config_entry_diagnostics(hass, entry)
    push = result["coordinator"]["push"]
    assert push["requested"] is False
    assert push["wanted"] is False
    assert push["running"] is False
    assert push["last_start_error"] is None
    assert push["next_start_retry_at"] is None
    assert push["seconds_since_last_push"] is None


# -- certificate expiry on the rotator --------------------------------------------


async def test_rotator_reports_certificate_expiry_and_clears_it_on_stop() -> None:
    expires = datetime(2027, 1, 1, tzinfo=timezone.utc)
    cert = AppCert(private_key="k", certificate_pem="pem", endpoint="e", port=8883)
    creds = MagicMock()
    rotator: MqttCredentialRotator[object] = MqttCredentialRotator(
        get_certificate=AsyncMock(return_value=cert),
        connect=AsyncMock(return_value=object()),
        retire=AsyncMock(),
        schedule_later=MagicMock(),
        trigger_renewal=MagicMock(),
        materialize=AsyncMock(return_value=creds),
        cleanup_credentials=AsyncMock(),
        expiry_fn=lambda _pem: expires,
        now_fn=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    assert rotator.certificate_expires_at is None
    await rotator.async_start()
    assert rotator.certificate_expires_at == expires
    await rotator.async_stop()
    assert rotator.certificate_expires_at is None


async def test_rotator_unreadable_expiry_is_none() -> None:
    cert = AppCert(private_key="k", certificate_pem="pem", endpoint="e", port=8883)

    def _bad(_pem: str) -> datetime:
        raise ValueError("bad pem")

    rotator: MqttCredentialRotator[object] = MqttCredentialRotator(
        get_certificate=AsyncMock(return_value=cert),
        connect=AsyncMock(return_value=object()),
        retire=AsyncMock(),
        schedule_later=MagicMock(),
        trigger_renewal=MagicMock(),
        materialize=AsyncMock(return_value=MagicMock()),
        cleanup_credentials=AsyncMock(),
        expiry_fn=_bad,
    )
    await rotator.async_start()
    assert rotator.certificate_expires_at is None


# -- one login for a rotation and a poll at the same time ----------------------------


async def test_rotation_and_poll_reauth_share_one_login() -> None:
    """A certificate mint and a poll that both get 14005 cause one login (#316)."""
    client = MagicMock(spec=DollinCloudClient)
    client.access_token = "stale-token"
    logins = 0

    async def _login() -> None:
        nonlocal logins
        logins += 1
        await asyncio.sleep(0.01)
        client.access_token = f"fresh-{logins}"

    def _create_app_cert() -> AppCert:
        if client.access_token == "stale-token":
            raise AuthError("rejected", code=14005)
        return AppCert(private_key="k", certificate_pem="pem", endpoint="e", port=8883)

    client.create_app_cert.side_effect = _create_app_cert
    session = DollinSessionManager(
        client,
        email="u@example.com",
        password="pw",
        token_store=MemoryTokenStore("stale-token"),
        reauth_hook=_login,
    )

    async def _poll() -> str:
        if client.access_token == "stale-token":
            await asyncio.sleep(0)
            raise AuthError("rejected", code=14005)
        return client.access_token

    cert, polled = await asyncio.gather(
        session.async_mint_mqtt_certificate(),
        session.async_run_authenticated_coro(_poll, reason="poll"),
    )
    assert logins == 1
    assert cert.certificate_pem == "pem"
    assert polled == "fresh-1"


# -- review round (#316) --------------------------------------------------------------


def _rotator(
    *,
    get_certificate: AsyncMock,
    connect: AsyncMock | None = None,
    on_renewal_failed: MagicMock | None = None,
    expires: datetime = datetime(2027, 1, 1, tzinfo=timezone.utc),
) -> MqttCredentialRotator[object]:
    return MqttCredentialRotator(
        get_certificate=get_certificate,
        connect=connect or AsyncMock(return_value=object()),
        retire=AsyncMock(),
        schedule_later=MagicMock(),
        trigger_renewal=MagicMock(),
        materialize=AsyncMock(return_value=MagicMock()),
        cleanup_credentials=AsyncMock(),
        expiry_fn=lambda _pem: expires,
        now_fn=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc),
        on_renewal_failed=on_renewal_failed,
    )


def _cert() -> AppCert:
    return AppCert(private_key="k", certificate_pem="pem", endpoint="e", port=8883)


async def test_rotator_records_mint_and_connect_renewal_failures() -> None:
    failed = MagicMock()
    mint = AsyncMock(return_value=_cert())
    connect = AsyncMock(return_value=object())
    rotator = _rotator(get_certificate=mint, connect=connect, on_renewal_failed=failed)
    await rotator.async_start()
    assert rotator.last_renewal_error is None
    assert rotator.last_renewal_failed_at is None

    mint.side_effect = AuthError(f"token {SECRET}", code=14005)
    assert await rotator.async_renew() is False
    assert rotator.last_renewal_error == {"type": "AuthError", "code": 14005}
    assert rotator.last_renewal_failed_at is not None
    failed.assert_called_once()

    mint.side_effect = None
    mint.return_value = _cert()
    connect.side_effect = OSError("broker refused")
    assert await rotator.async_renew() is False
    assert rotator.last_renewal_error == {"type": "OSError", "code": None}
    assert failed.call_count == 2

    connect.side_effect = None
    assert await rotator.async_renew() is True
    assert rotator.last_renewal_error is None
    assert rotator.last_renewal_failed_at is None


async def test_error_code_is_kept_only_when_int_or_str() -> None:
    mint = AsyncMock(return_value=_cert())
    rotator = _rotator(get_certificate=mint)
    await rotator.async_start()

    class _Odd(Exception):
        code = {"token": SECRET}

    mint.side_effect = _Odd("x")
    await rotator.async_renew()
    assert rotator.last_renewal_error == {"type": "_Odd", "code": None}

    class _StrCode(Exception):
        code = "E8"

    mint.side_effect = _StrCode("x")
    await rotator.async_renew()
    assert rotator.last_renewal_error == {"type": "_StrCode", "code": "E8"}


async def test_start_error_code_is_kept_only_when_int_or_str(hass: HomeAssistant) -> None:
    class _Odd(Exception):
        code = object()

    coordinator, _ = _coordinator(hass)
    with patch(PUSH_CLS) as push_cls:
        push_cls.return_value.async_start = AsyncMock(side_effect=_Odd("x"))
        await coordinator.async_sync_push()
    assert coordinator.push_diagnostics()["last_start_error"] == {"type": "_Odd", "code": None}


def _running_client(push_cls: MagicMock, *, expires: datetime) -> MagicMock:
    client = push_cls.return_value
    client.async_start = AsyncMock()
    type(client).certificate_expires_at = PropertyMock(return_value=expires)
    type(client).last_renewal_error = PropertyMock(
        return_value={"type": "AuthError", "code": 14005}
    )
    type(client).last_renewal_failed_at = PropertyMock(
        return_value=datetime(2026, 12, 1, tzinfo=timezone.utc)
    )
    return client


async def test_expired_certificate_and_failed_renewal_raise_repair_until_push_runs(
    hass: HomeAssistant,
) -> None:
    coordinator, entry = _coordinator(hass)
    past = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with patch(PUSH_CLS) as push_cls:
        _running_client(push_cls, expires=past)
        await coordinator.async_sync_push()
        coordinator._apply_push_connected(True)
        assert _issue(hass, entry) is None

        coordinator._on_push_renewal_failed()
        assert _issue(hass, entry) is not None
        coordinator._apply_push_connected(True)
        assert _issue(hass, entry) is None

        # The link drops while the expired certificate cannot be renewed.
        coordinator._apply_push_connected(False)
        assert _issue(hass, entry) is not None


async def test_failed_renewal_with_valid_certificate_is_diagnostics_only(
    hass: HomeAssistant,
) -> None:
    coordinator, entry = _coordinator(hass)
    future = datetime.now(timezone.utc) + timedelta(days=5)
    with patch(PUSH_CLS) as push_cls:
        _running_client(push_cls, expires=future)
        await coordinator.async_sync_push()
        coordinator._on_push_renewal_failed()
        coordinator._apply_push_connected(False)
    assert _issue(hass, entry) is None


async def test_phone_app_expired_renewal_creates_no_repair(hass: HomeAssistant) -> None:
    coordinator, entry = _coordinator(hass, OPERATION_MODE_PHONE_APP, push=None)
    past = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with patch(PUSH_CLS) as push_cls:
        _running_client(push_cls, expires=past)
        await coordinator.async_sync_push()
        coordinator._on_push_renewal_failed()
        coordinator._apply_push_connected(False)
    assert _issue(hass, entry) is None
    assert coordinator.push_diagnostics()["last_renewal_error"] == {
        "type": "AuthError",
        "code": 14005,
    }


async def test_repair_is_created_once_across_hourly_retry_failures(
    hass: HomeAssistant,
) -> None:
    coordinator, _ = _coordinator(hass)
    now = [1000.0]
    with (
        patch(PUSH_CLS) as push_cls,
        patch(MONOTONIC, side_effect=lambda: now[0]),
        patch(
            "custom_components.iletcomfort.coordinator.ir.async_create_issue",
            wraps=ir.async_create_issue,
        ) as create,
    ):
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
        for _ in range(3):
            now[0] += 3601
            coordinator.schedule_push_sync()
            await hass.async_block_till_done()
        assert push_cls.call_count == 4
    pushes = [c for c in create.call_args_list if c.kwargs.get("translation_key") == "push_start_failed"]
    assert len(pushes) == 1


async def test_retry_time_shows_due_and_clears_on_dialect_change(
    hass: HomeAssistant,
) -> None:
    coordinator, _ = _coordinator(hass)
    now = [1000.0]
    with patch(PUSH_CLS) as push_cls, patch(MONOTONIC, side_effect=lambda: now[0]):
        push_cls.return_value.async_start = AsyncMock(side_effect=RuntimeError("mint"))
        await coordinator.async_sync_push()
        diag = coordinator.push_diagnostics()
        assert diag["next_start_retry_at"] is not None
        assert diag["retry_due"] is False

        now[0] += 3601
        diag = coordinator.push_diagnostics()
        assert diag["next_start_retry_at"] is not None
        assert diag["retry_due"] is True

        coordinator.appliance_meta = {"applianceCode": APPLIANCE_CODE, "sn8": "171000AU"}
        diag = coordinator.push_diagnostics()
    assert diag["next_start_retry_at"] is None
    assert diag["retry_due"] is False


async def test_retained_energy_frame_does_not_count_as_a_live_push(
    hass: HomeAssistant,
) -> None:
    coordinator, _ = _coordinator(hass)
    now = [1000.0]
    with patch(MONOTONIC, side_effect=lambda: now[0]):
        coordinator._apply_push_energy(bytes([0x04]) + bytes(20), True)
        assert coordinator.push_diagnostics()["seconds_since_last_push"] is None
        coordinator._apply_push_energy(bytes([0x04]) + bytes(20), False)
        now[0] += 12
        coordinator._apply_push_energy(bytes([0x04]) + bytes(20), True)
        assert coordinator.push_diagnostics()["seconds_since_last_push"] == 12.0


async def test_push_block_golden_while_running_with_renewal_error(
    hass: HomeAssistant,
) -> None:
    """The full push block for one running, recently pushed client (#316)."""
    coordinator, entry = _coordinator(hass)
    now = [5000.0]
    with patch(PUSH_CLS) as push_cls, patch(MONOTONIC, side_effect=lambda: now[0]):
        _running_client(push_cls, expires=datetime(2027, 1, 1, tzinfo=timezone.utc))
        await coordinator.async_sync_push()
        coordinator._apply_push_connected(True)
        coordinator._apply_push_energy(bytes([0x04]) + bytes(20), False)
        now[0] += 30
        result = await async_get_config_entry_diagnostics(hass, entry)
    push = result["coordinator"]["push"]
    push.pop("mqtt_status_fresh")
    assert push == {
        "requested": True,
        "wanted": True,
        "running": True,
        "mqtt_transport_connected": True,
        "seconds_since_last_push": 30.0,
        "certificate_expires_at": "2027-01-01T00:00:00+00:00",
        "last_start_error": None,
        "next_start_retry_at": None,
        "retry_due": False,
        "last_renewal_error": {"type": "AuthError", "code": 14005},
        "last_renewal_failed_at": "2026-12-01T00:00:00+00:00",
    }
    assert SECRET not in json.dumps(result)
