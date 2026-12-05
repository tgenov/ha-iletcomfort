"""The iLetComfort Heat Pump integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from . import energy_sync, probe_capture
from .const import (
    CONF_APPLIANCE_CODE,
    CONF_HA_PRIMARY_PUSH,
    CONF_REGION,
    DEFAULT_REGION,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import (
    OFFLINE_REPAIR_ID,
    PUSH_START_REPAIR_ID,
    ILetComfortCoordinator,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration services."""
    energy_sync.async_setup_services(hass)
    probe_capture.async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up iLetComfort from a config entry."""
    coordinator = ILetComfortCoordinator(hass, entry)
    try:
        return await _async_setup_with(hass, entry, coordinator)
    except BaseException:
        # A setup that fails (or is cancelled) after push started must not
        # leave the MQTT client or its grace timer behind (#315): HA does not
        # call unload for it, and a retry builds a new coordinator.
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        await coordinator.async_stop_push()
        raise


async def _async_setup_with(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: ILetComfortCoordinator
) -> bool:
    """Run the setup steps for ``coordinator``."""
    await coordinator.async_first_refresh_with_login()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Build the sync before the platforms, so that the sensor platform can add
    # the energy-history sensors (#275), and start it after them.
    sync = energy_sync.async_build_entry_sync(hass, entry, coordinator)
    coordinator.energy_sync = sync
    forwarded = False
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        forwarded = True
    finally:
        if sync is not None and not forwarded:
            # Also on cancellation: close the energy client of a sync that
            # never started.
            coordinator.energy_sync = None
            await sync.async_stop()

    # After the setup login: in phone app mode this is the only sync (#278).
    if sync is not None:
        await sync.async_start()
    return True


def _reload_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """Return the options that decide a reload.

    A missing ``ha_primary_push`` and a stored False mean the same, so the
    first options save after an upgrade (which stores False) does not reload
    the entry (#313).
    """
    result = dict(options)
    if not result.get(CONF_HA_PRIMARY_PUSH):
        result.pop(CONF_HA_PRIMARY_PUSH, None)
    return result


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its operation mode changes.

    Update listeners also fire on data-only updates, such as the KJRH-120L
    Zone 1 capability latch. Those leave the options unchanged and need no
    reload, because the platforms add the new entities themselves.
    """
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        # Not loaded, or the unload is running: a late data update (for
        # example from the energy sync) must not reload the entry.
        return
    if _reload_options(entry.options) == _reload_options(coordinator.options_snapshot):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # Stop the energy sync before the coordinator leaves hass.data: a
        # running backfill must not update the entry after that. A failed
        # platform unload keeps the entry loaded, so the sync keeps running.
        loaded = hass.data[DOMAIN][entry.entry_id]
        if loaded.energy_sync is not None:
            await loaded.energy_sync.async_stop()
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_stop_push()
        await hass.async_add_executor_job(coordinator.client.close)
        ir.async_delete_issue(
            hass, DOMAIN, OFFLINE_REPAIR_ID.format(entry_id=entry.entry_id),
        )
        ir.async_delete_issue(
            hass, DOMAIN, PUSH_START_REPAIR_ID.format(entry_id=entry.entry_id),
        )
        energy_sync.async_delete_repairs(hass, entry.entry_id)
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entries from older formats."""
    if entry.version == 1:
        data = {**entry.data}
        data.setdefault(CONF_REGION, DEFAULT_REGION)

        email = data.get(CONF_EMAIL, "")
        appliance_code = data.get(CONF_APPLIANCE_CODE, "")
        new_unique_id = f"{email.lower()}:{appliance_code}"

        await hass.async_add_executor_job(
            _migrate_shared_token_file, hass, entry,
        )

        hass.config_entries.async_update_entry(
            entry,
            data=data,
            unique_id=new_unique_id,
            version=2,
        )
        _LOGGER.info(
            "Migrated entry %s to v2 (unique_id=%s, region=%s)",
            entry.entry_id, new_unique_id, data[CONF_REGION],
        )

    return True


def _migrate_shared_token_file(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Rename `.storage/iletcomfort_token` → `iletcomfort_token_<entry_id>`.

    Pre-v2 the token cache was a single shared file. Carrying it forward
    avoids forcing a re-login after the upgrade.
    """
    storage = Path(hass.config.path(".storage"))
    old_path = storage / "iletcomfort_token"
    new_path = storage / f"iletcomfort_token_{entry.entry_id}"

    if old_path.exists() and not new_path.exists():
        old_path.rename(new_path)
        _LOGGER.info(
            "Migrated shared token file to per-entry path: %s", new_path,
        )
