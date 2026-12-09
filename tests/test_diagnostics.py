"""Tests for HVAC Butler diagnostics export."""

from __future__ import annotations

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.const import (
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    DOMAIN,
    MODE_OCCUPIED,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.hvac_butler.rules_engine import (
    SpaceCertainty,
    build_starter_rules,
)


@pytest.mark.asyncio
async def test_diagnostics_export_includes_runtime_occupancy_notebook_and_calendars(
    hass: HomeAssistant,
) -> None:
    """Diagnostics export returns sanitized config, live rules/occupancy, notebook, calendars & journal."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                    CONF_PRESENCE_SENSORS: ["binary_sensor.kitchen"],
                }
            ],
        },
    )
    entry.add_to_hass(hass)

    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {"space_id": "first_floor", "friendly_name": "First Floor Space"},
    )
    hass.states.async_set("binary_sensor.kitchen", "off", {"device_class": "occupancy"})

    coordinator = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))
    await coordinator.journal.async_load()
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.external_calendars.async_load()
    await coordinator.rules_store.async_load()

    starter_occ, starter_act = build_starter_rules(
        {
            "first_floor": {
                "default_mode": MODE_OCCUPIED,
                "presence_sensors": ["binary_sensor.kitchen"],
            }
        }
    )
    await coordinator.rules_store.async_seed_starter_rules(starter_occ, starter_act)
    coordinator._last_certainties["first_floor"] = SpaceCertainty(
        space_id="first_floor",
        occupied=0,
        unoccupied=85,
        matched_rules=["starter_first_floor_binary_sensor_kitchen_off_20m"],
    )

    await coordinator.journal.async_append(
        {
            "timestamp": "2026-12-02T12:00:00-05:00",
            "kind": "plan",
            "status": "ok",
            "trigger": {"type": "scheduled_plan", "label": "Plan"},
            "spaces": {"first_floor": {"changed": False, "summary": "Baseline"}},
            "raw_response": {"should_be_stripped": True},
        }
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["runtime"]["loaded"] is True
    assert diag["occupancy"]["first_floor"]["certainty"]["unoccupied"] == 85
    assert (
        diag["occupancy"]["first_floor"]["sensors"]["binary_sensor.kitchen"]["profile"]
        == "occupancy_slow"
    )
    assert len(diag["rules"]["occupancy_rules"]) == len(starter_occ)
    assert len(diag["rules"]["action_rules"]) == len(starter_act)
    assert len(diag["recent_journal"]) == 1
    assert "raw_response" not in diag["recent_journal"][0]
    assert "notebook" in diag
    assert "calendar_events" in diag
    assert "external_calendars" in diag
