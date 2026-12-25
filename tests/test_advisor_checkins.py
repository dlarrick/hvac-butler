"""Tests for calendar-backed Advisor check-ins, isolation, and one-shot notifications."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.hvac_butler.calendar import HvacButlerCalendarEntity
from custom_components.hvac_butler.calendar_store import ButlerCalendarStore
from custom_components.hvac_butler.const import (
    ADVISOR_CHECKIN_NOTIFICATION_ID,
    EventKind,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator


async def test_initial_checkin_seeded_once_and_never_reseeded_after_delete(
    hass: HomeAssistant,
) -> None:
    """Fresh install seeds one +3d advisor check-in; deleting it never re-seeds."""
    store = ButlerCalendarStore(hass)
    await store.async_load()
    now_local = dt_util.as_local(datetime(2026, 12, 24, 14, 0, tzinfo=UTC))

    seeded = await store.async_seed_initial_checkin_if_needed(
        now=now_local, has_fusion=True, almanac_empty=True
    )
    assert seeded is not None
    assert seeded.kind == EventKind.ADVISOR_CHECKIN.value
    assert seeded.advisor_topic == "butler_house_tour"
    assert seeded.start == "2026-12-27"
    assert "HVAC Fusion" in seeded.description

    # Delete it permanently
    assert await store.async_delete_event(seeded.uid) is True
    assert store.get_advisor_checkins() == []

    # Reload into a fresh store — must NOT re-seed
    reloaded = ButlerCalendarStore(hass)
    await reloaded.async_load()
    assert reloaded.initial_checkin_seeded is True
    assert (
        await reloaded.async_seed_initial_checkin_if_needed(
            now=now_local, has_fusion=True, almanac_empty=True
        )
        is None
    )
    assert reloaded.get_advisor_checkins() == []


async def test_advisor_checkin_isolated_from_planners_and_boundaries_but_visible_in_calendar(
    hass: HomeAssistant,
) -> None:
    """Advisor check-ins appear in HA CalendarEntity but never in planner events or HVAC boundaries."""
    coord = HvacButlerCoordinator(hass, "entry_adv", {"spaces": []})
    await coord.calendar_store.async_load()

    now_utc = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
    ev, created = await coord.calendar_store.async_upsert_advisor_checkin(
        summary="HVAC Advisor: Spring Check-In",
        description="Swap winter notebook rules to summer.",
        start=(now_utc + timedelta(hours=1)).isoformat(),
        end=(now_utc + timedelta(hours=2)).isoformat(),
        all_day=False,
        advisor_topic="butler_habit_and_tuneup_review",
        now=now_utc,
    )
    assert created is True
    assert ev.is_advisor_checkin is True

    # Planners & boundary timers see NOTHING (0 tokens, 0 wakes)
    assert (
        coord.calendar_store.get_events_in_range(
            now_utc - timedelta(days=1), now_utc + timedelta(days=2)
        )
        == []
    )
    assert coord.calendar_store.get_upcoming_events(now_utc, days=30) == []
    assert coord.calendar_store.get_future_boundaries(now_utc) == []

    # HA CalendarEntity DOES see it so homeowner can inspect & delete it
    class _FakeEntry:
        entry_id = "entry_adv"
        title = "HVAC Butler"

    cal_ent = HvacButlerCalendarEntity(coord, _FakeEntry())  # type: ignore[arg-type]
    ha_events = await cal_ent.async_get_events(
        hass, now_utc - timedelta(days=1), now_utc + timedelta(days=2)
    )
    assert len(ha_events) == 1
    assert ha_events[0].summary == "HVAC Advisor: Spring Check-In"
    assert "Advisor Check-In: butler_habit_and_tuneup_review" in (
        ha_events[0].description or ""
    )


async def test_due_checkin_one_shot_notification_and_auto_dismiss_on_delete(
    hass: HomeAssistant,
) -> None:
    """Due check-ins fire one-shot persistent_notification and dismiss cleanly when deleted."""
    created_calls: list[dict] = []
    dismiss_calls: list[dict] = []

    async def _on_create(call) -> None:
        created_calls.append(dict(call.data))

    async def _on_dismiss(call) -> None:
        dismiss_calls.append(dict(call.data))

    hass.services.async_register("persistent_notification", "create", _on_create)
    hass.services.async_register("persistent_notification", "dismiss", _on_dismiss)

    coord = HvacButlerCoordinator(hass, "entry_notif", {"spaces": []})
    await coord.calendar_store.async_load()
    coord.async_replan_and_reconcile = AsyncMock()  # type: ignore[method-assign]

    now_utc = datetime(2026, 12, 28, 14, 0, tzinfo=UTC)
    ev, _ = await coord.calendar_store.async_upsert_advisor_checkin(
        summary="HVAC Advisor: 30-Day Tune-Up",
        start="2026-12-27",
        all_day=True,
        advisor_topic="butler_habit_and_tuneup_review",
        now=now_utc,
    )

    # First check fires one-shot notification
    due = await coord.async_sync_advisor_checkin_notification(now_utc=now_utc)
    await hass.async_block_till_done()
    assert len(due) == 1
    assert len(created_calls) == 1
    assert created_calls[0]["notification_id"] == ADVISOR_CHECKIN_NOTIFICATION_ID

    # Second check does NOT re-fire (notified_at stamped)
    await coord.async_sync_advisor_checkin_notification(now_utc=now_utc)
    await hass.async_block_till_done()
    assert len(created_calls) == 1

    # Deleting via coordinator dismisses notification and does NOT trigger HVAC replan
    assert await coord.async_delete_calendar_event(ev.uid) is True
    await hass.async_block_till_done()
    assert len(dismiss_calls) == 1
    assert dismiss_calls[0]["notification_id"] == ADVISOR_CHECKIN_NOTIFICATION_ID
    coord.async_replan_and_reconcile.assert_not_called()
