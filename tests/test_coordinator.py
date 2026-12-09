"""Integration tests for HvacButlerCoordinator, sensors, button, and native schedule writes."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    State,
    SupportsResponse,
)
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.const import (
    CONF_AI_TASK_ENTITY,
    CONF_ALARM_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_HOUSE_NOTES,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACE_NOTES,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    DAYS_OF_WEEK,
    DOMAIN,
    MODE_OCCUPIED,
)


class FakeScheduleStorageCollection:
    """In-memory stand-in for HA's native ScheduleStorageCollection."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    async def async_create_item(self, data: dict[str, Any]) -> dict[str, Any]:
        slug = data["name"].lower().replace(" ", "_")
        item = {"id": slug, **data}
        self.data[slug] = item
        return item

    async def async_update_item(
        self, item_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        item = {"id": item_id, **data}
        self.data[item_id] = item
        return item


def _wire_fake_schedule_storage(
    hass: HomeAssistant, collection: FakeScheduleStorageCollection
) -> None:
    """Attach FakeScheduleStorageCollection to hass.data['websocket_api'] like HA core."""
    ws_owner = MagicMock()
    ws_owner.storage_collection = collection

    def _dummy_handler():
        pass

    bound = MagicMock()
    bound.__self__ = ws_owner
    hass.data.setdefault("websocket_api", {})["schedule/update"] = (bound, None)


def _baseline_week(heat_to: float, cool_to: float) -> dict[str, list[dict[str, Any]]]:
    return {
        day: [
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {
                    "hvac_mode": "heat_cool",
                    "heat_to": heat_to,
                    "cool_to": cool_to,
                },
            }
        ]
        for day in DAYS_OF_WEEK
    }


@pytest.mark.asyncio
async def test_nightly_plan_and_button_writes_native_schedule(
    hass: HomeAssistant,
) -> None:
    """Nightly plan reads baselines, calls ai_task, writes native schedule, updates sensors."""
    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "space_id": "living_room",
            "current_temperature": 67.5,
            "preset_mode": "Baseline",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )
    hass.states.async_set(
        "weather.home",
        "cloudy",
        {"temperature": 28.0, "wind_speed": 14.0},
    )

    occ_week = _baseline_week(68.0, 74.0)
    unocc_week = _baseline_week(58.0, 82.0)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.lr_occupied":
            return {eid: occ_week}
        if eid == "schedule.lr_unoccupied":
            return {eid: unocc_week}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    async def _handle_get_forecasts(call: ServiceCall) -> dict[str, Any]:
        return {
            "weather.home": {
                "forecast": [
                    {
                        "datetime": "2026-11-22T22:00:00-05:00",
                        "temperature": 24.0,
                        "wind_speed": 18.0,
                        "condition": "snowy",
                    }
                ]
            }
        }

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        # Match the dynamic start time requested by the prompt (00:00:00 daytime vs 21:00:00 nightly)
        start_time = (
            "00:00:00"
            if "tonight_remaining: 00:00:00 to 24:00:00" in call.data["instructions"]
            else "21:00:00"
        )
        payload = {
            "spaces": {
                "living_room": {
                    "tonight_remaining": [
                        {
                            "from": start_time,
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 67.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "tomorrow": [
                        {
                            "from": "00:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 69.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "daily_plan_summary": "Added +1F tomorrow for cold windy snow.",
                }
            }
        }
        return {"data": json.dumps(payload)}

    hass.services.async_register(
        "schedule",
        "get_schedule",
        _handle_get_schedule,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        "weather",
        "get_forecasts",
        _handle_get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        "ai_task",
        "generate_data",
        _handle_generate_data,
        supports_response=SupportsResponse.ONLY,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_ALARM_ENTITY: "",
            CONF_HOUSE_NOTES: "Drafty Victorian",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occupied",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.lr_unoccupied",
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: [],
                    CONF_SPACE_NOTES: "Woodstove in corner",
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Auto-created native butler schedule
    assert "living_room_butler" in collection.data

    # Press the manual "Run nightly plan now" button
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.hvac_butler_run_nightly_plan_now"},
        blocking=True,
    )
    await hass.async_block_till_done()

    status_state = hass.states.get("sensor.hvac_butler_status")
    summary_state = hass.states.get("sensor.hvac_butler_daily_plan_summary")
    assert status_state is not None
    assert status_state.state == "ok"
    assert summary_state is not None
    assert summary_state.state == "1 of 1 spaces differ from baseline"
    assert "cold windy snow" in summary_state.attributes["full_summary"]

    # Verify only tonight + tomorrow are populated in native storage schedule
    stored = collection.data["living_room_butler"]
    non_empty_days = [d for d in DAYS_OF_WEEK if stored[d]]
    assert len(non_empty_days) == 2

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_intraday_shadow_mode_vs_active_butler_comfort_boost(
    hass: HomeAssistant,
) -> None:
    """Intraday updates schedule in shadow mode, but only calls comfort_boost on 'Butler' preset."""
    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.guest_room_space",
        "heat_cool",
        {
            "friendly_name": "Guest Room Space",
            "space_id": "guest_room",
            "current_temperature": 60.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )

    occ_week = _baseline_week(68.0, 74.0)
    unocc_week = _baseline_week(58.0, 82.0)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.guest_occupied":
            return {eid: occ_week}
        return {eid: unocc_week}

    boost_calls: list[dict[str, Any]] = []
    preset_reg_calls: list[dict[str, Any]] = []
    preset_unreg_calls: list[dict[str, Any]] = []

    async def _handle_comfort_boost(call: ServiceCall) -> None:
        boost_calls.append(dict(call.data))

    async def _handle_register_preset(call: ServiceCall) -> None:
        preset_reg_calls.append(dict(call.data))

    async def _handle_unregister_preset(call: ServiceCall) -> None:
        preset_unreg_calls.append(dict(call.data))

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        # Extract now_time from instructions so replacement block matches exact window
        import re

        m = re.search(r'"now_time": "(\d\d:\d\d:\d\d)"', call.data["instructions"])
        now_str = m.group(1) if m else "10:00:00"
        return {
            "data": json.dumps(
                {
                    "spaces": {
                        "guest_room": {
                            "schedule_updates": [
                                {
                                    "from": now_str,
                                    "to": "24:00:00",
                                    "data": {
                                        "hvac_mode": "heat_cool",
                                        "heat_to": 68.0,
                                        "cool_to": 74.0,
                                    },
                                }
                            ],
                            "comfort_boost": {
                                "feeling": "too_cold",
                                "delta_f": 2.0,
                                "duration_minutes": 60,
                            },
                            "intraday_explanation": "Guest arrived; warming room and boosting.",
                        }
                    }
                }
            )
        }

    hass.services.async_register(
        "schedule",
        "get_schedule",
        _handle_get_schedule,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        "ai_task",
        "generate_data",
        _handle_generate_data,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register("hvac_fusion", "comfort_boost", _handle_comfort_boost)
    hass.services.async_register(
        "hvac_fusion", "register_space_preset", _handle_register_preset
    )
    hass.services.async_register(
        "hvac_fusion", "unregister_space_preset", _handle_unregister_preset
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_HOUSE_NOTES: "",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.guest_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.guest_occupied",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.guest_unoccupied",
                    CONF_DEFAULT_MODE: "unoccupied",
                    CONF_PRESENCE_SENSORS: [],
                    CONF_SPACE_NOTES: "",
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]

    # Verify Butler auto-registered the "Butler" preset on hvac_fusion
    assert len(preset_reg_calls) == 1
    assert preset_reg_calls[0] == {
        "entity_id": "climate.guest_room_space",
        "preset_name": "Butler",
        "schedule_entity": "schedule.guest_room_butler",
    }

    # 1. Active Butler preset -> comfort_boost SHOULD fire
    await coordinator.async_run_intraday_revision(
        {"type": "presence_change", "space_id": "guest_room", "state": "on"},
        target_space_ids=["guest_room"],
        bypass_cooldown=True,
    )
    await hass.async_block_till_done()
    assert len(boost_calls) == 1
    assert boost_calls[0]["entity_id"] == "climate.guest_room_space"
    assert boost_calls[0]["feeling"] == "too_cold"

    expl_state = hass.states.get("sensor.hvac_butler_intraday_explanation")
    assert expl_state is not None
    assert "1 of 1 spaces revised" in expl_state.state
    assert "Guest arrived" in expl_state.attributes["full_explanation"]

    # 2. Shadow mode (preset_mode == "Baseline") -> comfort_boost MUST NOT fire
    hass.states.async_set(
        "climate.guest_room_space",
        "heat_cool",
        {
            "friendly_name": "Guest Room Space",
            "space_id": "guest_room",
            "current_temperature": 60.0,
            "preset_mode": "Baseline",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )
    await coordinator.async_run_intraday_revision(
        {"type": "alarm_change", "from": "armed_away", "to": "disarmed"},
        bypass_cooldown=True,
    )
    await hass.async_block_till_done()
    assert len(boost_calls) == 1  # Still 1 — no new boost fired in shadow mode!

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # Normal reload/unload must preserve active "Butler" presets on hvac_fusion
    assert preset_unreg_calls == []

    # Permanent entry removal DOES cleanly unregister the dynamic "Butler" preset
    from custom_components.hvac_butler import async_remove_entry

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert preset_unreg_calls == [
        {
            "entity_id": "climate.guest_room_space",
            "preset_name": "Butler",
        }
    ]


@pytest.mark.asyncio
async def test_sensors_restore_state_across_restart(hass: HomeAssistant) -> None:
    """Verify all 3 observability sensors restore state and attributes across restarts."""
    from homeassistant.core import State

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.sensor import (
        HvacButlerDailyPlanSummarySensor,
        HvacButlerIntradayExplanationSensor,
        HvacButlerStatusSensor,
    )

    coordinator = HvacButlerCoordinator(
        hass, "restore_entry", {CONF_NAME: "HVAC Butler"}
    )

    status_sensor = HvacButlerStatusSensor(coordinator)
    status_sensor.hass = hass
    status_sensor.async_write_ha_state = MagicMock()
    status_sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.hvac_butler_status",
            "ok",
            {
                "last_nightly_run": "2026-11-22T21:00:00-05:00",
                "last_intraday_run": "2026-11-23T08:15:00-05:00",
                "last_error": None,
            },
        )
    )
    await status_sensor.async_added_to_hass()
    assert coordinator.status == "ok"
    assert coordinator.last_nightly_run == "2026-11-22T21:00:00-05:00"

    summary_sensor = HvacButlerDailyPlanSummarySensor(coordinator)
    summary_sensor.hass = hass
    summary_sensor.async_write_ha_state = MagicMock()
    # Simulate fresh coordinator where status sensor hasn't set last_nightly_run yet
    coordinator.last_nightly_run = None
    summary_sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.hvac_butler_daily_plan_summary",
            "2 of 4 spaces differ from baseline",
            {
                "full_summary": "Living Room: +1F for storm.",
                "space_summaries": {"living_room": "+1F for storm."},
                "updated_at": "2026-11-22T21:00:00-05:00",
            },
        )
    )
    await summary_sensor.async_added_to_hass()
    assert summary_sensor.native_value == "2 of 4 spaces differ from baseline"
    assert summary_sensor.extra_state_attributes["space_summaries"] == {
        "living_room": "+1F for storm."
    }

    intraday_sensor = HvacButlerIntradayExplanationSensor(coordinator)
    intraday_sensor.hass = hass
    intraday_sensor.async_write_ha_state = MagicMock()
    coordinator.last_intraday_run = None
    intraday_sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.hvac_butler_intraday_explanation",
            "1 of 1 spaces revised (presence change)",
            {
                "full_explanation": "Guest Room: Warming for arrival.",
                "space_explanations": {"guest_room": "Warming for arrival."},
                "last_trigger": {"type": "presence_change"},
                "updated_at": "2026-11-23T08:15:00-05:00",
            },
        )
    )
    await intraday_sensor.async_added_to_hass()
    assert intraday_sensor.native_value == "1 of 1 spaces revised (presence change)"
    assert intraday_sensor.extra_state_attributes["last_trigger"] == {
        "type": "presence_change"
    }


@pytest.mark.asyncio
async def test_startup_and_offline_alarm_presence_transitions_ignored(
    hass: HomeAssistant,
) -> None:
    """Startup (None -> state) and offline (unavailable -> state) transitions must not trigger rule eval."""
    from homeassistant.core import Event, State

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    coordinator = HvacButlerCoordinator(
        hass,
        "startup_filter",
        {
            CONF_NAME: "HVAC Butler",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_SPACES: [],
        },
    )
    coordinator.async_evaluate_rules = AsyncMock()

    # 1. Alarm: None -> disarmed, unavailable -> disarmed, unknown -> disarmed (no prior valid state) -> ignored
    for old_s in (
        None,
        State("alarm_control_panel.home", "unavailable"),
        State("alarm_control_panel.home", "unknown"),
    ):
        coordinator._last_valid_state.clear()
        ev = Event(
            "state_changed",
            {
                "entity_id": "alarm_control_panel.home",
                "old_state": old_s,
                "new_state": State("alarm_control_panel.home", "disarmed"),
            },
        )
        coordinator._handle_watched_state_change(ev)

    # 2. Sensor: None -> on and unavailable -> on (with no prior valid state) -> ignored
    for old_s in (None, State("binary_sensor.lr_motion", "unavailable")):
        coordinator._last_valid_state.clear()
        ev = Event(
            "state_changed",
            {
                "entity_id": "binary_sensor.lr_motion",
                "old_state": old_s,
                "new_state": State("binary_sensor.lr_motion", "on"),
            },
        )
        coordinator._handle_watched_state_change(ev)

    await hass.async_block_till_done()
    coordinator.async_evaluate_rules.assert_not_called()

    # 3. Genuine armed_away -> unavailable -> disarmed recovers and triggers rule evaluation immediately
    coordinator._handle_watched_state_change(
        Event(
            "state_changed",
            {
                "entity_id": "alarm_control_panel.home",
                "old_state": State("alarm_control_panel.home", "armed_away"),
                "new_state": State("alarm_control_panel.home", "unavailable"),
            },
        )
    )
    # Dropping offline starts the 1h grace window without flapping rules
    await hass.async_block_till_done()
    assert coordinator.async_evaluate_rules.await_count == 0
    coordinator._handle_watched_state_change(
        Event(
            "state_changed",
            {
                "entity_id": "alarm_control_panel.home",
                "old_state": State("alarm_control_panel.home", "unavailable"),
                "new_state": State("alarm_control_panel.home", "disarmed"),
            },
        )
    )
    await hass.async_block_till_done()
    assert coordinator.async_evaluate_rules.await_count == 1
    assert coordinator._entity_transitions["alarm_control_panel.home"][-1][:2] == (
        "armed_away",
        "disarmed",
    )

    # 4. Recovery to same valid state (disarmed -> unavailable -> disarmed) ALSO re-evaluates rules
    coordinator._handle_watched_state_change(
        Event(
            "state_changed",
            {
                "entity_id": "alarm_control_panel.home",
                "old_state": State("alarm_control_panel.home", "disarmed"),
                "new_state": State("alarm_control_panel.home", "unavailable"),
            },
        )
    )
    coordinator._handle_watched_state_change(
        Event(
            "state_changed",
            {
                "entity_id": "alarm_control_panel.home",
                "old_state": State("alarm_control_panel.home", "unavailable"),
                "new_state": State("alarm_control_panel.home", "disarmed"),
            },
        )
    )
    await hass.async_block_till_done()
    assert coordinator.async_evaluate_rules.await_count == 2


@pytest.mark.asyncio
async def test_coordinator_deterministic_rules_living_room_poc_and_cooldowns(
    hass: HomeAssistant,
) -> None:
    """End-to-end PoC: Living Room HA Area light restores First Floor + comfort_boost at 0 LLM calls."""
    from datetime import datetime, timedelta
    from unittest.mock import patch

    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import entity_registry as er

    from custom_components.hvac_butler.const import BUTLER_PRESET_NAME, MODE_UNOCCUPIED
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.rules_engine import (
        OccupancyEffect,
        OccupancyRule,
        ScheduleMode,
        build_room_activity_rule,
        build_starter_rules,
    )

    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)
    living_area = area_reg.async_create("Living Room")
    lamp_ent = ent_reg.async_get_or_create("light", "test_lights", "reading_lamp")
    ent_reg.async_update_entity(lamp_ent.entity_id, area_id=living_area.id)

    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "space_id": "first_floor",
            "friendly_name": "First Floor Space",
            "current_temperature": 66.0,
            "preset_mode": BUTLER_PRESET_NAME,
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
        },
    )
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {
            "space_id": "loft",
            "friendly_name": "Loft Space",
            "current_temperature": 65.0,
            "preset_mode": BUTLER_PRESET_NAME,
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
        },
    )
    hass.states.async_set("alarm_control_panel.home", "disarmed")
    hass.states.async_set("binary_sensor.ecobee_ff", "off")
    hass.states.async_set("binary_sensor.ecobee_loft", "on")
    hass.states.async_set(lamp_ent.entity_id, "on")

    # Backdate last_changed so for_minutes thresholds are satisfied (local TZ!)
    from homeassistant.util import dt as dt_util

    now_eve = datetime(2026, 12, 7, 19, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    hass.states.get("binary_sensor.ecobee_ff").last_changed = now_eve - timedelta(
        minutes=60
    )
    hass.states.get("binary_sensor.ecobee_loft").last_changed = now_eve - timedelta(
        minutes=5
    )
    hass.states.get(lamp_ent.entity_id).last_changed = now_eve - timedelta(minutes=5)

    occ_blocks = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 68.0, "cool_to": 75.0},
        }
    ]
    unocc_blocks = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 62.0, "cool_to": 78.0},
        }
    ]
    sched_store: dict[str, dict[str, Any]] = {
        "schedule.ff_occ": {d: occ_blocks for d in DAYS_OF_WEEK},
        "schedule.ff_unocc": {d: unocc_blocks for d in DAYS_OF_WEEK},
        "schedule.ff_butler": {d: unocc_blocks for d in DAYS_OF_WEEK},
        "schedule.loft_occ": {d: occ_blocks for d in DAYS_OF_WEEK},
        "schedule.loft_unocc": {d: unocc_blocks for d in DAYS_OF_WEEK},
        "schedule.loft_butler": {d: unocc_blocks for d in DAYS_OF_WEEK},
    }

    async def _fake_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        return {eid: sched_store[eid]}

    hass.services.async_register(
        "schedule",
        "get_schedule",
        _fake_get_schedule,
        supports_response=SupportsResponse.ONLY,
    )

    boost_calls: list[dict[str, Any]] = []

    async def _fake_boost(call: ServiceCall) -> None:
        boost_calls.append(dict(call.data))

    hass.services.async_register("hvac_fusion", "comfort_boost", _fake_boost)

    written_schedules: list[tuple[str, dict[str, Any]]] = []

    async def _fake_write_schedule(_hass, eid, _name, payload):
        written_schedules.append((eid, payload))
        sched_store[eid] = payload

    coordinator = HvacButlerCoordinator(
        hass,
        "poc_rules",
        {
            CONF_NAME: "HVAC Butler",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                    CONF_PRESENCE_SENSORS: ["binary_sensor.ecobee_ff"],
                },
                {
                    CONF_CLIMATE_ENTITY: "climate.loft_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.loft_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.loft_unocc",
                    CONF_DEFAULT_MODE: MODE_UNOCCUPIED,
                    CONF_PRESENCE_SENSORS: ["binary_sensor.ecobee_loft"],
                },
            ],
        },
    )
    coordinator.butler_schedules = {
        "first_floor": "schedule.ff_butler",
        "loft": "schedule.loft_butler",
    }
    coordinator._space_current_mode = {
        "first_floor": ScheduleMode.UNOCCUPIED,
        "loft": ScheduleMode.UNOCCUPIED,
    }
    await coordinator.journal.async_load()
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.rules_store.async_load()

    starter_occ, starter_act = build_starter_rules(
        {
            "first_floor": {
                "default_mode": MODE_OCCUPIED,
                "presence_sensors": ["binary_sensor.ecobee_ff"],
            },
            "loft": {
                "default_mode": MODE_UNOCCUPIED,
                "presence_sensors": ["binary_sensor.ecobee_loft"],
            },
        },
        alarm_entity="alarm_control_panel.home",
    )
    await coordinator.rules_store.async_seed_starter_rules(starter_occ, starter_act)
    # Add the Living Room evening lights rule
    await coordinator.rules_store.async_upsert_occupancy_rule(
        build_room_activity_rule("first_floor", area=living_area.id)
    )
    coordinator.async_run_intraday_revision = AsyncMock()

    with (
        patch(
            "custom_components.hvac_butler.coordinator.async_write_butler_schedule",
            side_effect=_fake_write_schedule,
        ),
        patch(
            "custom_components.hvac_butler.coordinator.dt_util.now",
            return_value=now_eve,
        ),
        patch.object(
            coordinator,
            "_get_sun_times",
            return_value=(
                now_eve.replace(hour=7, minute=15),
                now_eve.replace(hour=16, minute=45),
            ),
        ),
    ):
        res1 = await coordinator.async_evaluate_rules(
            trigger_event=f"state_change:{lamp_ent.entity_id}:off->on"
        )
        await hass.async_block_till_done()

        # First Floor restored to occupied + comfort_boost (66°F vs 68°F target) at 0 LLM calls!
        assert res1["decisions"]["first_floor"].action == "conform_schedule"
        assert res1["decisions"]["first_floor"].schedule == "occupied"
        assert any(eid == "schedule.ff_butler" for eid, _ in written_schedules)
        # Loft got Stage-1 comfort_boost (Ecobee on 5m -> occupied=50)
        assert res1["decisions"]["loft"].action == "comfort_boost"
        assert len(boost_calls) == 2
        coordinator.async_run_intraday_revision.assert_not_called()

        # 5-minute tick later: Loft comfort_boost MUST be suppressed by per-space cooldown
        await coordinator.async_evaluate_rules(trigger_event="periodic_tick")
        await hass.async_block_till_done()
        assert len(boost_calls) == 2

        # Contradiction escalation: add conflicting rule -> escalates ONCE, suppresses jitter
        await coordinator.rules_store.async_upsert_occupancy_rule(
            OccupancyRule(
                id="contradiction_test",
                name="Contradiction",
                space_id="first_floor",
                priority=90,
                when={"alarm": {"in": ["disarmed"]}},
                effect=OccupancyEffect(min_occupied=75, min_unoccupied=75),
            )
        )
        res_esc1 = await coordinator.async_evaluate_rules(trigger_event="periodic_tick")
        assert res_esc1["escalated"] is True
        assert coordinator.async_run_intraday_revision.await_count == 1

        # 5 minutes later (19:05) with 0.5°F jitter -> unsliced schedule_block_key stays
        # "0-1440", so last_ai_snapshot suppresses repeat LLM call!
        hass.states.async_set(
            "climate.first_floor_space",
            "heat_cool",
            {
                "space_id": "first_floor",
                "friendly_name": "First Floor Space",
                "current_temperature": 65.5,
                "preset_mode": BUTLER_PRESET_NAME,
                "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            },
        )
        res_esc2 = await coordinator.async_evaluate_rules(
            trigger_event="periodic_tick",
            now_override=now_eve + timedelta(minutes=5),
        )
        assert res_esc2["escalated"] is False
        assert coordinator.async_run_intraday_revision.await_count == 1

        # 2.0°F cumulative drift -> re-escalates! Simulate AI outage (returns False),
        # then verify the next tick retries with prior_failed_trigger context.
        coordinator.async_run_intraday_revision.return_value = False
        hass.states.async_set(
            "climate.first_floor_space",
            "heat_cool",
            {
                "space_id": "first_floor",
                "friendly_name": "First Floor Space",
                "current_temperature": 64.0,
                "preset_mode": BUTLER_PRESET_NAME,
                "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            },
        )
        res_esc3 = await coordinator.async_evaluate_rules(
            trigger_event="periodic_tick",
            now_override=now_eve + timedelta(minutes=10),
        )
        assert res_esc3["escalated"] is True
        assert coordinator._pending_failed_escalation is not None
        assert coordinator.async_run_intraday_revision.await_count == 2

        # Next tick: AI recovers (returns True) -> retries with prior_failed_trigger & clears pending
        coordinator.async_run_intraday_revision.return_value = True
        res_esc4 = await coordinator.async_evaluate_rules(
            trigger_event="periodic_tick",
            now_override=now_eve + timedelta(minutes=15),
        )
        assert res_esc4["escalated"] is True
        assert coordinator._pending_failed_escalation is None
        assert coordinator.async_run_intraday_revision.await_count == 3
        kwargs = coordinator.async_run_intraday_revision.call_args.kwargs
        assert kwargs["bypass_cooldown"] is True
        assert kwargs["trigger_event"]["type"] == "rule_escalation"
        assert "prior_failed_trigger" in kwargs["trigger_event"]
        assert kwargs["target_space_ids"] == ["first_floor"]

    # Manual intraday check bypasses cooldown and returns live sensor metadata
    coordinator.async_run_intraday_revision.reset_mock()
    await coordinator.async_run_manual_intraday(space_id="first_floor")
    coordinator.async_run_intraday_revision.assert_awaited_once()
    m_kwargs = coordinator.async_run_intraday_revision.call_args.kwargs
    assert m_kwargs["bypass_cooldown"] is True
    assert m_kwargs["trigger_event"]["type"] == "manual_intraday"
    assert m_kwargs["target_space_ids"] == ["first_floor"]
    sensor_states = coordinator._get_space_sensor_states("first_floor")
    assert sensor_states["binary_sensor.ecobee_ff"]["state"] == "off"
    assert "for_minutes" in sensor_states["binary_sensor.ecobee_ff"]
    # Discovered / rule-referenced HA Area lamp is also surfaced in sensor states
    assert lamp_ent.entity_id in sensor_states
    assert sensor_states[lamp_ent.entity_id]["state"] == "on"
    # Unrecognized sensor domains return None instead of falsely becoming occupancy_slow
    hass.states.async_set("sensor.geiger_counter", "0.12")
    assert coordinator._classify_sensor_kind("sensor.geiger_counter") is None

    # Midnight rollover resets tracked mode to PLANNED so armed_away re-applies on the next day
    coordinator._set_space_mode("first_floor", ScheduleMode.UNOCCUPIED, now_eve.date())
    next_day = now_eve.date() + timedelta(days=1)
    assert coordinator._get_space_mode("first_floor", next_day) == ScheduleMode.PLANNED

    # 1h unavailable grace window holds last_valid_state for <1h, then fails closed
    hass.states.async_set("alarm_control_panel.home", "unavailable")
    coordinator._last_valid_state["alarm_control_panel.home"] = "armed_away"
    coordinator._entity_unavailable_since_utc["alarm_control_panel.home"] = (
        dt_util.as_utc(now_eve) - timedelta(minutes=20)
    )
    snap_within = coordinator._build_entity_snapshot(
        "alarm_control_panel.home", now_eve
    )
    assert snap_within is not None and snap_within.state == "armed_away"
    coordinator._entity_unavailable_since_utc["alarm_control_panel.home"] = (
        dt_util.as_utc(now_eve) - timedelta(minutes=65)
    )
    snap_expired = coordinator._build_entity_snapshot(
        "alarm_control_panel.home", now_eve
    )
    assert snap_expired is not None and snap_expired.state == "unavailable"

    # Numeric wattage jitter stays on active side of threshold without resetting duration or spamming evals
    tv_rule = build_room_activity_rule(
        "first_floor", entity_id="sensor.tv_power", above=40.0, after=None, before=None
    )
    await coordinator.rules_store.async_upsert_occupancy_rule(tv_rule)
    coordinator._schedule_rules_eval = MagicMock()
    hass.states.async_set("sensor.tv_power", "110.2")
    coordinator._handle_watched_state_change(
        Event(
            "state_changed",
            {
                "entity_id": "sensor.tv_power",
                "old_state": State("sensor.tv_power", "5.0"),
                "new_state": State("sensor.tv_power", "110.2"),
            },
        )
    )
    assert coordinator._schedule_rules_eval.call_count == 1
    assert ("sensor.tv_power", "above", 40.0) in coordinator._threshold_entered_utc
    # Jitter 110.2 -> 111.8 (still above 40W) -> suppressed, does NOT re-trigger eval!
    coordinator._handle_watched_state_change(
        Event(
            "state_changed",
            {
                "entity_id": "sensor.tv_power",
                "old_state": State("sensor.tv_power", "110.2"),
                "new_state": State("sensor.tv_power", "111.8"),
            },
        )
    )
    assert coordinator._schedule_rules_eval.call_count == 1

    # DST fall-back hour elapsed-time math stays accurate (+30.0 min, never 0.0)
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    t_before = datetime(2026, 11, 1, 1, 50, tzinfo=ny, fold=0)
    t_after = datetime(2026, 11, 1, 1, 20, tzinfo=ny, fold=1)
    hass.states.async_set("binary_sensor.ecobee_ff", "off")
    hass.states.get("binary_sensor.ecobee_ff").last_changed = t_before
    dst_snap = coordinator._build_entity_snapshot("binary_sensor.ecobee_ff", t_after)
    assert dst_snap is not None and round(dst_snap.for_minutes, 1) == 30.0


@pytest.mark.asyncio
async def test_nightly_plan_at_2100_preserves_earlier_today_and_clears_yesterday(
    hass: HomeAssistant,
) -> None:
    """At 21:00, nightly plan preserves 00:00-21:00 of today while clearing yesterday."""
    from datetime import datetime
    from unittest.mock import patch

    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "space_id": "living_room",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )

    occ_week = _baseline_week(68.0, 74.0)
    # Existing butler schedule has yesterday (monday) and full today (tuesday) populated
    existing_butler = {day: [] for day in DAYS_OF_WEEK}
    existing_butler["monday"] = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 68.0, "cool_to": 74.0},
        }
    ]
    existing_butler["tuesday"] = [
        {
            "from": "00:00:00",
            "to": "07:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 64.0, "cool_to": 74.0},
        },
        {
            "from": "07:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 69.0, "cool_to": 74.0},
        },
    ]

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.lr_occupied":
            return {eid: occ_week}
        if eid == "schedule.living_room_butler":
            return {eid: existing_butler}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        payload = {
            "spaces": {
                "living_room": {
                    "tonight_remaining": [
                        {
                            "from": "21:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 66.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "tomorrow": [
                        {
                            "from": "00:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 68.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "daily_plan_summary": "Baseline maintained.",
                }
            }
        }
        return {"data": json.dumps(payload)}

    hass.services.async_register(
        "schedule",
        "get_schedule",
        _handle_get_schedule,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        "ai_task",
        "generate_data",
        _handle_generate_data,
        supports_response=SupportsResponse.ONLY,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "",
            CONF_ALARM_ENTITY: "",
            CONF_HOUSE_NOTES: "",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occupied",
                    CONF_UNOCCUPIED_SCHEDULE: "",
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: [],
                    CONF_SPACE_NOTES: "",
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Tuesday 2026-11-24 21:00 local time
    fake_now = datetime(2026, 11, 24, 21, 0, 0)
    with patch(
        "custom_components.hvac_butler.coordinator.dt_util.now", return_value=fake_now
    ):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_run_nightly_plan()

    stored = collection.data["living_room_butler"]
    # Yesterday (monday) is cleared
    assert stored["monday"] == []
    # Today (tuesday) preserves 00:00-07:00 and 07:00-21:00, plus new 21:00-24:00
    assert stored["tuesday"] == [
        {
            "from": "00:00:00",
            "to": "07:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 64.0, "cool_to": 74.0},
        },
        {
            "from": "07:00:00",
            "to": "21:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 69.0, "cool_to": 74.0},
        },
        {
            "from": "21:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 66.0, "cool_to": 74.0},
        },
    ]
    # Tomorrow (wednesday) is populated
    assert len(stored["wednesday"]) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
