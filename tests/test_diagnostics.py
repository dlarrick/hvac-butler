"""Tests for HVAC Butler diagnostics export."""

from __future__ import annotations

from datetime import timedelta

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
from custom_components.hvac_butler.watch_manager import SpaceWatchConfig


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
    coordinator.watch_manager.configure(
        [
            SpaceWatchConfig(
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
    now = dt_util.now()
    event_start = (now + timedelta(days=3)).isoformat()
    event_end = (now + timedelta(days=3, hours=2)).isoformat()
    await coordinator.async_commit_briefing(
        messages=[
            {"role": "user", "content": "Loft occupied in 3 days for 2 hours"},
            {"role": "assistant", "content": "Noted."},
        ],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Loft Occupied",
                "description": "Occupied comfort",
                "start": event_start,
                "end": event_end,
                "all_day": False,
                "spaces": {"first_floor": "Occupied"},
            }
        ],
        user_name="Lis",
        session_id="diag_sess_1",
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["runtime"]["loaded"] is True
    assert diag["runtime"]["ai_outage"] == {
        "active": False,
        "started_at_utc": None,
        "repair_issue_raised": False,
    }
    assert diag["occupancy"]["first_floor"]["certainty"]["occupied"] == 0
    assert diag["occupancy"]["first_floor"]["certainty"]["unoccupied"] >= 60
    assert diag["occupancy"]["first_floor"]["watch"]["is_default"] is True
    assert (
        diag["occupancy"]["first_floor"]["sensors"]["binary_sensor.kitchen"]["profile"]
        == "occupancy_slow"
    )
    assert "lookup_api_enabled" in diag["runtime"]
    assert "discovered_ancillary" not in diag
    assert len(diag["recent_journal"]) == 1
    assert "raw_response" not in diag["recent_journal"][0]
    assert len(diag["recent_briefings"]) == 1
    assert diag["recent_briefings"][0]["user"] == "Lis"
    assert diag["recent_briefings"][0]["session_id"] == "diag_sess_1"
    assert diag["recent_briefings"][0]["committed"]["calendar"]["added"] == 1
    assert len(diag["recent_briefings"][0]["affected_events"]) == 1
    assert "notebook" in diag
    assert "calendar_events" in diag
    assert "external_calendars" in diag
    await coordinator.async_unload()
