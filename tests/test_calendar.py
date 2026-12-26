"""Tests for HVAC Butler's private calendar store, CalendarEntity, boundary triggers, and Call Butler briefing."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.calendar import CalendarEntityFeature
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.calendar_store import ButlerCalendarStore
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
)
from custom_components.hvac_butler.prompts import build_briefing_prompt


@pytest.mark.asyncio
async def test_calendar_store_crud_boundaries_and_persistence(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """Verify ButlerCalendarStore add/update/delete, day_notes formatting, and boundary lookup."""
    tz = dt_util.DEFAULT_TIME_ZONE
    now = datetime(2026, 11, 25, 19, 30, 0, tzinfo=tz)
    freezer.move_to(now)

    store = ButlerCalendarStore(hass)
    await store.async_load()

    counts, affected = await store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Thanksgiving Hosting",
                "description": "8 people, heavy cooking; do not pre-boost First Floor.",
                "start": "2026-11-26",
                "end": "2026-11-27",
                "all_day": True,
                "spaces": ["first_floor"],
            },
            {
                "action": "add",
                "summary": "M-I-L in Guest Room",
                "description": "Keep Guest Bedroom on occupied schedule overnight regardless of motion.",
                "start": "2026-11-26T18:00:00",
                "end": "2026-11-27T10:00:00",
                "all_day": False,
                "spaces": ["guest_bedroom"],
            },
        ],
        now=now,
        valid_space_ids={"first_floor", "guest_bedroom"},
    )
    assert counts == {"added": 2, "updated": 0, "deleted": 0}
    assert len(affected) == 2

    # Query events for Thanksgiving window
    events_in_win = store.get_events_in_range(
        datetime(2026, 11, 26, 0, 0, tzinfo=tz),
        datetime(2026, 11, 27, 0, 0, tzinfo=tz),
    )
    assert len(events_in_win) == 2
    assert any(
        e.summary == "Thanksgiving Hosting" and "first_floor" in e.spaces
        for e in events_in_win
    )
    assert any(
        e.summary == "M-I-L in Guest Room" and "guest_bedroom" in e.spaces
        for e in events_in_win
    )

    # Next timed boundary should skip all-day event and return timed start at 18:00 Thu
    nxt = store.get_next_boundaries(now)
    assert nxt is not None
    boundary_utc, items = nxt
    boundary_dt = dt_util.as_local(boundary_utc)
    phase, ev = items[0]
    assert phase == "start"
    assert ev.summary == "M-I-L in Guest Room"
    assert boundary_dt.hour == 18 and boundary_dt.day == 26

    # Update the timed event via uid
    counts2, _ = await store.async_apply_actions(
        [
            {
                "action": "update",
                "uid": ev.uid,
                "summary": "M-I-L in Guest Room (Extended)",
                "description": "Staying through Saturday morning.",
                "start": "2026-11-26T18:00:00",
                "end": "2026-11-28T10:00:00",
                "all_day": False,
                "spaces": ["guest_bedroom"],
            }
        ],
        now=now,
    )
    assert counts2 == {"added": 0, "updated": 1, "deleted": 0}

    # Reload into a fresh store instance to verify HA Store persistence
    store2 = ButlerCalendarStore(hass)
    await store2.async_load()
    assert len(store2.events) == 2
    assert any(e.summary == "M-I-L in Guest Room (Extended)" for e in store2.events)

    # Delete recovery
    assert await store2.async_delete_event(ev.uid) is True
    assert len(store2.events) == 1


def test_build_briefing_prompt_includes_finalize_and_context() -> None:
    """Verify Call Butler briefing prompt renders spaces, entities, standing notes, and finalize mode."""
    prompt = build_briefing_prompt(
        now_iso="2026-11-25T19:30:00-05:00",
        today_day="wednesday",
        spaces=[
            {
                "space_id": "guest_bedroom",
                "name": "Guest Bedroom",
                "default_mode": "unoccupied",
            }
        ],
        entities=[
            {
                "entity_id": "binary_sensor.guest_pir",
                "name": "Guest PIR",
                "category": "presence",
                "scope": "guest_bedroom",
                "current_state": "off",
            }
        ],
        standing_notes=[
            {
                "uid": "abc123",
                "scope": "house",
                "text": "Victorian home; prioritize economy in unused rooms.",
            }
        ],
        upcoming_events=[],
        messages=[
            {
                "role": "user",
                "content": "Tomorrow is Thanksgiving, M-I-L staying in guest room.",
            }
        ],
        finalize=True,
    )
    assert "FINALIZE MODE" in prompt
    assert "guest_bedroom" in prompt
    assert "calendar_actions" in prompt
    assert "note_actions" in prompt
    assert "binary_sensor.guest_pir" in prompt
    assert "Nightly Macro-Planner" in prompt
    assert "Intraday Reviser" in prompt


@pytest.mark.asyncio
async def test_calendar_entity_brief_commit_and_day_notes_integration(
    hass: HomeAssistant,
) -> None:
    """End-to-end test: CalendarEntity is delete-only, Call Butler commits notes, and planner sees day_notes."""
    # Wire fake schedule storage so coordinator setup succeeds cleanly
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
        "climate.guest_bedroom_space",
        "heat_cool",
        {
            "friendly_name": "Guest Bedroom Space",
            "space_id": "guest_bedroom",
            "current_temperature": 62.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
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
        if eid == "schedule.guest_occ":
            return {eid: occ_week}
        if eid == "schedule.guest_unocc":
            return {eid: unocc_week}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    captured_prompts: list[tuple[str, str]] = []
    now_local = dt_util.now()
    active_start = (now_local - timedelta(minutes=5)).isoformat()
    active_end = (now_local + timedelta(hours=4)).isoformat()

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        task_name = call.data["task_name"]
        instructions = call.data["instructions"]
        captured_prompts.append((task_name, instructions))
        if task_name == "hvac_butler_briefing":
            return {
                "data": json.dumps(
                    {
                        "reply": "Understood—I've noted that Guest Bedroom should stay occupied tonight.",
                        "ready_to_commit": True,
                        "calendar_actions": [
                            {
                                "action": "add",
                                "summary": "Guest staying overnight",
                                "description": "Keep Guest Bedroom on occupied schedule regardless of vacancy sensors.",
                                "start": active_start,
                                "end": active_end,
                                "all_day": False,
                                "spaces": ["guest_bedroom"],
                            }
                        ],
                    }
                )
            }
        # Intraday revision triggered by immediate re-eval
        return {
            "data": json.dumps(
                {
                    "spaces": {
                        "guest_bedroom": {
                            "schedule_updates": None,
                            "comfort_boost": None,
                            "intraday_explanation": "Honored calendar note.",
                            "watch": {
                                "triggers": [],
                                "recheck_at": (
                                    dt_util.now() + timedelta(hours=3)
                                ).isoformat(),
                                "watching_summary": "Honoring guest calendar event.",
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
            CONF_WEATHER_ENTITY: "",
            CONF_ALARM_ENTITY: "",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.guest_bedroom_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.guest_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.guest_unocc",
                    CONF_DEFAULT_MODE: "unoccupied",
                    CONF_PRESENCE_SENSORS: [],
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Verify calendar.hvac_butler_notes entity exists and is DELETE_EVENT-only
    cal_state = hass.states.get("calendar.hvac_butler_notes")
    assert cal_state is not None
    assert cal_state.attributes.get("supported_features") == int(
        CalendarEntityFeature.DELETE_EVENT
    )

    coordinator = hass.data[DOMAIN][entry.entry_id]
    # Simulate user hitting Done directly after stating their plan -> triggers finalize + commit + immediate re-eval
    res = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Guest staying in guest bedroom tonight."}],
        proposed_actions=[],
    )
    await hass.async_block_till_done()

    assert res["committed"] == {"added": 1, "updated": 0, "deleted": 0}
    assert res["triggered_reeval"] is True

    # Confirm the immediately triggered intraday revision received structured `calendar_events`
    intraday_prompts = [
        instr
        for tname, instr in captured_prompts
        if tname == "hvac_butler_intraday_revision"
    ]
    assert len(intraday_prompts) == 1
    assert "Guest staying overnight" in intraday_prompts[0]
    assert '"calendar_events"' in intraday_prompts[0]
    assert "Calendar Events" in intraday_prompts[0]

    # Confirm calendar entity now reflects the active event
    cal_state_after = hass.states.get("calendar.hvac_butler_notes")
    assert cal_state_after is not None
    assert cal_state_after.state == "on"
    assert cal_state_after.attributes.get("message") == "Guest staying overnight"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_calendar_store_recurring_events_rrule_and_exdates(
    hass: HomeAssistant,
) -> None:
    """Verify RFC 5545 RRULE recurring events expand, survive pruning, fire boundaries, and support single-occurrence delete."""
    tz = dt_util.DEFAULT_TIME_ZONE
    # Monday 2026-11-30 07:00
    now = datetime(2026, 11, 30, 7, 0, 0, tzinfo=tz)

    store = ButlerCalendarStore(hass)
    await store.async_load()

    counts, affected = await store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Doug Office Commute",
                "description": "Typically in office Tue-Thu; Home Office unoccupied unless presence triggers.",
                "start": "2026-11-10T08:00:00",  # Started 3 weeks ago — must NOT be pruned
                "end": "2026-11-10T17:30:00",
                "all_day": False,
                "rrule": "RRULE:FREQ=WEEKLY;BYDAY=TU,WE,TH",
                "spaces": ["home_office"],
            }
        ],
        now=now,
        valid_space_ids={"home_office"},
    )
    assert counts == {"added": 1, "updated": 0, "deleted": 0}
    assert len(store.events) == 1
    ev = store.events[0]
    assert ev.rrule == "FREQ=WEEKLY;BYDAY=TU,WE,TH"

    # Monday has no occurrence; Tuesday Dec 1 has 08:00-17:30
    mon_events = store.get_events_in_range(
        datetime(2026, 11, 30, 0, 0, tzinfo=tz),
        datetime(2026, 12, 1, 0, 0, tzinfo=tz),
    )
    assert mon_events == []

    tue_events = store.get_events_in_range(
        datetime(2026, 12, 1, 0, 0, tzinfo=tz),
        datetime(2026, 12, 2, 0, 0, tzinfo=tz),
    )
    assert len(tue_events) == 1
    assert "2026-12-01 08:00–17:30" in tue_events[0].format_window_label()
    assert tue_events[0].summary == "Doug Office Commute"

    # Full week query returns 3 concrete occurrences (Tue, Wed, Thu)
    week_events = store.get_events_in_range(
        datetime(2026, 11, 30, 0, 0, tzinfo=tz),
        datetime(2026, 12, 7, 0, 0, tzinfo=tz),
    )
    assert len(week_events) == 3
    assert [e.start[:10] for e in week_events] == [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]
    # HA CalendarEvent carries rrule and recurrence_id
    ha_ev = week_events[0].to_ha_calendar_event()
    assert ha_ev.rrule == "FREQ=WEEKLY;BYDAY=TU,WE,TH"
    assert ha_ev.recurrence_id == week_events[0].start

    # get_upcoming_events returns 1 concise master series for briefing prompt
    upcoming = store.get_upcoming_events(now, days=30)
    assert len(upcoming) == 1
    assert upcoming[0].to_prompt_dict()["rrule"] == "FREQ=WEEKLY;BYDAY=TU,WE,TH"

    # Next timed boundary from Monday 07:00 is Tuesday Dec 1 08:00 start
    nxt = store.get_next_boundaries(now)
    assert nxt is not None
    b_utc, b_items = nxt
    b_dt = dt_util.as_local(b_utc)
    phase, b_ev = b_items[0]
    assert phase == "start"
    assert b_dt.date().isoformat() == "2026-12-01"
    assert b_dt.hour == 8
    assert b_ev.summary == "Doug Office Commute"

    # Deleting a single occurrence (Tuesday Dec 1) records an exdate and leaves Wed/Thu intact
    assert (
        await store.async_delete_event(ev.uid, recurrence_id=week_events[0].start)
        is True
    )
    week_after = store.get_events_in_range(
        datetime(2026, 11, 30, 0, 0, tzinfo=tz),
        datetime(2026, 12, 7, 0, 0, tzinfo=tz),
    )
    assert [e.start[:10] for e in week_after] == ["2026-12-02", "2026-12-03"]

    # Persistence round-trip preserves rrule and exdates
    store2 = ButlerCalendarStore(hass)
    await store2.async_load()
    assert len(store2.events) == 1
    assert store2.events[0].rrule == "FREQ=WEEKLY;BYDAY=TU,WE,TH"
    assert len(store2.events[0].exdates) == 1


@pytest.mark.asyncio
async def test_briefing_early_end_and_delete_trigger_replan_and_reconcile(
    hass: HomeAssistant,
) -> None:
    """Shortening an active event to end now/earlier or deleting it since yesterday's 21:00 plan must re-plan then reconcile intraday."""
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "friendly_name": "First Floor Space",
            "space_id": "first_floor",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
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
        if eid == "schedule.first_occ":
            return {eid: occ_week}
        if eid == "schedule.first_unocc":
            return {eid: unocc_week}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    captured_tasks: list[tuple[str, str]] = []

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        task_name = call.data["task_name"]
        instructions = call.data["instructions"]
        captured_tasks.append((task_name, instructions))
        if task_name == "hvac_butler_briefing":
            return {
                "data": json.dumps(
                    {
                        "reply": "Noted.",
                        "ready_to_commit": True,
                        "calendar_actions": [],
                    }
                )
            }
        if task_name == "hvac_butler_nightly_plan":
            return {
                "data": json.dumps(
                    {
                        "spaces": {
                            "first_floor": {
                                "tonight_remaining": [],
                                "tomorrow": [],
                                "daily_plan_summary": "Refreshed plan without Movie Night.",
                                "watch": {
                                    "triggers": [],
                                    "recheck_at": (
                                        dt_util.now() + timedelta(hours=3)
                                    ).isoformat(),
                                    "watching_summary": "Re-check after plan.",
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
                        "first_floor": {
                            "schedule_updates": None,
                            "comfort_boost": None,
                            "intraday_explanation": "Reconciled with live state.",
                            "watch": {
                                "triggers": [],
                                "recheck_at": (
                                    dt_util.now() + timedelta(hours=3)
                                ).isoformat(),
                                "watching_summary": "Re-check after reconcile.",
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
            CONF_WEATHER_ENTITY: "",
            CONF_ALARM_ENTITY: "",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.first_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.first_unocc",
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: [],
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]
    now_local = dt_util.now()
    movie_start = (now_local - timedelta(hours=2)).isoformat()
    movie_orig_end = (now_local + timedelta(hours=1)).isoformat()

    # Seed an active "Movie Night" event ending in 1 hour
    _, added = await coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Set back First Floor during Movie Night.",
                "start": movie_start,
                "end": movie_orig_end,
                "all_day": False,
                "spaces": ["first_floor"],
            }
        ],
        now=now_local,
    )
    movie_uid = added[0].uid

    # 1. Shorten Movie Night to end right now (<= now_local) via Call Butler commit
    captured_tasks.clear()
    ended_now = (now_local - timedelta(seconds=5)).isoformat()
    res_shorten = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Movie Night is ending early."}],
        proposed_actions=[
            {
                "action": "update",
                "uid": movie_uid,
                "summary": "Movie Night",
                "description": "Ended early.",
                "start": movie_start,
                "end": ended_now,
                "all_day": False,
                "spaces": ["first_floor"],
            }
        ],
    )
    await hass.async_block_till_done()

    assert res_shorten["triggered_reeval"] is True
    assert [t[0] for t in captured_tasks] == [
        "hvac_butler_nightly_plan",
        "hvac_butler_intraday_revision",
    ]
    # Nightly re-plan should NOT include the now-ended Movie Night
    assert "Movie Night" not in captured_tasks[0][1]

    # 2. Call Butler briefing still sees the recently ended Movie Night (since yesterday's 21:00 plan)
    captured_tasks.clear()
    await coordinator.async_brief_butler(
        [{"role": "user", "content": "Actually delete Movie Night altogether."}]
    )
    assert len(captured_tasks) == 1
    assert captured_tasks[0][0] == "hvac_butler_briefing"
    assert "Movie Night" in captured_tasks[0][1]

    # 3. Deleting Movie Night via Call Butler also triggers re-plan then immediate intraday reconciliation
    captured_tasks.clear()
    res_delete = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Delete Movie Night."}],
        proposed_actions=[{"action": "delete", "uid": movie_uid}],
    )
    await hass.async_block_till_done()

    assert res_delete["committed"]["deleted"] == 1
    assert res_delete["triggered_reeval"] is True
    assert [t[0] for t in captured_tasks] == [
        "hvac_butler_nightly_plan",
        "hvac_butler_intraday_revision",
    ]
    assert '"phase": "deleted"' in captured_tasks[1][1]

    # 4. Adding and deleting a far-future event (next week) does NOT trigger re-plan
    captured_tasks.clear()
    far_start = (now_local + timedelta(days=7)).isoformat()
    far_end = (now_local + timedelta(days=7, hours=2)).isoformat()
    res_far = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Next week dinner."}],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Next Week Dinner",
                "description": "Guests next week.",
                "start": far_start,
                "end": far_end,
                "all_day": False,
                "spaces": ["first_floor"],
            }
        ],
    )
    await hass.async_block_till_done()

    assert res_far["triggered_reeval"] is False
    assert captured_tasks == []

    # 5. Native Calendar UI delete of an event in the active planning period triggers re-plan + reconcile
    _, added2 = await coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Dinner Party",
                "description": "Hosting dinner.",
                "start": (now_local - timedelta(hours=3)).isoformat(),
                "end": (now_local - timedelta(hours=1)).isoformat(),
                "all_day": False,
                "spaces": ["first_floor"],
            }
        ],
        now=now_local,
    )
    captured_tasks.clear()
    assert await coordinator.async_delete_calendar_event(added2[0].uid) is True
    await hass.async_block_till_done()

    assert [t[0] for t in captured_tasks] == [
        "hvac_butler_nightly_plan",
        "hvac_butler_intraday_revision",
    ]
    assert '"phase": "deleted"' in captured_tasks[1][1]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_calendar_store_unified_spaces_utc_until_and_simultaneous_boundaries(
    hass: HomeAssistant,
) -> None:
    """Verify plain-English spaces map, legacy v0.2.0 migration, safe action handling, UTC RRULE UNTIL=...Z, and UTC simultaneous boundaries."""
    from custom_components.hvac_butler.calendar_store import normalize_event_spaces

    # Plain-English spaces map (non-string values degrade safely to "" without crashing)
    assert normalize_event_spaces(
        {
            "loft": "Hosting friends; +1°F cozy",
            "first_floor": {"min_occupied": 85},
            "invalid_space": "Ignored",
            "*": "Dropped wildcard",
        },
        valid_space_ids={"loft", "first_floor", "home_office"},
    ) == {
        "loft": "Hosting friends; +1°F cozy",
        "first_floor": "",
    }
    assert normalize_event_spaces(["home_office"], valid_space_ids={"home_office"}) == {
        "home_office": ""
    }

    tz = dt_util.DEFAULT_TIME_ZONE
    base_day = (dt_util.now() + timedelta(days=1)).date()
    now = datetime(base_day.year, base_day.month, base_day.day, 18, 0, 0, tzinfo=tz)
    d0 = base_day
    d1 = base_day + timedelta(days=7)
    d2 = base_day + timedelta(days=14)

    store = ButlerCalendarStore(hass)
    await store.async_load()

    # Compute UTC UNTIL 1 hour after the 3rd weekly occurrence at 20:00 local (timezone-independent)
    until_utc = dt_util.as_utc(
        datetime(d2.year, d2.month, d2.day, 21, 0, 0, tzinfo=tz)
    ).strftime("%Y%m%dT%H%M%SZ")

    counts, _ = await store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Hosting friends",
                "start": f"{d0.isoformat()}T20:00:00",
                "end": f"{d0.isoformat()}T23:00:00",
                "all_day": False,
                "spaces": {
                    "loft": "Expected occupied; Extra cozy (+1°F)",
                    "first_floor": "Usually empty during movie",
                    "invalid_space": "Ignored",
                },
            },
            {
                "action": "add",
                "summary": "Weekly Standup",
                "description": "Recurring with UTC UNTIL.",
                "start": f"{d0.isoformat()}T20:00:00",
                "end": f"{d0.isoformat()}T21:00:00",
                "all_day": False,
                "rrule": f"FREQ=WEEKLY;UNTIL={until_utc}",
                "spaces": ["home_office"],  # Legacy list form still accepted cleanly
            },
            {
                "action": "add",
                "summary": "Out to Dinner",
                "description": "Everyone away",
                "start": f"{d0.isoformat()}T22:00:00",
                "end": f"{d0.isoformat()}T23:30:00",
                "all_day": False,
                "spaces": {},
            },
            # Regression: unknown action and update with missing uid must NOT fall through to add!
            {
                "action": "noop",
                "summary": "Should Not Be Created",
                "start": f"{d0.isoformat()}T22:00:00",
                "end": f"{d0.isoformat()}T23:00:00",
            },
            {
                "action": "update",
                "uid": "nonexistent_uid",
                "summary": "Ghost Update",
                "start": f"{d0.isoformat()}T22:00:00",
                "end": f"{d0.isoformat()}T23:00:00",
            },
        ],
        now=now,
        valid_space_ids={"loft", "first_floor", "home_office"},
    )
    assert counts == {"added": 3, "updated": 0, "deleted": 0}
    assert len(store.events) == 3

    # Both 20:00 events fire together -> get_next_boundaries returns both in UTC
    nxt = store.get_next_boundaries(now)
    assert nxt is not None
    next_utc, boundaries = nxt
    assert next_utc.tzinfo is not None and next_utc.utcoffset() == timedelta(0)
    assert len(boundaries) == 2
    assert {ev.summary for _, ev in boundaries} == {"Movie Night", "Weekly Standup"}

    # UTC UNTIL=...Z expands cleanly over 3 weeks and stops before week 4
    d_end = base_day + timedelta(days=25)
    expanded_range = store.get_events_in_range(
        datetime(d0.year, d0.month, d0.day, 0, 0, tzinfo=tz),
        datetime(d_end.year, d_end.month, d_end.day, 0, 0, tzinfo=tz),
    )
    standups = [e for e in expanded_range if e.summary == "Weekly Standup"]
    assert [e.start[:10] for e in standups] == [
        d0.isoformat(),
        d1.isoformat(),
        d2.isoformat(),
    ]

    # Persistence round-trip preserves plain-English spaces map, affected_space_ids(), and HA Calendar UI display
    store2 = ButlerCalendarStore(hass)
    await store2.async_load()
    movie = next(e for e in store2.events if e.summary == "Movie Night")
    assert movie.spaces == {
        "loft": "Expected occupied; Extra cozy (+1°F)",
        "first_floor": "Usually empty during movie",
    }
    assert movie.affected_space_ids() == ["first_floor", "loft"]
    assert movie.to_prompt_dict()["spaces"] == movie.spaces
    assert movie.to_planner_dict()["spaces"] == movie.spaces
    ha_movie = movie.to_ha_calendar_event()
    assert ha_movie.description is not None
    assert "loft (Expected occupied; Extra cozy (+1°F))" in ha_movie.description
    assert "first_floor (Usually empty during movie)" in ha_movie.description

    dinner = next(e for e in store2.events if e.summary == "Out to Dinner")
    assert dinner.spaces == {}
    assert dinner.affected_space_ids() is None

    standup = next(e for e in store2.events if e.summary == "Weekly Standup")
    assert standup.spaces == {"home_office": ""}
    assert standup.affected_space_ids() == ["home_office"]

    # Recurring event with source_* metadata preserves attribution & copies spaces map
    ext_ev = await store2.async_upsert_external_event(
        existing_uid=None,
        summary="External Movie Series",
        description="Synced series",
        start=f"{d0.isoformat()}T19:00:00",
        end=f"{d0.isoformat()}T21:00:00",
        all_day=False,
        spaces={"loft": "Occupied for movie"},
        source_calendar="calendar.family",
        source_event_key="ext_key_1",
        valid_space_ids={"loft", "first_floor"},
        now=now,
    )
    assert ext_ev is not None
    ext_ev.rrule = f"FREQ=WEEKLY;UNTIL={until_utc}"
    ext_ev.source_summary = "Raw External Movie"
    ext_ev.source_uid = "src-uid-123"
    occ_list = ext_ev.expand_occurrences(
        datetime(d0.year, d0.month, d0.day, 0, 0, tzinfo=tz),
        datetime(d_end.year, d_end.month, d_end.day, 0, 0, tzinfo=tz),
    )
    assert len(occ_list) == 3
    assert occ_list[0].source_calendar == "calendar.family"
    assert occ_list[0].source_event_key == "ext_key_1"
    assert occ_list[0].source_summary == "Raw External Movie"
    assert occ_list[0].source_uid == "src-uid-123"
    assert occ_list[0].spaces == {"loft": "Occupied for movie"}
    occ_list[0].spaces["loft"] = "Mutated"
    assert ext_ev.spaces["loft"] == "Occupied for movie"


@pytest.mark.asyncio
async def test_dst_spring_forward_and_fall_back_calendar_math(
    hass: HomeAssistant,
) -> None:
    """Verify Spring-Forward recurring expansion and Fall-Back external event normalization in America/New_York."""
    from zoneinfo import ZoneInfo

    from custom_components.hvac_butler.calendar_store import ButlerCalendarEvent
    from custom_components.hvac_butler.external_calendars import (
        _normalize_external_times,
    )

    ny = ZoneInfo("America/New_York")
    orig_tz = dt_util.DEFAULT_TIME_ZONE
    try:
        dt_util.set_default_time_zone(ny)

        # 1. Fall-Back night (2026-11-01): 01:30 EDT (-04:00) -> 01:15 EST (-05:00) is a valid 45m event
        s_iso, e_iso, is_all_day = _normalize_external_times(
            "2026-11-01T01:30:00-04:00",
            "2026-11-01T01:15:00-05:00",
        )
        assert is_all_day is False
        s_parsed = dt_util.parse_datetime(s_iso)
        e_parsed = dt_util.parse_datetime(e_iso)
        assert s_parsed is not None and e_parsed is not None
        assert (dt_util.as_utc(e_parsed) - dt_util.as_utc(s_parsed)) == timedelta(
            minutes=45
        )

        # 2. Spring-Forward night (2026-03-08): 02:30 wall-clock recurring occurrence stays 1h in UTC
        ev = ButlerCalendarEvent(
            uid="dst_spring",
            summary="Early Shift",
            description="Daily 02:30",
            start="2026-03-07T02:30:00-05:00",
            end="2026-03-07T03:30:00-05:00",
            all_day=False,
            rrule="FREQ=DAILY;COUNT=3",
        )
        occs = ev.expand_occurrences(
            datetime(2026, 3, 7, 0, 0, tzinfo=ny),
            datetime(2026, 3, 10, 0, 0, tzinfo=ny),
        )
        assert len(occs) == 3
        spring_occ = occs[1]
        assert spring_occ.start == spring_occ.start_dt().isoformat()
        assert (
            dt_util.as_utc(spring_occ.end_dt()) - dt_util.as_utc(spring_occ.start_dt())
        ) == timedelta(hours=1)
    finally:
        dt_util.set_default_time_zone(orig_tz)


@pytest.mark.asyncio
async def test_calendar_people_normalization_persistence_updates_and_display(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify people normalization, round-trip persistence, update preservation/clearing, expansion, and UI display."""
    from custom_components.hvac_butler.calendar_store import (
        ButlerCalendarStore,
        normalize_event_people,
    )

    with caplog.at_level("WARNING"):
        normalized = normalize_event_people(
            {
                " Doug ": "AWAY",
                "Grandma": "Home",
                "Alissa": "invalid_status",
                "": "away",
            }
        )
        non_dict_norm = normalize_event_people(["doug"])
    assert normalized == {"Doug": "away", "Grandma": "home"}
    assert non_dict_norm == {}
    assert "Ignoring invalid calendar person status" in caplog.text
    assert "Ignoring non-dict calendar people payload" in caplog.text

    tz = dt_util.DEFAULT_TIME_ZONE
    base_day = (dt_util.now() + timedelta(days=1)).date()
    now = datetime(base_day.year, base_day.month, base_day.day, 9, 0, 0, tzinfo=tz)

    store = ButlerCalendarStore(hass)
    await store.async_load()

    counts, added = await store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Doug at Dentist",
                "description": "In-person appointment",
                "start": f"{base_day.isoformat()}T14:00:00",
                "end": f"{base_day.isoformat()}T15:00:00",
                "all_day": False,
                "people": {"Doug": "away"},
            },
            {
                "action": "add",
                "summary": "Grandma Visiting",
                "description": "Staying in guest room",
                "start": f"{base_day.isoformat()}T16:00:00",
                "end": f"{base_day.isoformat()}T22:00:00",
                "all_day": False,
                "rrule": "FREQ=WEEKLY;COUNT=2",
                "people": {"Grandma": "home"},
                "spaces": {"guest_room": "Occupied overnight"},
            },
        ],
        now=now,
        valid_space_ids={"first_floor", "guest_room"},
    )
    assert counts == {"added": 2, "updated": 0, "deleted": 0}
    dentist_uid = next(e.uid for e in added if e.summary == "Doug at Dentist")

    # Persistence round-trip
    store2 = ButlerCalendarStore(hass)
    await store2.async_load()
    dentist = store2.get_event(dentist_uid)
    assert dentist is not None
    assert dentist.people == {"Doug": "away"}
    assert dentist.spaces == {}
    assert dentist.affected_space_ids() is None
    assert dentist.to_prompt_dict()["people"] == {"Doug": "away"}
    assert dentist.to_planner_dict()["people"] == {"Doug": "away"}
    ha_dentist = dentist.to_ha_calendar_event()
    assert ha_dentist.description is not None
    assert "People: Doug (away)" in ha_dentist.description

    # Direct __post_init__ validation (including people=None)
    from custom_components.hvac_butler.calendar_store import ButlerCalendarEvent

    family_trip = ButlerCalendarEvent(
        uid="trip_1",
        summary="Family Vacation",
        description="Gone for weekend",
        start=f"{base_day.isoformat()}T08:00:00",
        end=f"{base_day.isoformat()}T20:00:00",
        people={" Doug ": "AWAY", "Alissa": "away"},
    )
    assert family_trip.people == {"Doug": "away", "Alissa": "away"}
    ha_trip = family_trip.to_ha_calendar_event()
    assert ha_trip.description is not None
    assert "People: Doug (away), Alissa (away)" in ha_trip.description

    none_people_ev = ButlerCalendarEvent(
        uid="none_p",
        summary="Legacy",
        description="",
        start=f"{base_day.isoformat()}T08:00:00",
        end=f"{base_day.isoformat()}T09:00:00",
        people=None,  # type: ignore[arg-type]
    )
    assert none_people_ev.people == {}

    # Event with both people and a room in spaces wakes whole house (affected_space_ids is None)
    grandma = next(e for e in store2.events if e.summary == "Grandma Visiting")
    assert grandma.people == {"Grandma": "home"}
    assert grandma.spaces == {"guest_room": "Occupied overnight"}
    assert grandma.affected_space_ids() is None
    ha_grandma = grandma.to_ha_calendar_event()
    assert ha_grandma.description is not None
    assert "People: Grandma (home)" in ha_grandma.description
    assert "Spaces: guest_room (Occupied overnight)" in ha_grandma.description

    # Recurring expansion deep-copies people map
    occ_list = grandma.expand_occurrences(
        datetime(base_day.year, base_day.month, base_day.day, 0, 0, tzinfo=tz),
        datetime(base_day.year, base_day.month, base_day.day, 0, 0, tzinfo=tz)
        + timedelta(days=14),
    )
    assert len(occ_list) == 2
    assert occ_list[0].people == {"Grandma": "home"}
    occ_list[0].people["Grandma"] = "away"
    assert grandma.people == {"Grandma": "home"}

    # Update omitting "people" preserves existing people; providing "people" replaces/clears it
    upd1, _ = await store2.async_apply_actions(
        [
            {
                "action": "update",
                "uid": dentist_uid,
                "summary": "Doug at Dentist (Confirmed)",
                "description": "In-person appointment",
                "start": f"{base_day.isoformat()}T14:00:00",
                "end": f"{base_day.isoformat()}T15:00:00",
                "all_day": False,
            }
        ],
        now=now,
    )
    assert upd1 == {"added": 0, "updated": 1, "deleted": 0}
    dentist_after_title_edit = store2.get_event(dentist_uid)
    assert dentist_after_title_edit is not None
    assert dentist_after_title_edit.people == {"Doug": "away"}

    upd2, _ = await store2.async_apply_actions(
        [
            {
                "action": "update",
                "uid": dentist_uid,
                "summary": "Doug & Alissa at Dentist",
                "description": "Both going",
                "start": f"{base_day.isoformat()}T14:00:00",
                "end": f"{base_day.isoformat()}T15:00:00",
                "all_day": False,
                "people": {"Doug": "away", "Alissa": "away"},
            }
        ],
        now=now,
    )
    assert upd2 == {"added": 0, "updated": 1, "deleted": 0}
    assert store2.get_event(dentist_uid).people == {  # type: ignore[union-attr]
        "Doug": "away",
        "Alissa": "away",
    }

    upd3, _ = await store2.async_apply_actions(
        [
            {
                "action": "update",
                "uid": dentist_uid,
                "summary": "Dentist (Telehealth)",
                "description": "Home call",
                "start": f"{base_day.isoformat()}T14:00:00",
                "end": f"{base_day.isoformat()}T15:00:00",
                "all_day": False,
                "people": {},
            }
        ],
        now=now,
    )
    assert upd3 == {"added": 0, "updated": 1, "deleted": 0}
    dentist_cleared = store2.get_event(dentist_uid)
    assert dentist_cleared is not None
    assert dentist_cleared.people == {}
    assert "people" not in dentist_cleared.to_planner_dict()
    assert dentist_cleared.to_prompt_dict()["people"] == {}

    # Direct async_upsert_external_event with people=None clears stale people (matching spaces=None)
    ext_ev = await store2.async_upsert_external_event(
        existing_uid=None,
        summary="External Visit",
        description="Away",
        start=f"{base_day.isoformat()}T10:00:00",
        end=f"{base_day.isoformat()}T11:00:00",
        all_day=False,
        people={"Doug": "away"},
        source_calendar="calendar.doug",
        source_event_key="ext_people_clear_key",
        now=now,
    )
    assert ext_ev is not None and ext_ev.people == {"Doug": "away"}
    ext_updated = await store2.async_upsert_external_event(
        existing_uid=ext_ev.uid,
        summary="External Visit (Virtual)",
        description="Home now",
        start=f"{base_day.isoformat()}T10:00:00",
        end=f"{base_day.isoformat()}T11:00:00",
        all_day=False,
        people=None,
        source_calendar="calendar.doug",
        source_event_key="ext_people_clear_key",
        now=now,
    )
    assert ext_updated is not None
    assert ext_updated.people == {}

    # Non-string space values in persisted storage load safely without crashing or dropping the event
    legacy_store = ButlerCalendarStore(hass)
    await legacy_store._store.async_save(
        {
            "events": [
                {
                    "uid": "legacy_v020",
                    "summary": "Legacy Event",
                    "description": "Original desc",
                    "start": f"{base_day.isoformat()}T12:00:00",
                    "end": f"{base_day.isoformat()}T15:00:00",
                    "all_day": False,
                    "spaces": {
                        "loft": {"min_occupied": 90, "note": "Warm up"},
                        "*": {"min_unoccupied": 85},
                    },
                }
            ]
        }
    )
    await legacy_store.async_load()
    migrated = legacy_store.get_event("legacy_v020")
    assert migrated is not None
    assert migrated.spaces == {"loft": ""}
    assert migrated.description == "Original desc"


@pytest.mark.asyncio
async def test_calendar_mutation_paths_advance_updated_at(
    hass: HomeAssistant,
) -> None:
    """Every ButlerCalendarStore mutation path must stamp updated_at so boundary coverage detects edits."""
    from unittest.mock import patch

    store = ButlerCalendarStore(hass)
    await store.async_load()
    tz = dt_util.DEFAULT_TIME_ZONE
    t0 = datetime(2026, 12, 18, 8, 0, tzinfo=tz)
    t1 = t0 + timedelta(minutes=10)
    t2 = t0 + timedelta(minutes=20)
    t3 = t0 + timedelta(minutes=30)

    # 1. async_apply_actions add -> stamps created_at & updated_at
    await store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Recurring Sync",
                "description": "Initial",
                "start": "2026-12-19T10:00:00",
                "end": "2026-12-19T11:00:00",
                "all_day": False,
                "rrule": "FREQ=DAILY;COUNT=4",
            }
        ],
        now=t0,
    )
    ev = store.events[0]
    mod0 = ev.last_modified_utc()
    assert mod0 == dt_util.as_utc(t0)

    # 2. async_apply_actions update -> advances updated_at
    await store.async_apply_actions(
        [
            {
                "action": "update",
                "uid": ev.uid,
                "summary": "Recurring Sync Edited",
                "description": "Updated",
                "start": "2026-12-19T10:00:00",
                "end": "2026-12-19T11:00:00",
                "all_day": False,
                "rrule": "FREQ=DAILY;COUNT=4",
            }
        ],
        now=t1,
    )
    mod1 = ev.last_modified_utc()
    assert mod1 is not None and mod1 > mod0

    # 3. async_update_event_times -> advances updated_at
    await store.async_update_event_times(
        ev.uid,
        start="2026-12-19T11:00:00",
        end="2026-12-19T12:00:00",
        all_day=False,
        now=t2,
    )
    mod2 = ev.last_modified_utc()
    assert mod2 is not None and mod2 > mod1

    # 4. async_add_exdate -> advances updated_at
    with patch(
        "custom_components.hvac_butler.calendar_store.dt_util.now",
        return_value=t3,
    ):
        assert await store.async_add_exdate(ev.uid, "2026-12-20") is True
    mod3 = ev.last_modified_utc()
    assert mod3 is not None and mod3 > mod2

    # 5. async_delete_event single occurrence (recurrence_id) -> advances updated_at
    t4 = t3 + timedelta(minutes=10)
    with patch(
        "custom_components.hvac_butler.calendar_store.dt_util.now",
        return_value=t4,
    ):
        assert (
            await store.async_delete_event(ev.uid, recurrence_id="2026-12-21T11:00:00")
            is True
        )
    mod4 = ev.last_modified_utc()
    assert mod4 is not None and mod4 > mod3

    # 6. async_upsert_external_event create & update -> stamps & advances updated_at
    ext = await store.async_upsert_external_event(
        existing_uid=None,
        summary="External Event",
        description="Away",
        start="2026-12-19T14:00:00",
        end="2026-12-19T15:00:00",
        all_day=False,
        source_calendar="calendar.doug",
        source_event_key="k_updated_at",
        now=t1,
    )
    assert ext is not None
    ext_mod1 = ext.last_modified_utc()
    assert ext_mod1 == dt_util.as_utc(t1)

    ext2 = await store.async_upsert_external_event(
        existing_uid=ext.uid,
        summary="External Event Updated",
        description="Home",
        start="2026-12-19T14:00:00",
        end="2026-12-19T15:00:00",
        all_day=False,
        source_calendar="calendar.doug",
        source_event_key="k_updated_at",
        now=t2,
    )
    assert ext2 is not None
    ext_mod2 = ext2.last_modified_utc()
    assert ext_mod2 is not None and ext_mod2 > ext_mod1


@pytest.mark.asyncio
async def test_briefing_comfort_boost_commit_and_shadow_mode_gating(
    hass: HomeAssistant,
) -> None:
    """Call Butler exposes comfort_boost_available, clamps & dispatches on Butler preset, skips shadow mode."""
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "friendly_name": "First Floor Space",
            "space_id": "first_floor",
            "current_temperature": 67.0,
            "preset_mode": "Butler",
            "preset_modes": ["Baseline", "Butler"],
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {
            "friendly_name": "Loft Space",
            "space_id": "loft",
            "current_temperature": 62.0,
            "preset_mode": "Baseline",
            "preset_modes": ["Baseline", "Butler"],
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )

    boost_calls: list[dict[str, Any]] = []

    async def _handle_comfort_boost(call: ServiceCall) -> None:
        boost_calls.append(dict(call.data))

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        return {
            "data": json.dumps(
                {
                    "reply": "Ready to apply a warmer comfort boost on the First Floor—click Save & Apply.",
                    "ready_to_commit": True,
                    "calendar_actions": [],
                    "note_actions": [],
                    "almanac_actions": [],
                    "comfort_boost_actions": [
                        {
                            "space_id": "first_floor",
                            "feeling": "too_cold",
                            "delta_f": 9.0,
                            "duration_minutes": 300,
                        },
                        {
                            "space_id": "loft",
                            "feeling": "too_cold",
                            "delta_f": 2.0,
                            "duration_minutes": 60,
                        },
                    ],
                    "question_resolutions": [],
                }
            )
        }

    hass.services.async_register("hvac_fusion", "comfort_boost", _handle_comfort_boost)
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
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.first_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.first_unocc",
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: [],
                },
                {
                    CONF_CLIMATE_ENTITY: "climate.loft_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.loft_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.loft_unocc",
                    CONF_DEFAULT_MODE: "unoccupied",
                    CONF_PRESENCE_SENSORS: [],
                },
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]

    # Inventory reports comfort_boost_available only for Butler-preset spaces and flags shadow_mode
    spaces_info, _entities = coordinator._build_briefing_inventory()
    by_id = {s["space_id"]: s for s in spaces_info}
    assert by_id["first_floor"]["comfort_boost_available"] is True
    assert "shadow_mode" not in by_id["first_floor"]
    assert by_id["loft"]["comfort_boost_available"] is False
    assert by_id["loft"]["shadow_mode"] is True

    # Turn 1: brief returns comfort_boost_actions and logs open session
    msgs = [{"role": "user", "content": "Make it warmer"}]
    turn = await coordinator.async_brief_butler(
        msgs, user_name="Doug", session_id="boost-sess-1"
    )
    assert len(turn["comfort_boost_actions"]) == 2
    assert len(boost_calls) == 0

    # Commit: dispatches clamped boost for First Floor, skips shadow-mode Loft
    res = await coordinator.async_commit_briefing(
        msgs,
        proposed_comfort_boost_actions=turn["comfort_boost_actions"],
        user_name="Doug",
        session_id="boost-sess-1",
    )
    await hass.async_block_till_done()

    assert res["comfort_boosts_committed"] == {"applied": 1, "skipped": 1}
    assert len(boost_calls) == 1
    assert boost_calls[0] == {
        "entity_id": "climate.first_floor_space",
        "feeling": "too_cold",
        "delta_f": 4.0,
        "duration_minutes": 180,
        "decay": True,
    }

    # Activity journal records a Call Butler entry with applied comfort_boost
    entries = coordinator.journal.get_entries(space_id="first_floor", limit=5)
    assert entries
    assert entries[0]["trigger"]["type"] == "call_butler"
    assert entries[0]["spaces"]["first_floor"]["comfort_boost"]["applied"] is True

    # Finalize pass also picks up comfort_boost_actions when none were pre-supplied
    boost_calls.clear()
    fin_res = await coordinator.async_commit_briefing(
        msgs,
        user_name="Doug",
        session_id="boost-sess-2",
    )
    await hass.async_block_till_done()
    assert fin_res["comfort_boosts_committed"] == {"applied": 1, "skipped": 1}
    assert len(boost_calls) == 1
