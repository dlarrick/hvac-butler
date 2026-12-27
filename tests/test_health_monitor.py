"""Tests for proactive Home Assistant Repair Issue monitoring (HealthMonitor)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.hvac_butler.const import (
    CONF_ALARM_ENTITY,
    CONF_CALENDARS,
    CONF_CLIMATE_ENTITY,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    DOMAIN,
    HEALTH_ENTITIES_ISSUE_ID,
    HEALTH_MISSING_ENTITY_THRESHOLD,
    HEALTH_MISSING_SCHEDULE_THRESHOLD,
    HEALTH_MISSING_SCHEDULES_ISSUE_ID,
    HEALTH_STARTUP_GRACE,
    HEALTH_STUCK_EDIT_LOCK_ISSUE_ID,
    HEALTH_STUCK_LOCK_THRESHOLD,
    HEALTH_UNAVAILABLE_ENTITY_THRESHOLD,
)
from custom_components.hvac_butler.health_monitor import (
    HealthMonitor,
    extract_notebook_entity_ids,
)
from custom_components.hvac_butler.notebook_store import ButlerNote


def _make_note(name: str, text: str) -> ButlerNote:
    return ButlerNote(
        uid="n1",
        scope="house",
        name=name,
        text=text,
        updated_at="2026-12-26T00:00:00+00:00",
    )


def test_extract_notebook_entity_ids_filters_non_entities() -> None:
    """Only canonical HA domain.object_id tokens are extracted from Notebook notes."""
    notes = [
        _make_note(
            "Guest room sensor.guest_temp_2",
            "Watch binary_sensor.bed_occupied and person.alice; ignore 68.5°F, "
            "notes.md, example.com, and fake_domain.abc. Also check "
            "input_boolean.guest_mode and device_tracker.phone_1.",
        )
    ]
    assert extract_notebook_entity_ids(notes) == [
        "binary_sensor.bed_occupied",
        "device_tracker.phone_1",
        "input_boolean.guest_mode",
        "person.alice",
        "sensor.guest_temp_2",
    ]


@pytest.mark.asyncio
async def test_health_monitor_startup_grace_and_missing_entity(
    hass: HomeAssistant,
) -> None:
    """Missing configured or Notebook entities trigger after startup grace + 30m and auto-clear."""
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    now_ref = [t0]

    config = {
        CONF_ALARM_ENTITY: "alarm_control_panel.home",
        CONF_CALENDARS: ["calendar.family"],
        CONF_SPACES: [
            {
                CONF_CLIMATE_ENTITY: "climate.living_room_space",
                CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                CONF_UNOCCUPIED_SCHEDULE: "schedule.lr_unocc",
                CONF_PRESENCE_SENSORS: ["binary_sensor.lr_motion"],
            }
        ],
    }
    notes = [_make_note("Office", "Use binary_sensor.office_desk for workdays.")]

    # Healthy baseline for all except missing Notebook sensor
    hass.states.async_set("alarm_control_panel.home", "disarmed")
    hass.states.async_set("calendar.family", "off")
    hass.states.async_set("climate.living_room_space", "heat")
    hass.states.async_set("schedule.lr_occ", "on")
    hass.states.async_set("schedule.lr_unocc", "on")
    hass.states.async_set("binary_sensor.lr_motion", "off")

    monitor = HealthMonitor(
        hass,
        entry_id="entry_1",
        get_config=lambda: config,
        get_notebook_notes=lambda: notes,
        is_unloaded=lambda: False,
        utc_now_fn=lambda: now_ref[0],
    )

    # Inside startup grace window -> no tracking or issues
    now_ref[0] = t0 + HEALTH_STARTUP_GRACE - timedelta(minutes=1)
    monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None
    assert monitor.get_status()["tracked_entity_faults"] == {}

    # Past startup grace -> starts tracking missing entity, no issue yet
    t_start = t0 + HEALTH_STARTUP_GRACE
    now_ref[0] = t_start
    monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None
    assert "binary_sensor.office_desk" in monitor.get_status()["tracked_entity_faults"]

    # Still below 30m threshold
    now_ref[0] = t_start + HEALTH_MISSING_ENTITY_THRESHOLD - timedelta(minutes=1)
    monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None

    # Reaches 30m threshold -> Repair Issue raised
    now_ref[0] = t_start + HEALTH_MISSING_ENTITY_THRESHOLD
    status = monitor.check_health()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID)
    assert issue is not None
    assert HEALTH_ENTITIES_ISSUE_ID in status["raised_issues"]
    assert "binary_sensor.office_desk (missing/renamed)" in (
        issue.translation_placeholders or {}
    ).get("entities", "")

    # Removing the reference from Notebook auto-clears the Repair Issue immediately
    notes.clear()
    now_ref[0] += timedelta(minutes=5)
    status = monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None
    assert status["raised_issues"] == []


@pytest.mark.asyncio
async def test_health_monitor_persistent_unavailable_requires_6h(
    hass: HomeAssistant,
) -> None:
    """Unavailable sensors debounce for 6 hours before raising and auto-clear on recovery."""
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    now_ref = [t0]

    config = {
        CONF_SPACES: [
            {
                CONF_CLIMATE_ENTITY: "climate.living_room_space",
                CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                CONF_PRESENCE_SENSORS: ["binary_sensor.lr_motion"],
            }
        ],
    }
    hass.states.async_set("climate.living_room_space", "heat")
    hass.states.async_set("schedule.lr_occ", "on")
    hass.states.async_set("binary_sensor.lr_motion", "unavailable")

    monitor = HealthMonitor(
        hass,
        entry_id="entry_1",
        get_config=lambda: config,
        get_notebook_notes=list,
        is_unloaded=lambda: False,
        utc_now_fn=lambda: now_ref[0],
    )

    t_start = t0 + HEALTH_STARTUP_GRACE
    now_ref[0] = t_start
    monitor.check_health()

    # 30m and 5h59m should NOT trigger unavailable Repair Issue
    now_ref[0] = t_start + HEALTH_UNAVAILABLE_ENTITY_THRESHOLD - timedelta(minutes=1)
    monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None

    # 6h triggers Repair Issue
    now_ref[0] = t_start + HEALTH_UNAVAILABLE_ENTITY_THRESHOLD
    monitor.check_health()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID)
    assert issue is not None
    assert "binary_sensor.lr_motion (unavailable)" in (
        issue.translation_placeholders or {}
    ).get("entities", "")

    # Sensor returns -> issue auto-clears
    hass.states.async_set("binary_sensor.lr_motion", "off")
    now_ref[0] += timedelta(minutes=5)
    monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None


@pytest.mark.asyncio
async def test_health_monitor_missing_schedule_and_stuck_lock(
    hass: HomeAssistant,
) -> None:
    """Missing baseline schedules and stuck schedule_editing locks raise & auto-clear."""
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    now_ref = [t0]

    config = {
        CONF_SPACES: [
            {
                CONF_CLIMATE_ENTITY: "climate.living_room_space",
                CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                CONF_UNOCCUPIED_SCHEDULE: "schedule.lr_missing",
            }
        ],
    }
    hass.states.async_set(
        "climate.living_room_space", "heat", {"schedule_editing": True}
    )
    hass.states.async_set("schedule.lr_occ", "on")

    monitor = HealthMonitor(
        hass,
        entry_id="entry_1",
        get_config=lambda: config,
        get_notebook_notes=list,
        is_unloaded=lambda: False,
        utc_now_fn=lambda: now_ref[0],
    )

    t_start = t0 + HEALTH_STARTUP_GRACE
    now_ref[0] = t_start
    monitor.check_health()

    # Normal 5m edit lock does not trigger
    now_ref[0] = t_start + timedelta(minutes=10)
    monitor.check_health()
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_MISSING_SCHEDULES_ISSUE_ID)
        is None
    )
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_STUCK_EDIT_LOCK_ISSUE_ID)
        is None
    )

    # Past 30m -> both issues raise cleanly
    now_ref[0] = t_start + max(
        HEALTH_MISSING_SCHEDULE_THRESHOLD, HEALTH_STUCK_LOCK_THRESHOLD
    )
    status = monitor.check_health()
    sched_issue = ir.async_get(hass).async_get_issue(
        DOMAIN, HEALTH_MISSING_SCHEDULES_ISSUE_ID
    )
    lock_issue = ir.async_get(hass).async_get_issue(
        DOMAIN, HEALTH_STUCK_EDIT_LOCK_ISSUE_ID
    )
    assert sched_issue is not None
    assert lock_issue is not None
    assert "schedule.lr_missing" in (sched_issue.translation_placeholders or {}).get(
        "schedules", ""
    )
    assert "climate.living_room_space" in (
        lock_issue.translation_placeholders or {}
    ).get("entities", "")
    assert sorted(status["raised_issues"]) == sorted(
        [HEALTH_MISSING_SCHEDULES_ISSUE_ID, HEALTH_STUCK_EDIT_LOCK_ISSUE_ID]
    )

    # Resolve both -> both issues auto-clear
    hass.states.async_set("schedule.lr_missing", "on")
    hass.states.async_set(
        "climate.living_room_space", "heat", {"schedule_editing": False}
    )
    now_ref[0] += timedelta(minutes=5)
    status = monitor.check_health()
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_MISSING_SCHEDULES_ISSUE_ID)
        is None
    )
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_STUCK_EDIT_LOCK_ISSUE_ID)
        is None
    )
    assert status["raised_issues"] == []


@pytest.mark.asyncio
async def test_health_monitor_clears_persisted_stale_issue_after_restart(
    hass: HomeAssistant,
) -> None:
    """Persisted issues from before restart auto-clear on the first healthy check."""
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    now_ref = [t0]

    ir.async_create_issue(
        hass,
        DOMAIN,
        HEALTH_STUCK_EDIT_LOCK_ISSUE_ID,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=HEALTH_STUCK_EDIT_LOCK_ISSUE_ID,
        translation_placeholders={"entities": "climate.old", "minutes": "45"},
    )
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_STUCK_EDIT_LOCK_ISSUE_ID)
        is not None
    )

    hass.states.async_set("climate.lr", "heat", {"schedule_editing": False})
    hass.states.async_set("schedule.lr_occ", "on")
    monitor = HealthMonitor(
        hass,
        entry_id="entry_1",
        get_config=lambda: {
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.lr",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                }
            ]
        },
        get_notebook_notes=list,
        is_unloaded=lambda: False,
        utc_now_fn=lambda: now_ref[0],
    )

    now_ref[0] = t0 + HEALTH_STARTUP_GRACE
    monitor.check_health()
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_STUCK_EDIT_LOCK_ISSUE_ID)
        is None
    )


@pytest.mark.asyncio
async def test_health_monitor_skips_when_unloaded(hass: HomeAssistant) -> None:
    """Unloaded coordinator never creates Repair Issues."""
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    unloaded = [False]
    monitor = HealthMonitor(
        hass,
        entry_id="entry_1",
        get_config=lambda: {
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.missing",
                    CONF_OCCUPIED_SCHEDULE: "schedule.missing",
                }
            ]
        },
        get_notebook_notes=list,
        is_unloaded=lambda: unloaded[0],
        utc_now_fn=lambda: t0 + timedelta(hours=10),
    )
    unloaded[0] = True
    monitor.check_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_ENTITIES_ISSUE_ID) is None
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, HEALTH_MISSING_SCHEDULES_ISSUE_ID)
        is None
    )
