"""Unit tests for HvacButlerJournal persistence, pruning, versioning, and WebSocket API."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.hvac_butler.const import (
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_SPACES,
    DOMAIN,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.journal import (
    JOURNAL_EVENT_SCHEMA_VERSION,
    HvacButlerJournal,
)
from custom_components.hvac_butler.websocket_api import ws_get_journal, ws_run_plan


@pytest.mark.asyncio
async def test_journal_append_versioning_filtering_and_pruning(
    hass: HomeAssistant,
) -> None:
    """Journal stamps schema_version, filters by space, prunes expired/excess entries, and persists."""
    journal = HvacButlerJournal(hass, max_entries=3, retention_days=7)
    await journal.async_load()
    assert journal.entries == []

    now = dt_util.now()
    old_ts = (now - timedelta(days=10)).isoformat()
    recent_1 = (now - timedelta(hours=3)).isoformat()
    recent_2 = (now - timedelta(hours=2)).isoformat()
    recent_3 = (now - timedelta(hours=1)).isoformat()
    recent_4 = now.isoformat()

    # Expired entry should be pruned immediately
    await journal.async_append(
        {
            "timestamp": old_ts,
            "kind": "plan",
            "spaces": {"first_floor": {"changed": False, "summary": "Expired"}},
        }
    )
    assert journal.entries == []

    # Append 4 recent entries with max_entries=3 -> oldest recent is capped out
    rec1 = await journal.async_append(
        {
            "timestamp": recent_1,
            "kind": "plan",
            "spaces": {
                "first_floor": {"changed": False, "summary": "Plan 1"},
                "guest_bedroom": {"changed": False, "summary": "Plan 1"},
            },
        }
    )
    assert rec1["schema_version"] == JOURNAL_EVENT_SCHEMA_VERSION
    assert rec1["id"]

    await journal.async_append(
        {
            "timestamp": recent_2,
            "kind": "intraday",
            "spaces": {"guest_bedroom": {"changed": True, "summary": "Presence on"}},
        }
    )
    await journal.async_append(
        {
            "timestamp": recent_3,
            "kind": "intraday",
            "spaces": {"first_floor": {"changed": False, "summary": "No change"}},
        }
    )
    await journal.async_append(
        {
            "timestamp": recent_4,
            "kind": "plan",
            "spaces": {
                "first_floor": {"changed": True, "summary": "Plan 2"},
                "guest_bedroom": {"changed": False, "summary": "Plan 2"},
            },
        }
    )

    assert len(journal.entries) == 3
    # Newest first
    assert journal.entries[0]["timestamp"] == recent_4
    # Space filtering returns only entries touching that space
    guest_entries = journal.get_entries(space_id="guest_bedroom")
    assert len(guest_entries) == 2
    assert [e["timestamp"] for e in guest_entries] == [recent_4, recent_2]

    # Reload into a new journal instance to verify HA Store persistence
    reloaded = HvacButlerJournal(hass, max_entries=3, retention_days=7)
    await reloaded.async_load()
    assert len(reloaded.entries) == 3
    assert reloaded.entries[0]["schema_version"] == JOURNAL_EVENT_SCHEMA_VERSION
    assert reloaded.entries[0]["timestamp"] == recent_4


@pytest.mark.asyncio
async def test_websocket_journal_and_run_plan_handlers(hass: HomeAssistant) -> None:
    """WebSocket endpoints return status/spaces/journal entries and trigger manual plans."""
    hass.states.async_set(
        "climate.guest_bedroom_space",
        "heat_cool",
        {
            "friendly_name": "Guest Bedroom Space",
            "space_id": "guest_bedroom",
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
        },
    )

    coordinator = HvacButlerCoordinator(
        hass,
        "ws_test_entry",
        {
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.guest_bedroom_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.guest_occ",
                    CONF_DEFAULT_MODE: "unoccupied",
                }
            ]
        },
    )
    coordinator.status = "ok"
    coordinator.butler_schedules["guest_bedroom"] = "schedule.guest_bedroom_butler"
    await coordinator.journal.async_append(
        {
            "kind": "intraday",
            "status": "ok",
            "trigger": {"type": "presence_change", "label": "Presence"},
            "spaces": {
                "guest_bedroom": {
                    "name": "Guest Bedroom",
                    "changed": True,
                    "summary": "Occupied.",
                }
            },
        }
    )
    hass.data.setdefault(DOMAIN, {})["ws_test_entry"] = coordinator

    conn = MagicMock()
    ws_get_journal(
        hass,
        conn,
        {
            "id": 1,
            "type": f"{DOMAIN}/journal",
            "space_id": "guest_bedroom",
            "limit": 20,
        },
    )
    conn.send_result.assert_called_once()
    msg_id, payload = conn.send_result.call_args[0]
    assert msg_id == 1
    assert payload["status"] == "ok"
    assert len(payload["spaces"]) == 1
    assert payload["spaces"][0]["space_id"] == "guest_bedroom"
    assert payload["spaces"][0]["active_preset"] == "Butler"
    assert len(payload["entries"]) == 1
    assert payload["entries"][0]["trigger"]["label"] == "Presence"

    # Trigger manual run via ws_run_plan
    coordinator.async_run_nightly_plan = AsyncMock()
    conn_run = MagicMock()
    ws_run_plan(hass, conn_run, {"id": 2, "type": f"{DOMAIN}/run_plan"})
    await hass.async_block_till_done()
    conn_run.send_result.assert_called_once_with(
        2, {"started": True, "status": "planning"}
    )
    coordinator.async_run_nightly_plan.assert_awaited_once_with(manual=True)


@pytest.mark.asyncio
async def test_journal_keyframed_short_term_memory_and_cap_fallback(
    hass: HomeAssistant,
) -> None:
    """Short-term memory returns cross-space events back to latest Plan, filtering only if > cap."""
    journal = HvacButlerJournal(hass, max_entries=50, retention_days=7)
    await journal.async_load()

    now = dt_util.now()
    # Older plan before latest keyframe (must NOT be included)
    await journal.async_append(
        {
            "timestamp": (now - timedelta(hours=24)).isoformat(),
            "kind": "plan",
            "trigger": {"type": "scheduled_plan", "label": "Plan"},
            "spaces": {"first_floor": {"changed": False, "summary": "Yesterday plan"}},
        }
    )
    # Latest Plan keyframe
    await journal.async_append(
        {
            "timestamp": (now - timedelta(hours=6)).isoformat(),
            "kind": "plan",
            "trigger": {"type": "scheduled_plan", "label": "Plan"},
            "weather_snapshot": {
                "current": {"temperature": 32.0, "condition": "rainy"},
                "periods": {
                    "morning": {
                        "temp_min": 30.0,
                        "temp_max": 36.0,
                        "conditions": ["rainy"],
                    }
                },
            },
            "spaces": {
                "first_floor": {"changed": False, "summary": "Today plan"},
                "loft": {"changed": False, "summary": "Today plan"},
            },
        }
    )
    # 2 intraday events across different spaces
    await journal.async_append(
        {
            "timestamp": (now - timedelta(hours=2)).isoformat(),
            "kind": "intraday",
            "trigger": {"type": "presence_change", "label": "Presence"},
            "spaces": {"loft": {"changed": True, "summary": "Loft occupied"}},
        }
    )
    await journal.async_append(
        {
            "timestamp": (now - timedelta(hours=1)).isoformat(),
            "kind": "intraday",
            "trigger": {"type": "presence_change", "label": "Presence"},
            "spaces": {"first_floor": {"changed": True, "summary": "FF vacant"}},
        }
    )
    # Unchanged no-op intraday check MUST be excluded from recent_events (no echo chamber)
    await journal.async_append(
        {
            "timestamp": (now - timedelta(minutes=30)).isoformat(),
            "kind": "intraday",
            "trigger": {"type": "presence_change", "label": "Presence"},
            "spaces": {
                "first_floor": {"changed": False, "summary": "No change needed."}
            },
        }
    )

    # Under cap: includes cross-space events in chronological order starting at latest Plan
    mem = journal.get_recent_context_since_keyframe(
        target_space_ids=["first_floor"], max_entries=20
    )
    assert len(mem) == 3
    assert mem[0]["kind"] == "plan"
    assert mem[0]["weather_snapshot"]["periods"]["morning"]["conditions"] == ["rainy"]
    assert "current" not in mem[0]["weather_snapshot"]
    assert mem[0]["spaces"]["first_floor"]["summary"] == "Today plan"
    assert "loft" in mem[1]["spaces"]
    assert "weather_snapshot" not in mem[1]
    assert "first_floor" in mem[2]["spaces"]

    # Over cap (max_entries=2): falls back to filtering to target_space_ids + Plan keyframe
    mem_capped = journal.get_recent_context_since_keyframe(
        target_space_ids=["first_floor"], max_entries=2
    )
    assert len(mem_capped) == 2
    assert mem_capped[0]["kind"] == "plan"
    assert "first_floor" in mem_capped[1]["spaces"]
    assert "loft" not in mem_capped[1]["spaces"]


@pytest.mark.asyncio
async def test_journal_days_window_and_latest_plan(hass: HomeAssistant) -> None:
    """Verify time-windowed `days` query returns all entries in range and `get_latest_plan` finds older plans."""
    journal = HvacButlerJournal(hass, max_entries=500, retention_days=7)
    await journal.async_load()

    now = dt_util.now()
    # Plan from 3 days ago (outside a 2-day window, but still inside 7-day retention)
    await journal.async_append(
        {
            "timestamp": (now - timedelta(days=3)).isoformat(),
            "kind": "plan",
            "spaces": {"first_floor": {"changed": False, "summary": "3d ago plan"}},
        }
    )
    # 60 intraday checks within the last 12 hours (exceeds old 50-entry limit)
    for idx in range(60):
        await journal.async_append(
            {
                "timestamp": (now - timedelta(minutes=10 * idx)).isoformat(),
                "kind": "intraday",
                "spaces": {
                    "first_floor": {"changed": False, "summary": f"Check {idx}"}
                },
            }
        )

    two_day = journal.get_entries(days=2)
    assert len(two_day) == 60
    assert all(e["kind"] == "intraday" for e in two_day)

    latest_plan = journal.get_latest_plan(space_id="first_floor")
    assert latest_plan is not None
    assert latest_plan["spaces"]["first_floor"]["summary"] == "3d ago plan"


@pytest.mark.asyncio
async def test_ws_subscribe_allows_non_admin_and_pushes_updates(
    hass: HomeAssistant,
) -> None:
    """hvac_butler/subscribe lets non-admin users receive live updates across reloads and unsubscribes cleanly."""
    from homeassistant.const import CONF_NAME

    from custom_components.hvac_butler.const import ButlerStatus
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.websocket_api import ws_subscribe

    coordinator = HvacButlerCoordinator(hass, "ws_sub_test", {CONF_NAME: "HVAC Butler"})
    hass.data.setdefault(DOMAIN, {})["ws_sub_test"] = coordinator

    conn = MagicMock()
    conn.user = MagicMock(name="Lis", is_admin=False)
    conn.subscriptions = {}

    ws_subscribe(hass, conn, {"id": 42, "type": f"{DOMAIN}/subscribe"})
    conn.send_result.assert_called_once_with(42)
    assert 42 in conn.subscriptions

    coordinator.status = ButlerStatus.PLANNING
    coordinator._notify_entities()
    await hass.async_block_till_done()
    assert conn.send_message.call_count == 1
    sent_payload = conn.send_message.call_args[0][0]
    assert sent_payload["id"] == 42
    assert sent_payload["type"] == "event"
    assert sent_payload["event"]["status"] == ButlerStatus.PLANNING

    # Subscription survives a coordinator reload (new coordinator instance)
    reloaded = HvacButlerCoordinator(hass, "ws_sub_test", {CONF_NAME: "HVAC Butler"})
    hass.data[DOMAIN]["ws_sub_test"] = reloaded
    reloaded.status = ButlerStatus.OK
    reloaded._notify_entities()
    await hass.async_block_till_done()
    assert conn.send_message.call_count == 2
    assert conn.send_message.call_args[0][0]["event"]["status"] == ButlerStatus.OK

    # Unsubscribing stops further event pushes
    conn.subscriptions[42]()
    reloaded.status = ButlerStatus.REVISING
    reloaded._notify_entities()
    await hass.async_block_till_done()
    assert conn.send_message.call_count == 2


@pytest.mark.asyncio
async def test_journal_briefings_upsert_persistence_and_retention(
    hass: HomeAssistant,
) -> None:
    """Briefing conversation records upsert by session_id, persist across reloads, and prune expired records."""
    from custom_components.hvac_butler.const import BriefingSessionStatus

    journal = HvacButlerJournal(hass, max_briefings=5, retention_days=7)
    await journal.async_load()

    now = dt_util.now()
    # Expired briefing is pruned
    await journal.async_record_briefing(
        {
            "session_id": "old_sess",
            "timestamp": (now - timedelta(days=9)).isoformat(),
            "status": BriefingSessionStatus.COMMITTED.value,
            "user": "Lis",
            "messages": [{"role": "user", "content": "Old chat"}],
        }
    )
    assert journal.get_briefings() == []

    # Open session then committed update with same session_id upserts in place
    await journal.async_record_briefing(
        {
            "session_id": "sess_1",
            "timestamp": (now - timedelta(minutes=2)).isoformat(),
            "status": BriefingSessionStatus.OPEN.value,
            "user": "Lis",
            "messages": [
                {"role": "user", "content": "Loft occupied until 2:30pm"},
                {"role": "assistant", "content": "Got it."},
            ],
        }
    )
    assert len(journal.get_briefings()) == 1
    assert journal.get_briefings()[0]["status"] == BriefingSessionStatus.OPEN.value

    await journal.async_record_briefing(
        {
            "session_id": "sess_1",
            "timestamp": now.isoformat(),
            "status": BriefingSessionStatus.COMMITTED.value,
            "user": "Lis",
            "messages": [
                {"role": "user", "content": "Loft occupied until 2:30pm"},
                {"role": "assistant", "content": "Got it."},
            ],
            "committed": {"calendar": {"added": 1, "updated": 0, "deleted": 0}},
        }
    )
    assert len(journal.get_briefings()) == 1
    assert journal.get_briefings()[0]["status"] == BriefingSessionStatus.COMMITTED.value

    # Reload from HA storage preserves briefings
    reloaded = HvacButlerJournal(hass, max_briefings=5, retention_days=7)
    await reloaded.async_load()
    assert len(reloaded.get_briefings()) == 1
    assert reloaded.get_briefings()[0]["user"] == "Lis"
    assert reloaded.get_briefings()[0]["committed"]["calendar"]["added"] == 1
