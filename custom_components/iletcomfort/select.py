"""Select entities for the iLetComfort integration."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .commands import (
    SetSilentLevelCommand,
    SetSilentModeCommand,
    SetZoneRunModeCommand,
    ZoneRunModeIntent,
)
from .const import DOMAIN
from .coordinator import ILetComfortCoordinator
from .entity import (
    async_add_kjrh120l_zone1_entities,
    async_add_supported,
    async_remove_unsupported,
    build_device_info,
)
from .protocols.kjrh120l import (
    KJRH120L_RUN_MODE_AUTO,
    KJRH120L_RUN_MODE_COOL,
    KJRH120L_RUN_MODE_HEAT,
)

PARALLEL_UPDATES = 1

MUTE_OPTIONS = ["Off", "Level 1", "Level 2"]
_MUTE_TO_API = {"Off": 0, "Level 1": 1, "Level 2": 2}

# KJRH-120L run mode codes at status body[11] and write field 0x03, from the
# app captures: heat=3, cool=2, auto=5 (2026-12-01). Any other reported code
# shows as no option and cannot be selected.
_KJRH120L_RUN_MODE_OPTIONS = {
    "heat": KJRH120L_RUN_MODE_HEAT,
    "cool": KJRH120L_RUN_MODE_COOL,
    "auto": KJRH120L_RUN_MODE_AUTO,
}

_KJRH120L_RUN_MODE_INTENTS: dict[str, ZoneRunModeIntent] = {
    "heat": "heat",
    "cool": "cool",
    "auto": "auto",
}

# KJRH-120L Silent level (subtype 0x05 field 0x3b): 0 Silent, 1 Super silent.
KJRH120L_SILENT_LEVEL_OPTIONS = ["Silent", "Super silent"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up select entities."""
    coordinator: ILetComfortCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_supported(
        coordinator,
        entry,
        async_add_entities,
        lambda caps: caps.mute,
        lambda: [ILetComfortMuteSelect(coordinator)],
    )
    # Silent Mode used to be created for every model; drop it where unsupported.
    async_remove_unsupported(
        coordinator,
        entry,
        "select",
        [mute_unique_id(coordinator.appliance_code)],
        "mute",
    )
    async_add_kjrh120l_zone1_entities(
        coordinator,
        entry,
        async_add_entities,
        lambda: [
            ILetComfortKjrh120lModeSelect(coordinator),
            ILetComfortKjrh120lSilentLevelSelect(coordinator),
        ],
    )


def mute_unique_id(appliance_code: str) -> str:
    """Return the Silent Mode select unique_id (pinned; see test_hardware_corpus)."""
    return f"{appliance_code}_mute"


class ILetComfortMuteSelect(CoordinatorEntity[ILetComfortCoordinator], SelectEntity):
    """Select entity for mute/silent mode."""

    _attr_has_entity_name = True
    _attr_translation_key = "mute"
    _attr_icon = "mdi:volume-off"
    _attr_options = MUTE_OPTIONS

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = mute_unique_id(coordinator.appliance_code)
        self._attr_device_info = build_device_info(coordinator)

    @property
    def current_option(self) -> str | None:
        state = self.coordinator.data
        if state is None:
            return None
        return {0: "Off", 1: "Level 1", 2: "Level 2"}.get(state.silent_level, "Off")

    async def async_select_option(self, option: str) -> None:
        level = _MUTE_TO_API[option]
        await self.coordinator.async_send_command(SetSilentModeCommand(level=level))


class ILetComfortKjrh120lModeSelect(
    CoordinatorEntity[ILetComfortCoordinator], SelectEntity
):
    """KJRH-120L run mode, Heat, Cool or Auto, written with field 0x03.

    The app sends the mode together with the Zone 1 setpoint. For Heat and
    Cool the setpoint sent here is the current one clamped into the
    destination mode's reported range, so selecting Cool never sends a
    heating target. For Auto no range is decoded, so the current setpoint is
    sent unchanged, as the app did.

    While the Zone 1 weather curve is on or unknown the mode stays readable
    but a change is refused with the projected reason
    (``EntityCapabilities.kjrh120l_zone1_target``), before anything is sent.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "kjrh120l_mode"
    _attr_icon = "mdi:sun-snowflake-variant"

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_options = list(_KJRH120L_RUN_MODE_OPTIONS)
        self._attr_unique_id = f"{coordinator.appliance_code}_kjrh120l_mode"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def current_option(self) -> str | None:
        if self.coordinator.data is None:
            return None
        run_mode = self.coordinator.data.zone1_run_mode
        return run_mode if run_mode in _KJRH120L_RUN_MODE_OPTIONS else None

    async def async_select_option(self, option: str) -> None:
        mode_intent = _KJRH120L_RUN_MODE_INTENTS.get(option)
        if mode_intent is None:
            raise HomeAssistantError(
                f"Unsupported KJRH-120L mode {option!r}",
                translation_domain=DOMAIN,
                translation_key="unsupported_run_mode",
                translation_placeholders={"option": option},
            )
        reason = self.coordinator.entity_capabilities.kjrh120l_zone1_target.read_only_reason
        if reason is not None:
            raise HomeAssistantError(
                reason,
                translation_domain=DOMAIN,
                translation_key="write_refused",
                translation_placeholders={"reason": reason},
            )
        await self.coordinator.async_send_command(
            SetZoneRunModeCommand(zone=1, mode=mode_intent)
        )


class ILetComfortKjrh120lSilentLevelSelect(
    CoordinatorEntity[ILetComfortCoordinator], SelectEntity
):
    """KJRH-120L Silent level, Silent or Super silent (group 02 field 0x3b).

    State is subtype 0x05 body[9]; the entity is unavailable until a 0x05
    reply is decoded. The level is kept while Silent is off, and selecting it
    does not switch Silent on. Each write re-reads subtype 0x05 and sends the
    full Silent block with only the level changed.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "kjrh120l_silent_level"
    _attr_icon = "mdi:volume-low"
    _attr_options = KJRH120L_SILENT_LEVEL_OPTIONS

    def __init__(self, coordinator: ILetComfortCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.appliance_code}_kjrh120l_silent_level"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def _super_silent(self) -> bool | None:
        state = self.coordinator.data
        return state.super_silent_selected if state is not None else None

    @property
    def available(self) -> bool:
        return super().available and self._super_silent is not None

    @property
    def current_option(self) -> str | None:
        super_silent = self._super_silent
        if super_silent is None:
            return None
        return KJRH120L_SILENT_LEVEL_OPTIONS[1 if super_silent else 0]

    async def async_select_option(self, option: str) -> None:
        if option not in KJRH120L_SILENT_LEVEL_OPTIONS:
            raise HomeAssistantError(
                f"Unsupported KJRH-120L Silent level {option!r}",
                translation_domain=DOMAIN,
                translation_key="unsupported_silent_level",
                translation_placeholders={"option": option},
            )
        await self.coordinator.async_send_command(
            SetSilentLevelCommand(
                super_silent=option == KJRH120L_SILENT_LEVEL_OPTIONS[1]
            )
        )
