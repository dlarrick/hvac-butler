"""Tests for Butler's standing Notebook store, sensor, live entity inventory, and Call Butler note_actions."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.calendar_store import ButlerCalendarEvent
from custom_components.hvac_butler.const import (
    CONF_AI_TASK_ENTITY,
    CONF_ALARM_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    DAYS_OF_WEEK,
    DOMAIN,
    NotebookScope,
)
from custom_components.hvac_butler.notebook_store import ButlerNotebookStore


@pytest.mark.asyncio
async def test_notebook_store_crud_scope_validation_and_markdown(
    hass: HomeAssistant,
) -> None:
    """Verify ButlerNotebookStore add/update/delete, scope validation, persistence, and Markdown rendering."""
    tz = dt_util.DEFAULT_TIME_ZONE
    now = datetime(2026, 11, 27, 21, 15, 0, tzinfo=tz)

    store = ButlerNotebookStore(hass)
    await store.async_load()
    assert "No standing guidance notes yet" in store.format_markdown()

    counts, affected = await store.async_apply_actions(
        [
            {
                "action": "add",
                "scope": "house",
                "text": "Prefer saving energy over extra coziness unless outdoor temp is below 20°F.",
            },
            {
                "action": "add",
                "scope": "tv_room",
                "text": "TV Room is typically used 7–10 PM on weeknights; no presence sensor installed.",
            },
            {
                "action": "add",
                "scope": "nonexistent_room",
                "text": "Should be ignored because scope is invalid.",
            },
        ],
        now=now,
        valid_space_ids={"tv_room", "first_floor"},
    )
    assert counts == {"added": 2, "updated": 0, "deleted": 0}
    assert len(affected) == 2
    assert len(store.notes) == 2

    house_text = store.format_notes_for_scope(NotebookScope.HOUSE)
    assert "Prefer saving energy" in house_text
    tv_text = store.format_notes_for_scope("tv_room")
    assert "7–10 PM on weeknights" in tv_text
    assert store.format_notes_for_scope("first_floor") == ""

    md = store.format_markdown({"tv_room": "TV Room", "first_floor": "First Floor"})
    assert "**House**" in md
    assert "**TV Room**" in md
    assert "**First Floor**" not in md

    # Update the TV Room note by uid
    tv_uid = next(n.uid for n in store.notes if n.scope == "tv_room")
    counts2, _ = await store.async_apply_actions(
        [
            {
                "action": "update",
                "uid": tv_uid,
                "scope": "tv_room",
                "text": "TV Room used 7–11 PM daily.",
            }
        ],
        now=now,
        valid_space_ids={"tv_room", "first_floor"},
    )
    assert counts2 == {"added": 0, "updated": 1, "deleted": 0}
    assert "7–11 PM daily" in store.format_notes_for_scope("tv_room")

    # Reload into a fresh store instance to verify HA Store persistence
    store2 = ButlerNotebookStore(hass)
    await store2.async_load()
    assert len(store2.notes) == 2
    assert "7–11 PM daily" in store2.format_notes_for_scope("tv_room")

    # Delete by uid
    counts3, _ = await store2.async_apply_actions(
        [{"action": "delete", "uid": tv_uid}],
        now=now,
    )
    assert counts3 == {"added": 0, "updated": 0, "deleted": 1}
    assert len(store2.notes) == 1
    assert store2.format_notes_for_scope("tv_room") == ""


@pytest.mark.asyncio
async def test_call_butler_live_inventory_notebook_commit_sensor_and_reeval(
    hass: HomeAssistant,
) -> None:
    """End-to-end: Call Butler sees live entity states, commits note_actions, updates sensor & re-evaluates."""
    ws_owner = MagicMock()
    storage_data: dict[str, Any] = {}

    class _FakeCollection:
        data = storage_data

        async def async_create_item(self, data: dict[str, Any]) -> dict[str, Any]:
            slug = data["name"].lower().replace(" ", "_")
            item = {"id": slug, **data}
            storage_data[slug] = item
            return item

        async def async_update_item(
            self, item_id: str, data: dict[str, Any]
        ) -> dict[str, Any]:
            item = {"id": item_id, **data}
            storage_data[item_id] = item
            return item

    ws_owner.storage_collection = _FakeCollection()
    bound = MagicMock()
    bound.__self__ = ws_owner
    hass.data.setdefault("websocket_api", {})["schedule/update"] = (bound, None)

    hass.states.async_set(
        "weather.home",
        "cloudy",
        {
            "friendly_name": "Home Weather",
            "temperature": 38.0,
            "temperature_unit": "°F",
        },
    )
    hass.states.async_set(
        "alarm_control_panel.home",
        "disarmed",
        {"friendly_name": "House Alarm"},
    )
    hass.states.async_set(
        "climate.tv_room_space",
        "heat_cool",
        {
            "friendly_name": "TV Room Space",
            "space_id": "tv_room",
            "current_temperature": 65.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )
    hass.states.async_set(
        "binary_sensor.tv_room_motion",
        "off",
        {"friendly_name": "TV Room Motion", "device_class": "motion"},
    )

    occ_week = {
        day: [
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {"hvac_mode": "heat_cool", "heat_to": 68.0, "cool_to": 74.0},
            }
        ]
        for day in DAYS_OF_WEEK
    }
    unocc_week = {
        day: [
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {"hvac_mode": "heat_cool", "heat_to": 60.0, "cool_to": 80.0},
            }
        ]
        for day in DAYS_OF_WEEK
    }

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.tv_occ":
            return {eid: occ_week}
        if eid == "schedule.tv_unocc":
            return {eid: unocc_week}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    captured_prompts: list[tuple[str, str]] = []

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        task_name = call.data["task_name"]
        instructions = call.data["instructions"]
        captured_prompts.append((task_name, instructions))
        if task_name == "hvac_butler_briefing":
            return {
                "data": json.dumps(
                    {
                        "reply": "Got it—I've saved your TV Room guidance and economy preference.",
                        "ready_to_commit": True,
                        "calendar_actions": [],
                        "note_actions": [
                            {
                                "action": "add",
                                "scope": "house",
                                "text": "Favor economy over extra comfort on mild days.",
                            },
                            {
                                "action": "add",
                                "scope": "tv_room",
                                "text": "TV Room is mainly used evenings; motion sensor may miss still viewers.",
                            },
                        ],
                    }
                )
            }
        if task_name == "hvac_butler_nightly_plan":
            return {
                "data": json.dumps(
                    {
                        "spaces": {
                            "tv_room": {
                                "tonight_remaining": [
                                    {
                                        "from": "21:00:00",
                                        "to": "24:00:00",
                                        "data": {
                                            "hvac_mode": "heat_cool",
                                            "heat_to": 68.0,
                                            "cool_to": 74.0,
                                        },
                                    }
                                ],
                                "tomorrow": occ_week["monday"],
                                "daily_plan_summary": "Applied standing TV Room guidance.",
                                "watch": {
                                    "triggers": [],
                                    "recheck_at": (
                                        dt_util.now() + timedelta(hours=4)
                                    ).isoformat(),
                                    "watching_summary": "Nightly watch.",
                                },
                            }
                        }
                    }
                )
            }
        return {
            "data": json.dumps(
                {
                    "spaces": {
                        "tv_room": {
                            "schedule_updates": None,
                            "comfort_boost": None,
                            "intraday_explanation": "Standing guidance noted.",
                            "watch": {
                                "triggers": [],
                                "recheck_at": (
                                    dt_util.now() + timedelta(hours=3)
                                ).isoformat(),
                                "watching_summary": "Intraday watch.",
                            },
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

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.tv_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.tv_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.tv_unocc",
                    CONF_DEFAULT_MODE: "unoccupied",
                    CONF_PRESENCE_SENSORS: ["binary_sensor.tv_room_motion"],
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]

    # Notebook sensor starts at 0
    nb_state = hass.states.get("sensor.hvac_butler_notebook")
    assert nb_state is not None
    assert nb_state.state == "0"
    assert "No standing guidance notes yet" in nb_state.attributes["markdown"]

    # Turn 1: Call Butler sees live entity state ("off")
    turn1 = await coordinator.async_brief_butler(
        [
            {
                "role": "user",
                "content": "We mostly watch TV in the evening and prefer economy.",
            }
        ],
        user_name="Doug",
    )
    assert len(turn1["note_actions"]) == 2
    brief_prompt_1 = captured_prompts[-1][1]
    assert '"speaker":"Doug"' in brief_prompt_1
    assert "alarm_control_panel.home" in brief_prompt_1
    assert '"current_state":"disarmed"' in brief_prompt_1
    # Per-space presence sensors are omitted from Call Butler configured_entities (looked up on demand)
    assert "binary_sensor.tv_room_motion" not in brief_prompt_1

    # Flip live core entity state -> next turn sees fresh "armed_home" state!
    hass.states.async_set(
        "alarm_control_panel.home",
        "armed_home",
        {"friendly_name": "Home Alarm"},
    )
    await coordinator.async_brief_butler(
        [{"role": "user", "content": "I armed the perimeter alarm—do you see it now?"}]
    )
    brief_prompt_2 = captured_prompts[-1][1]
    assert '"current_state":"armed_home"' in brief_prompt_2

    # Commit note_actions -> updates notebook sensor & triggers immediate re-evaluation
    commit_res = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Save those notes."}],
        proposed_note_actions=turn1["note_actions"],
    )
    await hass.async_block_till_done()

    assert commit_res["notes_committed"] == {"added": 2, "updated": 0, "deleted": 0}
    assert commit_res["triggered_reeval"] is True

    nb_state_after = hass.states.get("sensor.hvac_butler_notebook")
    assert nb_state_after is not None
    assert nb_state_after.state == "2"
    assert "**House**" in nb_state_after.attributes["markdown"]
    assert "**TV Room**" in nb_state_after.attributes["markdown"]
    assert "Favor economy over extra comfort" in nb_state_after.attributes["markdown"]
    assert "notes" not in nb_state_after.attributes

    # Verify the triggered re-evaluation prompt actually received the new standing notes!
    reeval_prompts = [
        p
        for name, p in captured_prompts
        if name in ("hvac_butler_nightly_plan", "hvac_butler_intraday_revision")
    ]
    assert len(reeval_prompts) >= 1
    assert "Favor economy over extra comfort" in reeval_prompts[-1]
    assert "motion sensor may miss still viewers" in reeval_prompts[-1]

    # Committing a future-dated calendar event + playbook must NOT trigger today's intraday revision
    future_date = (
        dt_util.now().date().replace(day=1)
        if dt_util.now().month == 12
        else dt_util.now().date()
    )
    future_start = f"{future_date.year + 1}-12-05T15:30:00-05:00"
    future_end = f"{future_date.year + 1}-12-05T22:00:00-05:00"
    before_count = len(captured_prompts)
    future_commit = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Save Bad Movie Night for next year."}],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Bad Movie Night",
                "description": "6 guests",
                "playbook": "Bad Movie Night",
                "start": future_start,
                "end": future_end,
                "all_day": False,
                "spaces": ["tv_room"],
            }
        ],
        proposed_note_actions=[
            {
                "action": "add",
                "scope": NotebookScope.PLAYBOOK,
                "name": "Bad Movie Night",
                "text": "Pre-warm TV Room by 15:30.",
            }
        ],
    )
    await hass.async_block_till_done()
    assert future_commit["triggered_reeval"] is False
    assert len(captured_prompts) == before_count


@pytest.mark.asyncio
async def test_playbooks_calendar_and_weather_gates_zero_waste(
    hass: HomeAssistant,
) -> None:
    """Verify playbooks match active calendar events and coarse weather gates, and stay omitted when inactive."""
    tz = dt_util.DEFAULT_TIME_ZONE
    now = datetime(2026, 11, 28, 9, 30, 0, tzinfo=tz)

    store = ButlerNotebookStore(hass)
    await store.async_load()

    counts, affected = await store.async_apply_actions(
        [
            {
                "action": "add",
                "scope": NotebookScope.PLAYBOOK,
                "name": "Bad Movie Night",
                "text": "Pre-warm Loft by 15:30; slight setback at 16:45. Ignore transient First Floor motion.",
            },
            {
                "action": "add",
                "scope": NotebookScope.PLAYBOOK,
                "name": "Snowstorm",
                "triggers": {
                    "conditions": ["snowy", "snowy-rainy", "rainy", "pouring", "hail"],
                    "temp_below_f": 36,
                },
                "text": "Pre-heat ahead of storm and bump occupied heat +1°F for draft compensation.",
            },
            {
                "action": "add",
                "scope": NotebookScope.PLAYBOOK,
                "name": "Heatwave",
                "triggers": {"temp_above_f": 88},
                "text": "Pre-cool early in the morning to protect thermal mass reserve.",
            },
            {
                "action": "add",
                "scope": NotebookScope.PLAYBOOK,
                "text": "Invalid playbook missing name should be skipped.",
            },
        ],
        now=now,
    )
    assert counts == {"added": 3, "updated": 0, "deleted": 0}
    assert len(affected) == 3

    # Markdown renders Playbooks section with weather gate hints
    md = store.format_markdown()
    assert "**Playbooks**" in md
    assert "**Bad Movie Night:**" in md
    assert "**Snowstorm**" in md
    assert "≤ 36°F" in md

    # Ordinary mild day with no matching calendar events -> 0 playbooks injected
    mild_weather = {
        "current": {"temperature": 52.0, "condition": "cloudy", "wind_speed": 8.0},
        "tomorrow_daily": {
            "temp_low": 44.0,
            "temp_high": 58.0,
            "condition": "partlycloudy",
        },
    }
    assert (
        store.get_reference_playbooks(active_events=[], weather_summary=mild_weather)
        == {}
    )

    # Sunny cold day (30°F, clear) -> Snowstorm gate requires BOTH temp <= 36 AND precipitation
    sunny_cold = {
        "current": {"temperature": 30.0, "condition": "sunny", "wind_speed": 5.0},
        "tomorrow_daily": {"temp_low": 22.0, "temp_high": 34.0, "condition": "sunny"},
    }
    assert (
        store.get_reference_playbooks(active_events=[], weather_summary=sunny_cold)
        == {}
    )

    # Cold + rainy/snowy forecast -> Snowstorm conservative gate fires!
    wintry_mix = {
        "current": {"temperature": 35.0, "condition": "rainy", "wind_speed": 14.0},
        "tomorrow_daily": {
            "temp_low": 28.0,
            "temp_high": 36.0,
            "condition": "snowy-rainy",
        },
    }
    matched_wintry = store.get_reference_playbooks(
        active_events=[], weather_summary=wintry_mix
    )
    assert list(matched_wintry) == ["Snowstorm"]

    # Strict canonical HA weather slugs: non-HA alias ("precipitation") is dropped rather than matched
    await store.async_apply_actions(
        [
            {
                "action": "add",
                "scope": NotebookScope.PLAYBOOK,
                "name": "Bad Slug",
                "triggers": {"conditions": ["precipitation"]},
                "text": "Should have no conditions gate.",
            },
            # Legacy scope aliases ("global", "occasion") are rejected when valid_space_ids is given
            {
                "action": "add",
                "scope": "global",
                "text": "Should be rejected as unknown space scope.",
            },
            {
                "action": "add",
                "scope": "occasion",
                "name": "Bad Scope Playbook",
                "text": "Should be rejected as unknown space scope.",
            },
        ],
        now=now,
        valid_space_ids={"loft"},
    )
    bad_slug_note = next(n for n in store.notes if n.name == "Bad Slug")
    assert bad_slug_note.triggers is None
    assert not any(n.scope in ("global", "occasion") for n in store.notes)
    await store.async_apply_actions(
        [{"action": "delete", "uid": bad_slug_note.uid}], now=now
    )

    # Calendar match via explicit `playbook` tag
    ev_explicit = ButlerCalendarEvent(
        uid="ev1",
        summary="Movie Marathon",
        description="6 guests",
        start="2026-11-28T15:30:00-05:00",
        end="2026-11-28T22:00:00-05:00",
        spaces={"loft": "Occupied for movie"},
        playbook="Bad Movie Night",
    )
    matched_cal = store.get_reference_playbooks(
        active_events=[ev_explicit], weather_summary=mild_weather
    )
    assert list(matched_cal) == ["Bad Movie Night"]

    # Calendar match via case-insensitive summary substring (external calendar compatible!)
    ev_title = ButlerCalendarEvent(
        uid="ev2",
        summary="Bad Movie Night (Loft)",
        description="",
        start="2026-12-05T16:00:00-05:00",
        end="2026-12-05T22:00:00-05:00",
    )
    matched_title = store.get_reference_playbooks(
        active_events=[ev_title], weather_summary=mild_weather
    )
    assert list(matched_title) == ["Bad Movie Night"]

    # Persistence across reload preserves name & triggers
    store2 = ButlerNotebookStore(hass)
    await store2.async_load()
    assert len(store2.notes) == 3
    snow_pb = next(n for n in store2.notes if n.name == "Snowstorm")
    assert snow_pb.triggers is not None
    assert snow_pb.triggers["temp_below_f"] == 36.0
