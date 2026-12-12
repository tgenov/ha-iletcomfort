"""Select entities for the iLetComfort integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .commands import (
    HeatPumpCommand,
    SetSilentLevelCommand,
    SetSilentModeCommand,
    SetZoneRunModeCommand,
    ZoneRunModeIntent,
)
from .const import DOMAIN
from .coordinator import ILetComfortCoordinator
from .entity import (
    CapabilityGatedEntity,
    SupportSelector,
    async_add_supported,
    async_remove_unsupported,
    build_device_info,
)
from .protocols import HeatPumpState

PARALLEL_UPDATES = 1

MUTE_OPTIONS = ["Off", "Level 1", "Level 2"]
_MUTE_TO_API = {"Off": 0, "Level 1": 1, "Level 2": 2}

# KJRH-120L run mode intents mapped to wire codes by the dialect (heat=3,
# cool=2, auto=5, 2026-12-01). Any other reported mode shows as no option
# and cannot be selected.
_KJRH120L_RUN_MODE_OPTIONS: dict[str, ZoneRunModeIntent] = {
    "heat": "heat",
    "cool": "cool",
    "auto": "auto",
}

# KJRH-120L Silent level (subtype 0x05 field 0x3b): 0 Silent, 1 Super silent.
KJRH120L_SILENT_LEVEL_OPTIONS = ["Silent", "Super silent"]


@dataclass(frozen=True, kw_only=True)
class ILetComfortSelectDescription(SelectEntityDescription):
    """Declarative select description backed by ``HeatPumpState`` + ``HeatPumpCommand``."""

    current_option_fn: Callable[[HeatPumpState], str | None]
    command_fn: Callable[[str], HeatPumpCommand]
    available_fn: Callable[[HeatPumpState], bool] | None = None
    support_fn: SupportSelector | None = None


def _kjrh120l_mode_command(option: str) -> HeatPumpCommand:
    """Build a KJRH-120L Zone 1 run-mode command, rejecting unknown options."""
    mode_intent = _KJRH120L_RUN_MODE_OPTIONS.get(option)
    if mode_intent is None:
        raise HomeAssistantError(
            f"Unsupported KJRH-120L mode {option!r}",
            translation_domain=DOMAIN,
            translation_key="unsupported_run_mode",
            translation_placeholders={"option": option},
        )
    return SetZoneRunModeCommand(zone=1, mode=mode_intent)


def _kjrh120l_silent_level_command(option: str) -> HeatPumpCommand:
    """Build a KJRH-120L Silent-level command, rejecting unknown options."""
    if option not in KJRH120L_SILENT_LEVEL_OPTIONS:
        raise HomeAssistantError(
            f"Unsupported KJRH-120L Silent level {option!r}",
            translation_domain=DOMAIN,
            translation_key="unsupported_silent_level",
            translation_placeholders={"option": option},
        )
    return SetSilentLevelCommand(
        super_silent=option == KJRH120L_SILENT_LEVEL_OPTIONS[1]
    )


MUTE_SELECT_DESCRIPTION = ILetComfortSelectDescription(
    key="mute",
    translation_key="mute",
    icon="mdi:volume-off",
    options=MUTE_OPTIONS,
    current_option_fn=lambda state: {0: "Off", 1: "Level 1", 2: "Level 2"}.get(
        state.silent_level, "Off"
    ),
    command_fn=lambda option: SetSilentModeCommand(level=_MUTE_TO_API[option]),
)

KJRH120L_MODE_SELECT_DESCRIPTION = ILetComfortSelectDescription(
    key="kjrh120l_mode",
    translation_key="kjrh120l_mode",
    icon="mdi:sun-snowflake-variant",
    options=list(_KJRH120L_RUN_MODE_OPTIONS),
    current_option_fn=lambda state: (
        state.zone1_run_mode
        if state.zone1_run_mode in _KJRH120L_RUN_MODE_OPTIONS
        else None
    ),
    command_fn=_kjrh120l_mode_command,
)

KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION = ILetComfortSelectDescription(
    key="kjrh120l_silent_level",
    translation_key="kjrh120l_silent_level",
    icon="mdi:volume-low",
    options=KJRH120L_SILENT_LEVEL_OPTIONS,
    available_fn=lambda state: state.super_silent_selected is not None,
    current_option_fn=lambda state: (
        KJRH120L_SILENT_LEVEL_OPTIONS[1 if state.super_silent_selected else 0]
        if state.super_silent_selected is not None
        else None
    ),
    command_fn=_kjrh120l_silent_level_command,
)

KJRH120L_ZONE1_SELECT_DESCRIPTIONS: tuple[ILetComfortSelectDescription, ...] = (
    KJRH120L_MODE_SELECT_DESCRIPTION,
    KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION,
)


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
        lambda: [ILetComfortSelect(coordinator, MUTE_SELECT_DESCRIPTION)],
    )
    # Silent Mode used to be created for every model; drop it where unsupported.
    async_remove_unsupported(
        coordinator,
        entry,
        "select",
        [mute_unique_id(coordinator.appliance_code)],
        "mute",
    )
    async_add_supported(
        coordinator,
        entry,
        async_add_entities,
        lambda caps: caps.kjrh120l_zone1,
        lambda: [
            ILetComfortSelect(coordinator, desc)
            for desc in KJRH120L_ZONE1_SELECT_DESCRIPTIONS
        ],
    )


def mute_unique_id(appliance_code: str) -> str:
    """Return the Silent Mode select unique_id (pinned; see test_hardware_corpus)."""
    return f"{appliance_code}_mute"


class ILetComfortSelect(CapabilityGatedEntity, SelectEntity):
    """Unified select entity driven by ``ILetComfortSelectDescription``."""

    _attr_has_entity_name = True
    entity_description: ILetComfortSelectDescription

    def __init__(
        self,
        coordinator: ILetComfortCoordinator,
        description: ILetComfortSelectDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.appliance_code}_{description.key}"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        available_fn = self.entity_description.available_fn
        if available_fn is None:
            return True
        state = self.coordinator.data
        return state is not None and available_fn(state)

    @property
    def current_option(self) -> str | None:
        state = self.coordinator.data
        if state is None:
            return None
        return self.entity_description.current_option_fn(state)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_command(
            self.entity_description.command_fn(option)
        )
