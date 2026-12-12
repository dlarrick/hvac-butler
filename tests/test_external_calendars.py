"""Tests for external calendar scanning, AI triage, sync/delete tracking, Q&A & urgent notifications."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util

from custom_components.hvac_butler.const import (
    BUTLER_CALENDAR_ENTITY_ID,
    CONF_AI_TASK_ENTITY,
    CONF_CALENDARS,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    MODE_UNOCCUPIED,
    ExternalEventState,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator


@pytest.mark.asyncio
async def test_external_calendar_scan_triage_sync_edit_and_delete(
    hass: HomeAssistant,
) -> None:
    """End-to-end test: triage import/ignore/ask, 0-AI time sync, AI re-eval on description edit, source & user deletes."""
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    tomorrow_start = (now + timedelta(days=1)).replace(hour=14, minute=0)
    tomorrow_end = tomorrow_start + timedelta(hours=1)
    dinner_start = (now + timedelta(days=1)).replace(hour=19, minute=0)
    dinner_end = dinner_start + timedelta(hours=2)
    far_start = (now + timedelta(days=5)).replace(hour=10, minute=0)
    far_end = far_start + timedelta(hours=1)

    hass.states.async_set(
        "calendar.family", "off", {"friendly_name": "Family Calendar"}
    )
    hass.states.async_set(
        "climate.home_office_space",
        "heat_cool",
        {
            "space_id": "home_office",
            "friendly_name": "Home Office Space",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
        },
    )

    # Mutable backing list returned by fake calendar.get_events
    source_events: list[dict[str, Any]] = [
        {
            "uid": "doc-1",
            "summary": "Dr. Smith Appointment",
            "description": "In-person clinic visit",
            "start": tomorrow_start.isoformat(),
            "end": tomorrow_end.isoformat(),
        },
        {
            "uid": "bill-1",
            "summary": "Pay Electric Bill",
            "description": "",
            "start": tomorrow_start.isoformat(),
            "end": tomorrow_end.isoformat(),
        },
        {
            "uid": "din-1",
            "summary": "Dinner at Mario's",
            "description": "Reservation for 4",
            "start": dinner_start.isoformat(),
            "end": dinner_end.isoformat(),
        },
        {
            "uid": "far-1",
            "summary": "Maui Trip",
            "description": "Flight out",
            "start": far_start.isoformat(),
            "end": far_end.isoformat(),
        },
    ]

    async def _fake_get_events(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        return {eid: {"events": list(source_events)}}

    hass.services.async_register(
        "calendar",
        "get_events",
        _fake_get_events,
        supports_response=SupportsResponse.ONLY,
    )

    ai_calls: list[dict[str, Any]] = []
    ai_responses: list[dict[str, Any]] = []

    async def _fake_ai_task(call: ServiceCall) -> dict[str, Any]:
        ai_calls.append(dict(call.data))
        return {"data": json.dumps(ai_responses.pop(0))}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai_task,
        supports_response=SupportsResponse.ONLY,
    )

    notifications: list[tuple[str, dict[str, Any]]] = []

    async def _fake_notif_create(call: ServiceCall) -> None:
        notifications.append(("create", dict(call.data)))

    async def _fake_notif_dismiss(call: ServiceCall) -> None:
        notifications.append(("dismiss", dict(call.data)))

    hass.services.async_register(
        "persistent_notification", "create", _fake_notif_create
    )
    hass.services.async_register(
        "persistent_notification", "dismiss", _fake_notif_dismiss
    )

    coordinator = HvacButlerCoordinator(
        hass,
        "ext_cal_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_CALENDARS: ["calendar.family", BUTLER_CALENDAR_ENTITY_ID],
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.home_office_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.office_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.office_unocc",
                    CONF_DEFAULT_MODE: MODE_UNOCCUPIED,
                    CONF_PRESENCE_SENSORS: [],
                }
            ],
        },
    )
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.external_calendars.async_load()
    await coordinator.external_calendars.async_set_dashboard_path("/lovelace/climate")

    # Butler's own calendar must be excluded from configured_calendars, and external
    # calendars must appear in Call Butler's live entity inventory.
    assert coordinator.configured_calendars == ["calendar.family"]
    _spaces_info, inv_entities = coordinator._build_briefing_inventory()
    cal_entries = [e for e in inv_entities if e["category"] == "calendar"]
    assert len(cal_entries) == 1
    assert cal_entries[0]["entity_id"] == "calendar.family"
    assert cal_entries[0]["name"] == "Family Calendar"

    doc_key = f"calendar.family::uid::doc-1::{tomorrow_start.isoformat()[:10]}"
    bill_key = f"calendar.family::uid::bill-1::{tomorrow_start.isoformat()[:10]}"
    din_key = f"calendar.family::uid::din-1::{dinner_start.isoformat()[:10]}"
    far_key = f"calendar.family::uid::far-1::{far_start.isoformat()[:10]}"

    # 1. Initial 7-day scan: 1 import, 1 ignore, 2 ask (1 urgent <48h, 1 far >48h)
    ai_responses.append(
        {
            "decisions": [
                {
                    "event_key": doc_key,
                    "decision": "import",
                    "summary": "Doctor Appointment (Away)",
                    "description": "In-person visit; Home Office unoccupied.",
                    "spaces": ["home_office"],
                    "playbook": None,
                },
                {"event_key": bill_key, "decision": "ignore"},
                {
                    "event_key": din_key,
                    "decision": "ask",
                    "question": "Will everyone be out for Dinner at Mario's, or will anyone stay home?",
                },
                {
                    "event_key": far_key,
                    "decision": "ask",
                    "question": "For Maui Trip, will you have a housesitter or pets at home?",
                },
            ]
        }
    )

    stats1 = await coordinator.async_scan_external_calendars(days=7)
    assert stats1["imported"] == 1
    assert stats1["ignored"] == 1
    assert stats1["asked"] == 2
    assert len(ai_calls) == 1
    assert len(coordinator.calendar_store.events) == 1
    imported_ev = coordinator.calendar_store.events[0]
    assert imported_ev.summary == "Doctor Appointment (Away)"
    assert imported_ev.source_calendar == "calendar.family"
    assert imported_ev.source_event_key == doc_key

    # Urgent notification MUST include ONLY the <48h Dinner question + dashboard deep link
    assert len(notifications) == 1
    assert notifications[0][0] == "create"
    msg = notifications[0][1]["message"]
    assert "Dinner at Mario's" in msg
    assert "Maui Trip" not in msg
    assert "/lovelace/climate?hvac_butler=questions" in msg

    # 2. Second scan with NO changes -> 0 AI calls!
    stats2 = await coordinator.async_scan_external_calendars(days=7)
    assert stats2["triaged"] == 0
    assert len(ai_calls) == 1

    # 3. Time-only update on Dr. Smith Appointment -> deterministic sync, 0 AI calls!
    new_doc_start = tomorrow_start + timedelta(hours=1)
    new_doc_end = tomorrow_end + timedelta(hours=1)
    source_events[0]["start"] = new_doc_start.isoformat()
    source_events[0]["end"] = new_doc_end.isoformat()
    stats3 = await coordinator.async_scan_external_calendars(days=7)
    assert stats3["time_updated"] == 1
    assert len(ai_calls) == 1
    assert coordinator.calendar_store.events[0].start_dt() == new_doc_start

    # 4. Description edit ("In-person" -> "Virtual telehealth") -> MUST re-invoke AI triage!
    source_events[0]["description"] = (
        "Changed to virtual telehealth visit from Home Office"
    )
    ai_responses.append(
        {
            "decisions": [
                {
                    "event_key": doc_key,
                    "decision": "import",
                    "summary": "Doctor Appointment (Virtual)",
                    "description": "Virtual visit; warm Home Office.",
                    "spaces": ["home_office"],
                    "playbook": None,
                }
            ]
        }
    )
    stats4 = await coordinator.async_scan_external_calendars(days=7)
    assert stats4["imported"] == 1
    assert len(ai_calls) == 2
    assert (
        coordinator.calendar_store.events[0].summary == "Doctor Appointment (Virtual)"
    )

    # 5. Resolve urgent Dinner question via Call Butler commit -> dismisses urgent notification!
    din_rec = coordinator.external_calendars.get_record(din_key)
    assert din_rec is not None and din_rec.question_id is not None
    notifications.clear()

    commit_res = await coordinator.async_commit_briefing(
        messages=[
            {"role": "user", "content": "Everyone is out for Dinner at Mario's."}
        ],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Dinner at Mario's (Away)",
                "description": "Whole household away.",
                "start": dinner_start.isoformat(),
                "end": dinner_end.isoformat(),
                "all_day": False,
                "spaces": [],
                "question_id": din_rec.question_id,
            }
        ],
        proposed_question_resolutions=[
            {"question_id": din_rec.question_id, "resolution": "imported"}
        ],
    )
    assert commit_res["questions_resolved"] == 1
    assert din_rec.state == ExternalEventState.IMPORTED.value
    assert din_rec.butler_event_uid is not None
    # No urgent (<48h) questions left (only Maui Trip 5 days out) -> notification dismissed!
    assert notifications[-1][0] == "dismiss"

    # 6. Source calendar deletes Dr. Smith Appointment -> linked Butler event auto-deleted (0 AI calls)!
    source_events.pop(0)
    stats6 = await coordinator.async_scan_external_calendars(days=7)
    assert stats6["deleted"] == 1
    assert len(ai_calls) == 2
    assert all(
        ev.source_event_key != doc_key for ev in coordinator.calendar_store.events
    )

    # 7. User manually deletes Dinner from Butler's calendar -> tracker flips to IGNORED, never re-imported!
    assert await coordinator.calendar_store.async_delete_event(din_rec.butler_event_uid)
    stats7 = await coordinator.async_scan_external_calendars(days=7)
    assert stats7["triaged"] == 0
    assert len(ai_calls) == 2
    assert (
        coordinator.external_calendars.get_record(din_key).state  # type: ignore[union-attr]
        == ExternalEventState.IGNORED.value
    )

    await coordinator.async_unload()


def test_translations_and_strings_remain_identical() -> None:
    """Invariant check: strings.json and translations/en.json must stay 100% identical."""
    base = Path("custom_components/hvac_butler")
    strings = (base / "strings.json").read_text(encoding="utf-8")
    en = (base / "translations" / "en.json").read_text(encoding="utf-8")
    assert strings == en
    assert '"calendars"' in strings


@pytest.mark.asyncio
async def test_own_calendar_excluded_dynamically_from_registry(
    hass: HomeAssistant,
) -> None:
    """Belt-and-suspenders: area-prefixed or renamed Butler calendar is excluded everywhere."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.hvac_butler.const import DOMAIN
    from custom_components.hvac_butler.external_calendars import (
        async_fetch_external_events,
        get_own_calendar_entity_ids,
    )

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "calendar",
        DOMAIN,
        "entry1_notes",
        suggested_object_id="basement_hvac_butler_notes",
    )

    own = get_own_calendar_entity_ids(hass)
    assert "calendar.basement_hvac_butler_notes" in own
    assert BUTLER_CALENDAR_ENTITY_ID in own

    coordinator = HvacButlerCoordinator(
        hass,
        "own_cal_exclude",
        {
            CONF_NAME: "Basement HVAC Butler",
            CONF_CALENDARS: [
                "calendar.family",
                "calendar.basement_hvac_butler_notes",
                BUTLER_CALENDAR_ENTITY_ID,
            ],
            CONF_SPACES: [],
        },
    )
    assert coordinator.configured_calendars == ["calendar.family"]

    called_eids: list[str] = []

    async def _fake_get_events(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        called_eids.append(eid)
        return {eid: {"events": []}}

    hass.services.async_register(
        "calendar",
        "get_events",
        _fake_get_events,
        supports_response=SupportsResponse.ONLY,
    )
    now = dt_util.now()
    await async_fetch_external_events(
        hass,
        ["calendar.family", "calendar.basement_hvac_butler_notes"],
        now,
        now + timedelta(days=2),
    )
    assert called_eids == ["calendar.family"]


@pytest.mark.asyncio
async def test_fifteen_day_lookahead_flags_weekly_and_biweekly_recurring_events(
    hass: HomeAssistant,
) -> None:
    """7-day scan fetches 15 days to flag weekly/biweekly repeats without triaging events >7d out."""
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    day1 = now + timedelta(days=1)
    day8 = now + timedelta(days=8)  # 7 days later (weekly repeat)
    day15 = now + timedelta(days=14)  # 13 days later (biweekly repeat within 15d)

    hass.states.async_set("calendar.work", "off", {"friendly_name": "Work Calendar"})

    async def _fake_get_events(call: ServiceCall) -> dict[str, Any]:
        return {
            "calendar.work": {
                "events": [
                    {
                        "uid": "weekly-sync",
                        "summary": "Wednesday Sync",
                        "start": day1.isoformat(),
                        "end": (day1 + timedelta(hours=1)).isoformat(),
                    },
                    {
                        "uid": "weekly-sync",
                        "summary": "Wednesday Sync",
                        "start": day8.isoformat(),
                        "end": (day8 + timedelta(hours=1)).isoformat(),
                    },
                    {
                        "uid": "biweekly-1on1",
                        "summary": "1:1 with Manager",
                        "start": (day1 + timedelta(hours=2)).isoformat(),
                        "end": (day1 + timedelta(hours=3)).isoformat(),
                    },
                    {
                        "uid": "biweekly-1on1",
                        "summary": "1:1 with Manager",
                        "start": day15.isoformat(),
                        "end": (day15 + timedelta(hours=1)).isoformat(),
                    },
                    {
                        "uid": "one-off",
                        "summary": "Dentist",
                        "start": (day1 + timedelta(hours=4)).isoformat(),
                        "end": (day1 + timedelta(hours=5)).isoformat(),
                    },
                ]
            }
        }

    hass.services.async_register(
        "calendar",
        "get_events",
        _fake_get_events,
        supports_response=SupportsResponse.ONLY,
    )

    triage_prompts: list[str] = []

    async def _fake_ai_task(call: ServiceCall) -> dict[str, Any]:
        triage_prompts.append(call.data["instructions"])
        return {"data": json.dumps({"decisions": []})}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai_task,
        supports_response=SupportsResponse.ONLY,
    )

    coordinator = HvacButlerCoordinator(
        hass,
        "recurrence_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_CALENDARS: ["calendar.work"],
            CONF_SPACES: [],
        },
    )
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.external_calendars.async_load()

    stats = await coordinator.async_scan_external_calendars(days=7)
    # Only the 3 events inside the 7-day window are fetched/triaged (not day8 or day15)
    assert stats["fetched"] == 3
    assert len(triage_prompts) == 1
    ctx_json = json.loads(triage_prompts[0].rsplit("\nContext:\n", 1)[1])
    by_summary = {e["summary"]: e for e in ctx_json["events_to_triage"]}
    assert set(by_summary.keys()) == {"Wednesday Sync", "1:1 with Manager", "Dentist"}
    assert by_summary["Wednesday Sync"].get("recurring") is True
    assert by_summary["1:1 with Manager"].get("recurring") is True
    assert "recurring" not in by_summary["Dentist"]

    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_recurring_rrule_event_reconciliation_sync_cancel_and_move(
    hass: HomeAssistant,
) -> None:
    """Source-linked rrule Butler events sync unchanged, cancelled (exdates), and moved occurrences with 0 AI calls."""
    from custom_components.hvac_butler.calendar_store import ButlerCalendarEvent

    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    occ1_start = (now + timedelta(days=2)).replace(hour=10, minute=0)
    occ1_end = occ1_start + timedelta(hours=2)

    hass.states.async_set(
        "calendar.partner", "off", {"friendly_name": "Partner Calendar"}
    )

    source_events: list[dict[str, Any]] = [
        {
            "summary": "Zhihui",
            "start": occ1_start.isoformat(),
            "end": occ1_end.isoformat(),
        }
    ]

    async def _fake_get_events(call: ServiceCall) -> dict[str, Any]:
        return {"calendar.partner": {"events": list(source_events)}}

    hass.services.async_register(
        "calendar",
        "get_events",
        _fake_get_events,
        supports_response=SupportsResponse.ONLY,
    )

    ai_calls = 0

    async def _fake_ai_task(call: ServiceCall) -> dict[str, Any]:
        nonlocal ai_calls
        ai_calls += 1
        return {"data": json.dumps({"decisions": []})}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai_task,
        supports_response=SupportsResponse.ONLY,
    )

    coordinator = HvacButlerCoordinator(
        hass,
        "rrule_sync_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_CALENDARS: ["calendar.partner"],
            CONF_SPACES: [],
        },
    )
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.external_calendars.async_load()

    # Seed a source-linked FREQ=WEEKLY Butler event (matching what Call Butler creates)
    series = ButlerCalendarEvent(
        uid="series_zhihui",
        summary="Zhihui (Away)",
        description="Off-site meeting; house unoccupied.",
        start=occ1_start.isoformat(),
        end=occ1_end.isoformat(),
        all_day=False,
        rrule="FREQ=WEEKLY",
        source_calendar="calendar.partner",
        source_summary="Zhihui",
    )
    coordinator.calendar_store._events.append(series)

    # 1. Unchanged occurrence in source calendar -> matches rrule cleanly (0 AI calls, no duplicate)
    stats1 = await coordinator.async_scan_external_calendars(days=7)
    assert ai_calls == 0
    assert stats1["triaged"] == 0
    assert len(coordinator.calendar_store.events) == 1
    assert series.exdates == []

    # 2. Single occurrence moved from 10:00-12:00 to 13:00-15:00 -> exdate + single override (0 AI calls)
    moved_start = occ1_start + timedelta(hours=3)
    moved_end = occ1_end + timedelta(hours=3)
    source_events[0]["start"] = moved_start.isoformat()
    source_events[0]["end"] = moved_end.isoformat()
    stats2 = await coordinator.async_scan_external_calendars(days=7)
    assert ai_calls == 0
    assert stats2["time_updated"] == 1
    assert occ1_start.date().isoformat() in series.exdates
    overrides = [
        e for e in coordinator.calendar_store.events if e.uid != "series_zhihui"
    ]
    assert len(overrides) == 1
    assert overrides[0].start_dt() == moved_start
    assert overrides[0].summary == "Zhihui (Away)"

    # 3. Reset exdates & remove occurrence from source calendar (cancelled) -> exdate added, series preserved (0 AI calls)
    series.exdates.clear()
    coordinator.calendar_store._events = [series]
    coordinator.external_calendars._records.clear()
    source_events.clear()
    stats3 = await coordinator.async_scan_external_calendars(days=7)
    assert ai_calls == 0
    assert stats3["deleted"] == 1
    assert occ1_start.date().isoformat() in series.exdates
    assert coordinator.calendar_store.get_event("series_zhihui") is not None

    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_recurring_external_calendar_series_ignore_rrule_import_dedup_and_question_linking(
    hass: HomeAssistant,
) -> None:
    """Verify recurring series auto-ignore, rrule import, sibling dedup, unlinked rrule auto-resolve, and delete-safe question linking."""
    from custom_components.hvac_butler.calendar_store import ButlerCalendarEvent

    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    day1 = (now + timedelta(days=1)).replace(hour=10, minute=0)
    day3 = (now + timedelta(days=3)).replace(hour=10, minute=0)
    day5 = (now + timedelta(days=5)).replace(hour=10, minute=0)

    hass.states.async_set("calendar.work", "off", {"friendly_name": "Work Calendar"})

    source_events: list[dict[str, Any]] = [
        # 2x/week recurring event with identical UID + content -> should deduplicate to 1 triage item!
        {
            "uid": "standup-uid",
            "summary": "Virtual Standup",
            "description": "Zoom call",
            "start": day1.isoformat(),
            "end": (day1 + timedelta(hours=1)).isoformat(),
        },
        {
            "uid": "standup-uid",
            "summary": "Virtual Standup",
            "description": "Zoom call",
            "start": day3.isoformat(),
            "end": (day3 + timedelta(hours=1)).isoformat(),
        },
        # Weekly in-person class imported with rrule directly during triage
        {
            "uid": "yoga-uid",
            "summary": "Yoga Class",
            "description": "At downtown studio",
            "start": (day1 + timedelta(hours=2)).isoformat(),
            "end": (day1 + timedelta(hours=3)).isoformat(),
        },
        {
            "uid": "yoga-uid",
            "summary": "Yoga Class",
            "description": "At downtown studio",
            "start": (day1 + timedelta(days=7, hours=2)).isoformat(),
            "end": (day1 + timedelta(days=7, hours=3)).isoformat(),
        },
    ]

    async def _fake_get_events(call: ServiceCall) -> dict[str, Any]:
        return {"calendar.work": {"events": list(source_events)}}

    hass.services.async_register(
        "calendar",
        "get_events",
        _fake_get_events,
        supports_response=SupportsResponse.ONLY,
    )

    triage_batches: list[list[dict[str, Any]]] = []
    ai_responses: list[dict[str, Any]] = []

    async def _fake_ai_task(call: ServiceCall) -> dict[str, Any]:
        ctx = json.loads(call.data["instructions"].rsplit("\nContext:\n", 1)[1])
        triage_batches.append(ctx["events_to_triage"])
        return {"data": json.dumps(ai_responses.pop(0))}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai_task,
        supports_response=SupportsResponse.ONLY,
    )

    coordinator = HvacButlerCoordinator(
        hass,
        "recurring_fixes_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_CALENDARS: ["calendar.work"],
            CONF_SPACES: [],
        },
    )
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.external_calendars.async_load()

    standup_key1 = f"calendar.work::uid::standup-uid::{day1.isoformat()[:10]}"
    yoga_key1 = f"calendar.work::uid::yoga-uid::{day1.isoformat()[:10]}"

    # 1. Initial scan: 2 occurrences of Virtual Standup collapse to 1 triage item; ignore Standup & import Yoga with rrule
    ai_responses.append(
        {
            "decisions": [
                {"event_key": standup_key1, "decision": "ignore"},
                {
                    "event_key": yoga_key1,
                    "decision": "import",
                    "summary": "Yoga (Away)",
                    "description": "Downtown studio",
                    "rrule": "FREQ=WEEKLY",
                    "spaces": {"*": {"min_unoccupied": 85}},
                },
            ]
        }
    )
    stats1 = await coordinator.async_scan_external_calendars(days=7)
    assert len(triage_batches) == 1
    assert {e["summary"] for e in triage_batches[0]} == {
        "Virtual Standup",
        "Yoga Class",
    }
    assert len(triage_batches[0]) == 2  # Sibling standup deduplicated!
    assert stats1["ignored"] == 1
    assert stats1["imported"] == 1

    yoga_ev = coordinator.calendar_store.events[0]
    assert yoga_ev.rrule == "FREQ=WEEKLY"
    assert yoga_ev.source_uid == "yoga-uid"
    assert yoga_ev.source_summary == "Yoga Class"
    assert yoga_ev.spaces == {}

    # 2. Next scan adds a new future occurrence of ignored Virtual Standup -> auto-ignored with 0 AI calls!
    source_events.append(
        {
            "uid": "standup-uid",
            "summary": "Virtual Standup",
            "description": "Zoom call",
            "start": day5.isoformat(),
            "end": (day5 + timedelta(hours=1)).isoformat(),
        }
    )
    stats2 = await coordinator.async_scan_external_calendars(days=7)
    assert stats2["triaged"] == 0
    assert len(triage_batches) == 1  # Still 0 new AI calls!
    day5_key = f"calendar.work::uid::standup-uid::{day5.isoformat()[:10]}"
    assert (
        coordinator.external_calendars.get_record(day5_key).state  # type: ignore[union-attr]
        == ExternalEventState.IGNORED.value
    )

    # 3. Call Butler commit with a DELETE before ADD still links question_id + stamps source_uid + resolves siblings
    stale_ev = ButlerCalendarEvent(
        uid="to_delete",
        summary="Old Note",
        description="Remove me",
        start=day1.isoformat(),
        end=(day1 + timedelta(hours=1)).isoformat(),
    )
    coordinator.calendar_store._events.append(stale_ev)

    # Seed two pending questions for the same recurring series
    from custom_components.hvac_butler.external_calendars import FetchedExternalEvent

    for idx, d_start in enumerate((day1, day3)):
        f_ev = FetchedExternalEvent(
            event_key=f"calendar.work::uid::club-uid::{d_start.isoformat()[:10]}",
            calendar_entity_id="calendar.work",
            calendar_name="Work Calendar",
            summary="Book Club",
            description="Evening meetup",
            location="",
            start=(d_start + timedelta(hours=6)).isoformat(),
            end=(d_start + timedelta(hours=8)).isoformat(),
            all_day=False,
            content_hash="abc123",
            source_uid="club-uid",
            recurring=True,
        )
        coordinator.external_calendars.upsert_record(
            f_ev,
            state=ExternalEventState.NEEDS_CLARIFICATION,
            question=f"Is Book Club in person ({idx})?",
            now=now,
        )

    pending_before = coordinator.external_calendars.get_pending_questions(now)
    assert len(pending_before) == 2
    first_qid = pending_before[0].question_id
    assert first_qid is not None

    commit_res = await coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Book Club is weekly away from home."}],
        proposed_actions=[
            {"action": "delete", "uid": "to_delete"},
            {
                "action": "add",
                "summary": "Book Club (Away)",
                "description": "Weekly meetup",
                "start": (day1 + timedelta(hours=6)).isoformat(),
                "end": (day1 + timedelta(hours=8)).isoformat(),
                "all_day": False,
                "rrule": "FREQ=WEEKLY",
                "spaces": {"*": {"min_unoccupied": 85}},
                "question_id": first_qid,
            },
        ],
        proposed_question_resolutions=[
            {"question_id": first_qid, "resolution": "imported"}
        ],
    )
    assert commit_res["questions_resolved"] == 1
    # Both sibling pending questions for club-uid were resolved!
    assert coordinator.external_calendars.get_pending_questions(now) == []
    club_ev = next(
        e for e in coordinator.calendar_store.events if e.summary == "Book Club (Away)"
    )
    assert club_ev.source_calendar == "calendar.work"
    assert club_ev.source_uid == "club-uid"
    assert club_ev.source_summary == "Book Club"

    # 4. Unlinked manual Butler rrule event auto-resolves a stale pending question with 0 AI calls
    #    and never adds exdates when absent from external calendars
    manual_start = (day3 + timedelta(hours=4)).replace(minute=0)
    manual_ev = ButlerCalendarEvent(
        uid="manual_rrule",
        summary="Piano Lesson",
        description="Home in living room",
        start=manual_start.isoformat(),
        end=(manual_start + timedelta(hours=1)).isoformat(),
        all_day=False,
        rrule="FREQ=WEEKLY",
        spaces={"living_room": {"min_occupied": 90}},
    )
    coordinator.calendar_store._events.append(manual_ev)
    source_events.append(
        {
            "uid": "piano-uid",
            "summary": "Piano Lesson",
            "description": "",
            "start": manual_start.isoformat(),
            "end": (manual_start + timedelta(hours=1)).isoformat(),
        }
    )
    piano_key = f"calendar.work::uid::piano-uid::{manual_start.isoformat()[:10]}"
    coordinator.external_calendars.upsert_record(
        FetchedExternalEvent(
            event_key=piano_key,
            calendar_entity_id="calendar.work",
            calendar_name="Work Calendar",
            summary="Piano Lesson",
            description="",
            location="",
            start=manual_start.isoformat(),
            end=(manual_start + timedelta(hours=1)).isoformat(),
            all_day=False,
            content_hash="piano123",
            source_uid="piano-uid",
            recurring=True,
        ),
        state=ExternalEventState.NEEDS_CLARIFICATION,
        question="Is Piano Lesson at home?",
        now=now,
    )
    stats4 = await coordinator.async_scan_external_calendars(days=7)
    assert stats4["triaged"] == 0
    assert len(triage_batches) == 1  # Still 0 new AI calls!
    assert coordinator.external_calendars.get_pending_questions(now) == []
    assert (
        coordinator.external_calendars.get_record(piano_key).state  # type: ignore[union-attr]
        == ExternalEventState.IMPORTED.value
    )
    assert manual_ev.exdates == []

    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_external_calendar_people_import_retriage_clear_and_rrule_override(
    hass: HomeAssistant,
) -> None:
    """Verify external calendar triage stores people, clears stale people on re-triage, and preserves people on rrule time overrides."""
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    day1 = (now + timedelta(days=1)).replace(hour=14, minute=0)
    day8 = day1 + timedelta(days=7)

    hass.states.async_set("calendar.doug", "off", {"friendly_name": "Doug"})

    source_events: list[dict[str, Any]] = [
        {
            "uid": "pt-uid",
            "summary": "Physical Therapy",
            "description": "Downtown clinic",
            "start": day1.isoformat(),
            "end": (day1 + timedelta(hours=1)).isoformat(),
        },
        {
            "uid": "pt-uid",
            "summary": "Physical Therapy",
            "description": "Downtown clinic",
            "start": day8.isoformat(),
            "end": (day8 + timedelta(hours=1)).isoformat(),
        },
    ]

    async def _fake_get_events(call: ServiceCall) -> dict[str, Any]:
        return {"calendar.doug": {"events": list(source_events)}}

    hass.services.async_register(
        "calendar",
        "get_events",
        _fake_get_events,
        supports_response=SupportsResponse.ONLY,
    )

    ai_responses: list[dict[str, Any]] = []

    async def _fake_ai_task(call: ServiceCall) -> dict[str, Any]:
        return {"data": json.dumps(ai_responses.pop(0))}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai_task,
        supports_response=SupportsResponse.ONLY,
    )

    coordinator = HvacButlerCoordinator(
        hass,
        "people_triage_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_CALENDARS: ["calendar.doug"],
            CONF_SPACES: [],
        },
    )
    await coordinator.calendar_store.async_load()
    await coordinator.notebook_store.async_load()
    await coordinator.external_calendars.async_load()

    pt_key1 = f"calendar.doug::uid::pt-uid::{day1.isoformat()[:10]}"

    try:
        # 1. Triage imports recurring personal away event with people={"doug": "away"} and empty spaces
        ai_responses.append(
            {
                "decisions": [
                    {
                        "event_key": pt_key1,
                        "decision": "import",
                        "summary": "Doug PT",
                        "description": "In-person clinic visit",
                        "rrule": "FREQ=WEEKLY",
                        "people": {"Doug": "away"},
                        "spaces": {},
                    }
                ]
            }
        )
        stats1 = await coordinator.async_scan_external_calendars(days=10)
        assert stats1["imported"] == 1
        pt_series = coordinator.calendar_store.events[0]
        assert pt_series.people == {"Doug": "away"}
        assert pt_series.spaces == {}

        # 2. Moving a subsequent occurrence (day8) creates an rrule_time_override that preserves people (0 AI calls)
        moved_start = day8 + timedelta(hours=2)
        source_events[1]["start"] = moved_start.isoformat()
        source_events[1]["end"] = (moved_start + timedelta(hours=1)).isoformat()

        stats2 = await coordinator.async_scan_external_calendars(days=10)
        assert stats2["triaged"] == 0
        assert stats2["time_updated"] == 1
        overrides = [e for e in coordinator.calendar_store.events if not e.rrule]
        assert len(overrides) == 1
        assert overrides[0].people == {"Doug": "away"}

        # 3. Editing content on the override event triggers full re-triage; omitting people clears stale people
        source_events[1]["description"] = "Changed to telehealth at home"
        ai_responses.append(
            {
                "decisions": [
                    {
                        "event_key": overrides[0].source_event_key,
                        "decision": "import",
                        "summary": "Doug Telehealth PT",
                        "description": "Home in office",
                        "spaces": {},
                    }
                ]
            }
        )
        stats3 = await coordinator.async_scan_external_calendars(days=10)
        assert stats3["imported"] == 1
        refreshed = coordinator.calendar_store.get_event(overrides[0].uid)
        assert refreshed is not None
        assert refreshed.people == {}
    finally:
        await coordinator.async_unload()
