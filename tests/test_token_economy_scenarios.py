"""End-to-end scenario tests for HVAC Butler Wake & Token-Economy Pass (#1-#5).

Covers:
- T1 / T1b: Dec 30 overnight quiet-period & morning warm-up replay (0 false lease wakes)
  plus real heating-failure wake verification after recovery grace or below setback floor.
- T2 / T2b / T2c: Dec 30 departure/arrival alarm-echo replay (0 zombie echoes after
  alarm_change), unrelated-space deferred wake preservation, and compound `all_of` alarm watch.
- T3a / T3b / T3c: Single-call live-aware Daily Replan preserving active live overrides,
  Bad Movie Night mid-event deletion (Dec 6 regression guard), and 21:00 armed_away visibility.
- T4: Context-driven entity mining across house/space notes, inactive vs active playbooks,
  in-window calendar events, curated_calendars exclusion, and missing/disabled exclusion.
- T5: Compact JSON, Call Butler general/questions trims, Calendar Triage compact spaces,
  Intraday prefix stability, Call Butler timestamp ordering, and retry telemetry tracking.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.hvac_butler.const import (
    BriefingMode,
    CrudAction,
    NotebookScope,
    RetryKind,
    TelemetryContext,
    TriggerType,
)
from custom_components.hvac_butler.guardrails import GuardrailConfig
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    SpaceIntradayContext,
    build_briefing_context_payload,
    build_briefing_prompt,
    build_intraday_prompt,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock
from custom_components.hvac_butler.telemetry import ButlerTelemetryStore
from tests.test_watch_scenarios import (
    MovieNightHouseHarness,
    _block,
    _est,
    _ff_quiet_nightly,
)

ALARM_EID = "alarm_control_panel.27_fuller_ter"


def _loft_quiet_nightly(start_time: str = "21:00:00") -> dict[str, Any]:
    return {
        "tonight_remaining": [_block(start_time, "24:00:00", 56.0, 80.0)],
        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
        "daily_plan_summary": "Unoccupied conservation baseline.",
        "watch": {
            "triggers": [{"certainty": "occupied", "above": 70}],
            "recheck_at": None,
            "watching_summary": "Watching for Loft occupancy.",
        },
    }


def _morning_ramp_day() -> list[dict[str, Any]]:
    """Realistic day with overnight setback (62F) stepping up to 66F at 04:30 and 68F at 07:30."""
    return [
        _block("00:00:00", "04:30:00", 62.0, 76.0),
        _block("04:30:00", "07:30:00", 66.0, 76.0),
        _block("07:30:00", "21:30:00", 68.0, 74.0),
        _block("21:30:00", "24:00:00", 62.0, 76.0),
    ]


# ---------------------------------------------------------------------------
# T1 & T1b: Overnight Quiet-Period & Morning Warm-Up Silent Lease Renewal (#1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t1_overnight_quiet_period_and_morning_ramp_zero_spurious_lease_wakes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Exact Dec 30 overnight replay: unwatched room sensor flips + planned morning warm-up
    setpoint step-ups must renew safety leases silently with ZERO LLM calls from 21:00 to 10:00.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 29, 20, 58, 0))
    await h.setup()

    def _nightly_ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        assert task == "hvac_butler_nightly_plan"
        return {
            "spaces": {
                "first_floor": {
                    "tonight_remaining": [
                        _block("21:00:00", "21:30:00", 68.0, 74.0),
                        _block("21:30:00", "24:00:00", 62.0, 76.0),
                    ],
                    "tomorrow": _morning_ramp_day(),
                    "daily_plan_summary": "Standard occupied overnight setback + 04:30/07:30 ramps.",
                    "watch": {
                        "triggers": [
                            {
                                "all_of": [
                                    {"entity": "person.doug_2", "not_state": "home"},
                                    {"entity": "person.lis_2", "not_state": "home"},
                                ]
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watching for both residents departing.",
                    },
                },
                "loft": {
                    "tonight_remaining": [_block("21:00:00", "24:00:00", 56.0, 80.0)],
                    "tomorrow": [
                        _block("00:00:00", "06:15:00", 56.0, 80.0),
                        _block("06:15:00", "09:15:00", 63.0, 74.0),
                        _block("09:15:00", "24:00:00", 56.0, 80.0),
                    ],
                    "daily_plan_summary": "Unoccupied overnight + 06:15 morning workout ramp.",
                    "watch": {
                        "triggers": [{"certainty": "occupied", "above": 70}],
                        "recheck_at": None,
                        "watching_summary": "Watching for loft occupancy.",
                    },
                },
            }
        }

    h.ai_handler = _nightly_ai

    # 21:00 Nightly Plan runs (1 LLM call)
    await h.advance_to(_est(2026, 12, 29, 21, 0, 0))
    assert len(h.ai_calls) == 1

    # Verify safety ceilings are NOT clipped to 21:30 boundary (full 4h DEFAULT_WATCH_TTL)
    ff_watch = h.coordinator.watch_manager.get_space_watch("first_floor")
    assert ff_watch is not None and ff_watch.is_safety_ceiling is True
    assert ff_watch.recheck_at_utc == dt_util.as_utc(_est(2026, 12, 30, 1, 0, 0))

    # 21:30: Residents go upstairs; unwatched first_floor room sensor flips on -> off
    await h.advance_to(_est(2026, 12, 29, 21, 30, 0))
    await h.set_state("binary_sensor.first_floor_heat_occupancy", STATE_OFF)
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            **dict(hass.states.get("climate.first_floor_space").attributes),
            "current_temperature": 62.5,
        },
    )

    # 01:00: First 4h safety lease expires; unwatched FF motion flickered -> MUST renew silently!
    await h.advance_to(_est(2026, 12, 30, 1, 5, 0))
    assert len(h.ai_calls) == 1

    # 04:30 -> 05:05: Planned 62F -> 66F morning warm-up step! Room is still 62.5F (3.5F below 66F,
    # within 90-min planned recovery grace). Second 4h safety lease expires at 05:00 -> silent renewal!
    await h.advance_to(_est(2026, 12, 30, 5, 5, 0))
    assert len(h.ai_calls) == 1

    # 06:15 -> 07:30 -> 09:05: Loft steps 56F->63F at 06:15 (still 58F) & FF warms to 66.5F by 07:30
    # then steps 66F->68F at 07:30. Third 4h safety lease expires at 09:00 -> silent renewal!
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            **dict(hass.states.get("climate.first_floor_space").attributes),
            "current_temperature": 67.0,
        },
    )
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {
            **dict(hass.states.get("climate.loft_space").attributes),
            "current_temperature": 58.0,
        },
    )
    await h.advance_to(_est(2026, 12, 30, 9, 5, 0))
    assert len(h.ai_calls) == 1

    # 10:00: Still 0 extra LLM calls across the entire 13-hour quiet overnight + morning ramp!
    await h.advance_to(_est(2026, 12, 30, 10, 0, 0))
    assert len(h.ai_calls) == 1
    await h.teardown()


@pytest.mark.asyncio
async def test_t1b_real_heating_failure_wakes_safety_lease_below_floor_and_after_grace(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Adversarial twin to T1: genuine heating failure (dropping below prior setback floor OR
    staying >=2F cold after the 90-minute planned recovery grace) MUST wake Intraday.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 29, 20, 58, 0))
    await h.setup()
    blocks = [
        ScheduleBlock(0, 270, "heat_cool", 62.0, 76.0),  # 00:00-04:30
        ScheduleBlock(270, 450, "heat_cool", 66.0, 76.0),  # 04:30-07:30
        ScheduleBlock(450, 1440, "heat_cool", 68.0, 74.0),  # 07:30-24:00
    ]

    # 04:45 (15m into 62->66 ramp): 62.5F is within recovery grace (0.0 error)
    t_grace = dt_util.as_utc(_est(2026, 12, 30, 4, 45, 0))
    assert h.coordinator._compute_indoor_temp_error(62.5, blocks, t_grace) == 0.0

    # 04:45: dropping to 59.0F (3.0F BELOW prior 62F floor!) registers -3.0F immediately -> wakes!
    assert h.coordinator._compute_indoor_temp_error(59.0, blocks, t_grace) == -3.0

    # 06:05 (95m into ramp, past 90m grace): still stuck at 62.5F registers -3.5F -> wakes!
    t_past_grace = dt_util.as_utc(_est(2026, 12, 30, 6, 5, 0))
    assert h.coordinator._compute_indoor_temp_error(62.5, blocks, t_past_grace) == -3.5

    await h.teardown()


# ---------------------------------------------------------------------------
# T2 / T2b / T2c: Departure/Arrival Alarm-Echo Replay & Superseding Guard (#2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t2_alarm_arm_and_disarm_zero_zombie_watch_echoes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Exact Dec 30 replay: even if spaces adversarially carry alarm triggers in their watches
    (and alarm_change takes >5s so WatchManager's coalesce fires mid-flight!), arming away at
    14:40 and disarming at 16:21 produce EXACTLY 1 alarm_change call each and 0 zombie echoes.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 30, 14, 30, 0))
    await h.setup()

    # Adversarially install watches on both spaces that ALSO watch the configured alarm entity
    for sid in ("first_floor", "loft"):
        h.coordinator.watch_manager.install_watch(
            sid,
            {
                "triggers": [{"entity": ALARM_EID, "state": "armed_away"}],
                "recheck_at": None,
                "watching_summary": "Adversarial redundant alarm watch.",
            },
        )

    alarm_started = asyncio.Event()
    release_alarm = asyncio.Event()

    async def _async_ai(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        trig_type = (ctx.get("trigger_event") or {}).get("type")
        if trig_type == TriggerType.ALARM_CHANGE.value and not release_alarm.is_set():
            alarm_started.set()
            await release_alarm.wait()
        alarm_now = (ctx.get("current_alarm") or {}).get("state")
        next_watch = (
            {
                "triggers": [{"entity": ALARM_EID, "not_state": "armed_away"}],
                "recheck_at": None,
                "watching_summary": "Waiting for return.",
            }
            if alarm_now == AlarmControlPanelState.ARMED_AWAY
            else {
                "triggers": [],
                "recheck_at": None,
                "watching_summary": "Normal home quiet hold.",
            }
        )
        return {
            "spaces": {
                sid: {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": f"Handled {trig_type} ({alarm_now}).",
                    "watch": next_watch,
                }
                for sid in ctx.get("spaces", {})
            }
        }

    h.async_ai_hook = _async_ai

    # 14:40:00: Flip alarm disarmed -> armed_away. alarm_change starts and holds _planning_lock.
    h.now = _est(2026, 12, 30, 14, 40, 0)
    freezer.move_to(h.now)
    hass.states.async_set(ALARM_EID, AlarmControlPanelState.ARMED_AWAY)
    await asyncio.wait_for(alarm_started.wait(), timeout=2.0)

    # 14:40:06: While alarm_change is still running, WatchManager's 5s coalesce fires on BOTH spaces!
    h.now = _est(2026, 12, 30, 14, 40, 6)
    freezer.move_to(h.now)
    async_fire_time_changed(hass, h.now)
    for _ in range(5):
        await asyncio.sleep(0)

    # Release alarm_change; advance past 15s AND past 5-minute cooldown (14:46:00)
    release_alarm.set()
    await hass.async_block_till_done()
    await h.advance_to(_est(2026, 12, 30, 14, 46, 0))

    # EXACTLY 1 Intraday call (alarm_change) — ZERO 15s or 5m zombie echoes!
    assert len(h.ai_calls) == 1
    assert h.ai_calls[0].context["trigger_event"]["type"] == TriggerType.ALARM_CHANGE

    # 16:21:00: Disarm alarm -> EXACTLY 1 more alarm_change call, ZERO echoes through 16:27!
    alarm_started.clear()
    release_alarm.clear()
    h.now = _est(2026, 12, 30, 16, 21, 0)
    freezer.move_to(h.now)
    hass.states.async_set(ALARM_EID, AlarmControlPanelState.DISARMED)
    await asyncio.wait_for(alarm_started.wait(), timeout=2.0)
    h.now = _est(2026, 12, 30, 16, 21, 6)
    freezer.move_to(h.now)
    async_fire_time_changed(hass, h.now)
    for _ in range(5):
        await asyncio.sleep(0)
    release_alarm.set()
    await hass.async_block_till_done()
    await h.advance_to(_est(2026, 12, 30, 16, 27, 0))

    assert len(h.ai_calls) == 2
    assert h.ai_calls[1].context["trigger_event"]["type"] == TriggerType.ALARM_CHANGE
    await h.teardown()


@pytest.mark.asyncio
async def test_t2b_unrelated_space_deferred_wake_preserved_and_t2c_all_of_alarm_watch_works(
    hass: HomeAssistant, freezer: Any
) -> None:
    """T2b: An unrelated space's deferred cooldown wake is NOT dropped when another space runs.
    T2c: Compound `all_of` combining alarm_entity == disarmed + sustained sensor still fires.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 30, 15, 0, 0))
    await h.setup()

    def _ok_intraday(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        return {
            "spaces": {
                sid: {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Handled.",
                    "watch": {
                        "triggers": [],
                        "recheck_at": None,
                        "watching_summary": "Quiet hold.",
                    },
                }
                for sid in ctx.get("spaces", {})
            }
        }

    h.ai_handler = _ok_intraday

    # Start with movie_light ON (occupied) -> compound all_of watches alarm disarmed + light OFF
    # (departure/non-arrival watch, so it respects the 5-minute intraday cooldown rather than bypassing)
    await h.set_state("light.movie_light", STATE_ON)
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [
                {
                    "all_of": [
                        {"entity": ALARM_EID, "state": "disarmed"},
                        {"entity": "light.movie_light", "state": "off"},
                    ]
                }
            ],
            "recheck_at": None,
            "watching_summary": "Compound alarm+light watch.",
        },
    )

    # Put loft inside intraday cooldown so light turning off defers by ~5m
    h.coordinator._last_intraday_by_space["loft"] = dt_util.as_utc(h.now)
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_by(seconds=6)
    assert len(h.ai_calls) == 0  # deferred due to cooldown

    # Meanwhile, an unrelated manual check runs ONLY for first_floor (loft watch untouched!)
    await h.coordinator.async_run_manual_intraday(space_id="first_floor")
    await hass.async_block_till_done()
    assert len(h.ai_calls) == 1
    assert list(h.ai_calls[0].context["spaces"].keys()) == ["first_floor"]

    # Advance past loft's 5m cooldown -> loft's deferred compound all_of wake MUST still fire!
    await h.advance_by(minutes=5, seconds=5)
    assert len(h.ai_calls) == 2
    assert list(h.ai_calls[1].context["spaces"].keys()) == ["loft"]
    assert h.ai_calls[1].context["trigger_event"]["type"] == TriggerType.WATCH_TRIGGERED
    await h.teardown()


# ---------------------------------------------------------------------------
# T3a / T3b / T3c: Single-Call Live-Aware Daily Replan & Bad Movie Night (#3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t3a_midday_replan_single_call_sees_diverged_live_override_and_trigger(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When Loft has an active live intraday override (differing from unoccupied baseline) and
    Call Butler adds an evening dinner event, Butler runs EXACTLY 1 Daily Planner call carrying
    `trigger_event` + `current_butler_schedule_remaining` ONLY for the diverged space.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 30, 13, 0, 0))
    await h.setup()

    # Loft is actively occupied unscheduled right now (68F override vs 56F unoccupied baseline)
    # while First Floor matches its normal occupied baseline (68F).
    h.collection.data["loft_butler"] = {
        "id": "loft_butler",
        "wednesday": [_block("00:00:00", "24:00:00", 68.0, 74.0)],
    }
    h.collection.data["first_floor_butler"] = {
        "id": "first_floor_butler",
        "wednesday": [_block("00:00:00", "24:00:00", 68.0, 74.0)],
    }

    def _plan_ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        assert task == "hvac_butler_nightly_plan"
        # Diverged space (loft) receives current_butler_schedule_remaining; non-diverged FF omits it
        assert "current_butler_schedule_remaining" in ctx["spaces"]["loft"]
        assert "current_butler_schedule_remaining" not in ctx["spaces"]["first_floor"]
        assert ctx["trigger_event"]["type"] == TriggerType.CALENDAR_EVENT.value
        assert ctx["trigger_event"]["summary"] == "Dinner Out"
        # Realistic agent preserves Loft's active occupied comfort block while setting back FF 18:00-21:00
        return {
            "spaces": {
                "first_floor": {
                    "tonight_remaining": [
                        _block("00:00:00", "18:00:00", 68.0, 74.0),
                        _block("18:00:00", "21:00:00", 62.0, 76.0),
                        _block("21:00:00", "24:00:00", 68.0, 74.0),
                    ],
                    "tomorrow": [_block("00:00:00", "24:00:00", 68.0, 74.0)],
                    "daily_plan_summary": "Added 18:00-21:00 Dinner Out setback.",
                    "watch": {
                        "triggers": [],
                        "recheck_at": None,
                        "watching_summary": "Quiet hold.",
                    },
                },
                "loft": {
                    "tonight_remaining": [
                        _block("00:00:00", "15:00:00", 68.0, 74.0),
                        _block("15:00:00", "24:00:00", 56.0, 80.0),
                    ],
                    "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                    "daily_plan_summary": "Preserved active Loft occupancy until 15:00.",
                    "watch": {
                        "triggers": [{"certainty": "unoccupied", "above": 70}],
                        "recheck_at": None,
                        "watching_summary": "Watching for Loft vacancy.",
                    },
                },
            }
        }

    h.ai_handler = _plan_ai
    await h.coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Dinner out tonight 6-9pm"}],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Dinner Out",
                "description": "Both out for dinner.",
                "start": "2026-12-30T18:00:00-05:00",
                "end": "2026-12-30T21:00:00-05:00",
                "all_day": False,
                "people": {"Doug": "away", "Lis": "away"},
            }
        ],
    )
    await hass.async_block_till_done()

    # EXACTLY 1 AI call (Daily Planner) — ZERO redundant follow-up Intraday call!
    assert len(h.ai_calls) == 1
    assert h.ai_calls[0].task_name == "hvac_butler_nightly_plan"
    assert h.loft_heat_at("13:30", day="wednesday") == 68.0
    ff_wed = h.collection.data["first_floor_butler"]["wednesday"]
    assert any(
        b["from"] == "18:00:00"
        and b["to"] == "21:00:00"
        and b["data"]["heat_to"] == 62.0
        for b in ff_wed
    )
    await h.teardown()


@pytest.mark.asyncio
async def test_t3b_bad_movie_night_deleted_mid_event_single_call_no_ghosting(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Dec 6 regression guard: deleting an active Bad Movie Night mid-event runs ONE
    Daily Planner call with deleted trigger + current_butler_remaining + empty calendar_events,
    dropping the event cleanly with zero stale-Plan ghosting on subsequent wakes.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 30, 17, 0, 0))
    await h.setup()

    # Add active Bad Movie Night (15:30-20:00) and bake it into Loft schedule
    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": CrudAction.ADD.value,
                "summary": "Bad Movie Night",
                "description": "Group movie night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-30T15:30:00-05:00",
                "end": "2026-12-30T20:00:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
            }
        ],
        now=h.now,
    )
    ev_uid = h.coordinator.calendar_store.events[0].uid
    h.collection.data["loft_butler"] = {
        "id": "loft_butler",
        "wednesday": [
            _block("00:00:00", "20:00:00", 68.0, 74.0),
            _block("20:00:00", "24:00:00", 56.0, 80.0),
        ],
    }

    def _delete_replan(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        assert task == "hvac_butler_nightly_plan"
        assert ctx["trigger_event"]["phase"] == "deleted"
        assert ctx["trigger_event"]["summary"] == "Bad Movie Night"
        assert "calendar_events" not in ctx
        assert "current_butler_schedule_remaining" in ctx["spaces"]["loft"]
        return {
            "spaces": {
                "first_floor": _ff_quiet_nightly("00:00:00"),
                "loft": _loft_quiet_nightly("00:00:00"),
            }
        }

    h.ai_handler = _delete_replan
    deleted = await h.coordinator.async_delete_calendar_event(ev_uid)
    assert deleted is True
    await hass.async_block_till_done()

    assert len(h.ai_calls) == 1
    assert h.ai_calls[0].task_name == "hvac_butler_nightly_plan"
    assert h.loft_heat_at("17:30", day="wednesday") == 56.0
    # Latest Plan keyframe in journal has clean 56F setback (no Bad Movie Night ghost!)
    latest_plan = h.coordinator.journal.get_latest_plan()
    assert latest_plan is not None
    assert (
        latest_plan["spaces"]["loft"]["after_blocks"]["wednesday"][0]["data"]["heat_to"]
        == 56.0
    )
    await h.teardown()


@pytest.mark.asyncio
async def test_t3c_nightly_2100_while_armed_away_sees_live_butler_schedule_and_alarm_context(
    hass: HomeAssistant, freezer: Any
) -> None:
    """At 21:00 while armed_away with setback active in schedule.first_floor_butler, Nightly
    receives current_butler_schedule_remaining + structured current_alarm `{entity_id, state, for_minutes}`.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 30, 20, 59, 0))
    await h.setup()
    hass.states.async_set(ALARM_EID, AlarmControlPanelState.ARMED_AWAY)
    h.collection.data["first_floor_butler"] = {
        "id": "first_floor_butler",
        "wednesday": [_block("00:00:00", "24:00:00", 60.0, 78.0)],
    }
    h.ai_handler = lambda task, ctx, retry_note: {
        "spaces": {
            "first_floor": _ff_quiet_nightly("21:00:00"),
            "loft": _loft_quiet_nightly("21:00:00"),
        }
    }

    await h.advance_to(_est(2026, 12, 30, 21, 0, 0))
    nightly = [c for c in h.ai_calls if c.task_name == "hvac_butler_nightly_plan"][-1]
    assert nightly.context["current_alarm"]["entity_id"] == ALARM_EID
    assert (
        nightly.context["current_alarm"]["state"] == AlarmControlPanelState.ARMED_AWAY
    )
    assert isinstance(nightly.context["current_alarm"]["for_minutes"], int)
    assert (
        "current_butler_schedule_remaining" in nightly.context["spaces"]["first_floor"]
    )
    await h.teardown()


# ---------------------------------------------------------------------------
# T4: Context-Driven Entity Mining Lifecycle (#4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t4_context_driven_entity_mining_scope_playbooks_and_calendars(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Verify referenced_entities auto-inlines ONLY active, valid, non-duplicate, non-calendar
    entities cited in active notes/playbooks/events, with curated_calendars listed separately.
    """
    h = MovieNightHouseHarness(
        hass,
        freezer,
        start_at=_est(2026, 12, 30, 14, 0, 0),
        external_calendars=["calendar.doug"],
    )
    await h.setup()
    h.ai_handler = lambda task, ctx, retry_note: {
        "spaces": {
            sid: {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "No change.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Quiet hold.",
                },
            }
            for sid in ctx.get("spaces", {})
        }
    }

    # Extra HA entities referenced across scopes (not in loft's presence_sensors)
    hass.states.async_set("binary_sensor.sunroom_open_awhile", STATE_ON)
    hass.states.async_set("light.reading_lamp", STATE_ON)
    hass.states.async_set("light.movie_sconce", STATE_ON)
    hass.states.async_set("sensor.guest_plug", "42.5")
    # Note: sensor.ghost_missing does NOT exist in HA

    await h.coordinator.notebook_store.async_apply_actions(
        [
            {
                "action": CrudAction.ADD.value,
                "scope": NotebookScope.HOUSE.value,
                "text": (
                    "Track person.doug_2 and binary_sensor.sunroom_open_awhile; "
                    "ignore bogus sensor.ghost_missing; Doug owns calendar.doug."
                ),
            },
            {
                "action": CrudAction.ADD.value,
                "scope": "first_floor",
                "text": "When light.reading_lamp is on, someone is reading on the first floor.",
            },
            {
                "action": CrudAction.ADD.value,
                "scope": NotebookScope.PLAYBOOK.value,
                "name": "Special Screening",
                "text": "Check light.movie_sconce during Special Screening.",
            },
        ]
    )

    # 1. Normal-day Loft wake: sees house entities, NOT first_floor lamp, NOT inactive playbook,
    # NOT curated calendar, NOT missing ghost, NOT loft's own presence sensors.
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    ctx_normal = h.ai_calls[-1].context
    refs_normal = ctx_normal.get("referenced_entities") or {}
    assert refs_normal["person.doug_2"]["state"] == "home"
    assert refs_normal["binary_sensor.sunroom_open_awhile"]["state"] == STATE_ON
    assert "light.reading_lamp" not in refs_normal  # untargeted space note
    assert "light.movie_sconce" not in refs_normal  # inactive playbook
    assert "calendar.doug" not in refs_normal  # curated calendar excluded
    assert "sensor.ghost_missing" not in refs_normal  # missing entity excluded
    assert (
        "binary_sensor.loft_heat_occupancy" not in refs_normal
    )  # already in presence_sensors
    assert ctx_normal.get("curated_calendars") == ["calendar.doug"]

    # 2. Add active Special Screening event citing sensor.guest_plug
    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": CrudAction.ADD.value,
                "summary": "Special Screening",
                "description": "Check sensor.guest_plug during screening.",
                "playbook": "Special Screening",
                "start": "2026-12-30T13:30:00-05:00",
                "end": "2026-12-30T16:00:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Special Screening playbook."},
            }
        ],
        now=h.now,
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    refs_movie = h.ai_calls[-1].context.get("referenced_entities") or {}
    assert refs_movie["light.movie_sconce"]["state"] == STATE_ON
    assert refs_movie["sensor.guest_plug"]["state"] == "42.5"

    # 3. Advance past 17:00 (past 45m recently_ended grace) -> playbook & event entities vanish again
    await h.advance_to(_est(2026, 12, 30, 17, 0, 0))
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    refs_after = h.ai_calls[-1].context.get("referenced_entities") or {}
    assert "light.movie_sconce" not in refs_after
    assert "sensor.guest_plug" not in refs_after
    await h.teardown()


# ---------------------------------------------------------------------------
# T5: Prompt Hygiene, Prefix Stability, Call Butler/Triage Trims & Retry Telemetry (#5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t5_prompt_trims_prefix_stability_and_retry_telemetry(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Verify compact JSON, trimmed Call Butler general/questions prompts, timestamp placement,
    Intraday prefix invariance, Calendar Triage compact spaces, and retry telemetry counters.
    """
    # 1. Call Butler general: compact runtime summary (<2k vs old 11.6k) & timestamp after static fields
    payload_gen = build_briefing_context_payload(
        now_iso="2026-12-30T20:00:00-05:00",
        today_day="wednesday",
        spaces=[{"space_id": "loft", "name": "Loft"}],
        upcoming_events=[{"uid": "e1", "summary": "Dinner"}],
        messages=[{"role": "user", "content": "Set loft to 68 until 9pm"}],
        standing_notes=[{"uid": "n1", "scope": "house", "text": "Roster"}],
        mode=BriefingMode.GENERAL,
    )
    keys_gen = list(payload_gen.keys())
    assert keys_gen.index("standing_notes") < keys_gen.index("current_timestamp")
    assert keys_gen.index("existing_calendar_events") < keys_gen.index(
        "current_timestamp"
    )
    assert keys_gen.index("current_timestamp") < keys_gen.index("conversation")

    prompt_gen = build_briefing_prompt(
        now_iso="2026-12-30T20:00:00-05:00",
        today_day="wednesday",
        spaces=[{"space_id": "loft", "name": "Loft"}],
        upcoming_events=[{"uid": "e1", "summary": "Dinner"}],
        messages=[{"role": "user", "content": "Set loft to 68 until 9pm"}],
        standing_notes=[{"uid": "n1", "scope": "house", "text": "Roster"}],
        mode=BriefingMode.GENERAL,
    )
    assert '\n  "' not in prompt_gen.split("\nContext:\n", 1)[1]  # compact JSON
    assert "How Your Runtime Agents Work (Summary):" in prompt_gen
    assert "Wakeup Skepticism" not in prompt_gen  # verbatim Intraday wall removed

    # 2. Call Butler questions: omits configured_entities & unrelated comfort_boost/almanac prose
    prompt_q = build_briefing_prompt(
        now_iso="2026-12-30T20:00:00-05:00",
        today_day="wednesday",
        spaces=[{"space_id": "loft", "name": "Loft"}],
        entities=[{"entity_id": ALARM_EID}],
        upcoming_events=[],
        pending_calendar_questions=[{"question_id": "q1", "summary": "Dentist"}],
        messages=[{"role": "user", "content": "Just Doug is going."}],
        mode=BriefingMode.QUESTIONS,
    )
    assert '"configured_entities"' not in prompt_q
    assert len(prompt_q) < len(prompt_gen)

    # 3. Intraday instruction prefix is byte-identical regardless of volatile calendar/playbook/space
    base_space = SpaceIntradayContext(
        space_id="loft",
        name="Loft",
        default_mode="unoccupied",
        current_temp=60.0,
        active_preset="Butler",
        occupied_remaining=[ScheduleBlock(600, 1440, "heat_cool", 68.0, 74.0)],
        unoccupied_remaining=[ScheduleBlock(600, 1440, "heat_cool", 56.0, 80.0)],
        current_butler_remaining=[ScheduleBlock(600, 1440, "heat_cool", 56.0, 80.0)],
    )
    p_a = build_intraday_prompt(
        IntradayPlanContext(
            timestamp_iso="2026-12-30T10:00:00-05:00",
            current_day="wednesday",
            now_time="10:00:00",
            trigger_event={"type": "watch_triggered"},
            current_weather={"temperature": 35.0},
            spaces=[base_space],
            any_space_supports_room_overrides=True,
        ),
        GuardrailConfig(),
    )
    p_b = build_intraday_prompt(
        IntradayPlanContext(
            timestamp_iso="2026-12-30T10:30:00-05:00",
            current_day="wednesday",
            now_time="10:30:00",
            trigger_event={"type": "watch_triggered"},
            current_weather={"temperature": 36.0},
            spaces=[base_space],
            calendar_events=[{"summary": "Dinner"}],
            reference_playbooks={"Movie Night": "Keep warm"},
            any_space_supports_room_overrides=True,
        ),
        GuardrailConfig(),
    )
    assert p_a.split("\nContext:\n", 1)[0] == p_b.split("\nContext:\n", 1)[0]

    # 4. Retry telemetry counters persist and summarize cleanly
    store = ButlerTelemetryStore(hass)
    now_u = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)
    store.record_retry(
        RetryKind.VALIDATION, context=TelemetryContext.NIGHTLY.value, now_utc=now_u
    )
    store.record_retry(
        RetryKind.PARSE, context=TelemetryContext.NIGHTLY.value, now_utc=now_u
    )
    await store.async_record_run(
        TelemetryContext.NIGHTLY.value,
        section_chars={"total": 12000, "instructions": 6000},
        changed=True,
        now_utc=now_u,
    )
    summary = store.get_dual_window_summary(now_utc=now_u)
    nightly_stats = summary["by_context"][TelemetryContext.NIGHTLY.value]
    assert nightly_stats["retries"] == 2
    assert nightly_stats["retry_breakdown"] == {"validation": 1, "parse": 1}

    # 5. Live coordinator retry tracking via _async_call_ai_task
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 30, 18, 0, 0))
    await h.setup()
    attempts = 0

    def _bad_then_good(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # Return an already-satisfied trigger so validation forces a retry
            return {
                "spaces": {
                    "loft": {
                        "schedule_updates": None,
                        "comfort_boost": None,
                        "intraday_explanation": "Bad watch.",
                        "watch": {
                            "triggers": [
                                {"entity": "light.movie_light", "state": "off"}
                            ],
                            "recheck_at": None,
                            "watching_summary": "Bad.",
                        },
                    }
                }
            }
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Fixed watch.",
                    "watch": {
                        "triggers": [{"entity": "light.movie_light", "state": "on"}],
                        "recheck_at": None,
                        "watching_summary": "Good.",
                    },
                }
            }
        }

    h.ai_handler = _bad_then_good
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert attempts == 2
    tel_sum = h.coordinator.telemetry.get_dual_window_summary()
    m_stats = tel_sum["by_context"]["intraday:manual_intraday"]
    assert m_stats["retries"] == 1
    assert m_stats["retry_breakdown"] == {"validation": 1}
    await h.teardown()
