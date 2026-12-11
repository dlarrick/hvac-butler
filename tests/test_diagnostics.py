"""Tests for HVAC Butler diagnostics export."""

from __future__ import annotations

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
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
from custom_components.hvac_butler.presence import SpacePresenceConfig


@pytest.mark.asyncio
async def test_diagnostics_export_includes_runtime_occupancy_notebook_and_calendars(
    hass: HomeAssistant,
) -> None:
    """Diagnostics export returns sanitized config, live occupancy, notebook, calendars & journal."""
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
    coordinator.occupancy_tracker.configure(
        [
            SpacePresenceConfig(
                space_id="first_floor",
                sensors=["binary_sensor.kitchen"],
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        ]
    )
    await coordinator.journal.async_append(
        {
            "timestamp": dt_util.now().isoformat(),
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
    assert diag["runtime"]["ai_outage"] == {
        "active": False,
        "started_at_utc": None,
        "repair_issue_raised": False,
    }
    assert diag["occupancy"]["first_floor"]["occupancy_state"] == "unoccupied"
    assert (
        diag["occupancy"]["first_floor"]["sensors"]["binary_sensor.kitchen"]["profile"]
        == "occupancy_slow"
    )
    assert len(diag["recent_journal"]) == 1
    assert "raw_response" not in diag["recent_journal"][0]
    assert "notebook" in diag
    assert "calendar_events" in diag
    assert "external_calendars" in diag
