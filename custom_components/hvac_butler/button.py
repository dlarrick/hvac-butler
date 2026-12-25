"""Button platform for HVAC Butler on-demand actions."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import HvacButlerCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up HVAC Butler button entities."""
    coordinator: HvacButlerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            HvacButlerRunNightlyPlanButton(coordinator),
            HvacButlerRunIntradayButton(coordinator),
        ]
    )


class HvacButlerRunNightlyPlanButton(ButtonEntity):
    """Button to trigger the nightly macro-planner on demand."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "run_nightly_plan"
    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, coordinator: HvacButlerCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_run_nightly_plan"
        self._attr_device_info = coordinator.build_device_info()

    async def async_press(self) -> None:
        """Run the nightly macro-planner immediately."""
        await self.coordinator.async_run_nightly_plan(manual=True)


class HvacButlerRunIntradayButton(ButtonEntity):
    """Button to trigger an on-demand intraday evaluation across all spaces."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "run_intraday"
    _attr_icon = "mdi:refresh-circle"

    def __init__(self, coordinator: HvacButlerCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_run_intraday"
        self._attr_device_info = coordinator.build_device_info()

    async def async_press(self) -> None:
        """Run an on-demand intraday evaluation immediately."""
        await self.coordinator.async_run_manual_intraday()
