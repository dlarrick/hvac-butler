"""Unit tests for pure-Python prompt & context builders."""

from __future__ import annotations

from custom_components.hvac_butler.guardrails import GuardrailConfig
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    NightlyPlanContext,
    SpaceIntradayContext,
    SpaceNightlyContext,
    build_intraday_prompt,
    build_nightly_prompt,
    summarize_forecast,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock


def test_summarize_forecast_hourly_and_daily() -> None:
    hourly = [
        {
            "datetime": "2026-11-22T22:00:00-05:00",
            "temperature": 28.0,
            "wind_speed": 15.0,
            "condition": "clear-night",
        },
        {
            "datetime": "2026-11-23T02:00:00-05:00",
            "temperature": 22.0,
            "wind_speed": 18.0,
            "condition": "snowy",
        },
        {
            "datetime": "2026-11-23T08:00:00-05:00",
            "temperature": 26.0,
            "wind_speed": 12.0,
            "condition": "sunny",
        },
        {
            "datetime": "2026-11-23T13:00:00-05:00",
            "temperature": 36.0,
            "wind_speed": 8.0,
            "condition": "sunny",
        },
    ]
    summary = summarize_forecast(
        hourly,
        current_temp=31.0,
        current_condition="cloudy",
        current_wind_speed=10.0,
    )
    assert summary["current"]["temperature"] == 31.0
    assert summary["periods"]["overnight"]["temp_min"] == 22.0
    assert summary["periods"]["overnight"]["wind_max"] == 18.0
    assert summary["periods"]["midday"]["conditions"] == ["sunny"]


def test_build_nightly_prompt_with_and_without_day_notes() -> None:
    space = SpaceNightlyContext(
        space_id="living_room",
        name="Living Room Space",
        default_mode="occupied",
        current_temp=68.5,
        active_preset="Butler",
        occupied_tonight=[ScheduleBlock(1260, 1440, "heat_cool", 68.0, 74.0)],
        occupied_tomorrow=[ScheduleBlock(0, 1440, "heat_cool", 68.0, 74.0)],
        unoccupied_tonight=[ScheduleBlock(1260, 1440, "heat_cool", 58.0, 82.0)],
        unoccupied_tomorrow=[ScheduleBlock(0, 1440, "heat_cool", 58.0, 82.0)],
        space_notes="South-facing windows, woodstove",
    )
    ctx = NightlyPlanContext(
        timestamp_iso="2026-11-22T21:00:00-05:00",
        tonight_day="sunday",
        tomorrow_day="monday",
        is_weekend_tomorrow=False,
        weather_summary={"current": {"temperature": 30.0}},
        spaces=[space],
        location_context={
            "latitude": 42.4,
            "longitude": -71.1,
            "time_zone": "America/New_York",
        },
        house_notes="3-story Victorian",
    )
    prompt = build_nightly_prompt(ctx, GuardrailConfig())
    assert '"living_room"' in prompt
    assert '"location_climate"' in prompt
    assert '"America/New_York"' in prompt
    assert '"calendar_events"' not in prompt
    assert "3-story Victorian" in prompt
    assert "South-facing windows, woodstove" in prompt
    assert "`default_mode` selects each space's active baseline" in prompt
    assert (
        "inclusive envelope defined by the space's `occupied_schedule` and `unoccupied_schedule`"
        in prompt
    )

    # Calendar events slot activates cleanly when populated
    ctx.calendar_events = [
        {
            "day": "monday",
            "start": "2026-11-23 17:00",
            "end": "2026-11-23 22:00",
            "summary": "Guests arriving at 5 PM tomorrow",
        }
    ]
    prompt_with_notes = build_nightly_prompt(ctx, GuardrailConfig())
    assert '"calendar_events"' in prompt_with_notes
    assert "Guests arriving at 5 PM tomorrow" in prompt_with_notes


def test_build_intraday_prompt() -> None:
    space = SpaceIntradayContext(
        space_id="guest_room",
        name="Guest Room Space",
        default_mode="unoccupied",
        current_temp=60.5,
        active_preset="Butler",
        occupied_remaining=[ScheduleBlock(600, 1440, "heat_cool", 68.0, 74.0)],
        unoccupied_remaining=[ScheduleBlock(600, 1440, "heat_cool", 58.0, 82.0)],
        current_butler_remaining=[ScheduleBlock(600, 1440, "heat_cool", 58.0, 82.0)],
        space_notes="mmWave presence sensor is very accurate",
        presence_sensors={
            "binary_sensor.guest_occupancy": {
                "name": "Guest Occupancy",
                "device_class": "occupancy",
                "state": "on",
                "for_minutes": 4,
            }
        },
    )
    ctx = IntradayPlanContext(
        timestamp_iso="2026-11-23T10:00:00-05:00",
        current_day="monday",
        now_time="10:00:00",
        trigger_event={
            "type": "presence_change",
            "space_id": "guest_room",
            "sensor": "binary_sensor.guest_occupancy",
            "from": "off",
            "to": "on",
            "state": "on",
            "for_minutes": 3,
        },
        current_weather={"temperature": 35.0, "condition": "sunny"},
        spaces=[space],
        current_alarm_state="disarmed",
        recent_events=[
            {
                "timestamp": "2026-11-22T21:00:00-05:00",
                "kind": "plan",
                "trigger": {"type": "scheduled_plan", "label": "Plan"},
                "spaces": {"guest_room": {"changed": False, "summary": "Baseline."}},
            }
        ],
    )
    prompt = build_intraday_prompt(ctx, GuardrailConfig())
    assert "10:00:00" in prompt
    assert '"guest_room"' in prompt
    assert '"current_alarm_state":"disarmed"' in prompt
    assert '"for_minutes":4' in prompt
    assert '"recent_events"' in prompt
    assert "mmWave presence sensor is very accurate" in prompt
    assert "Respect the Plan's Intent" in prompt
    assert "Adapt When Reality Diverges (Following the Plan's Guidance)" in prompt
    assert "actual weather diverge meaningfully" in prompt
    assert "trigger_event" in prompt
    assert "max_ai_delta_f" in prompt
    assert "setback recovery" in prompt
    assert "overshoot" in prompt


def test_briefing_and_triage_prompts_use_plain_english_spaces() -> None:
    """Briefing and external calendar triage prompts use plain-English per-space guidance without numeric DSL."""
    from custom_components.hvac_butler.prompts import (
        build_briefing_prompt,
        build_calendar_triage_prompt,
    )

    brief = build_briefing_prompt(
        now_iso="2026-12-09T19:00:00-05:00",
        today_day="wednesday",
        spaces=[{"space_id": "loft", "name": "Loft"}],
        upcoming_events=[],
        messages=[{"role": "user", "content": "Movie Night in the Loft at 8pm"}],
    )
    assert "min_occupied" not in brief
    assert "min_unoccupied" not in brief
    assert '"spaces": {"<space_id>":' in brief

    triage = build_calendar_triage_prompt(
        now_iso="2026-12-09T19:00:00-05:00",
        today_day="wednesday",
        events_to_triage=[{"event_key": "k1", "summary": "Movie Night"}],
        spaces=[{"space_id": "loft", "name": "Loft"}],
        standing_notes=[],
        existing_butler_events=[],
    )
    assert "min_occupied" not in triage
    assert '"spaces": {"<space_id>":' in triage


def test_prompts_include_people_roster_guests_and_sensor_override_guidance() -> None:
    """Nightly, intraday, briefing, and triage prompts cover people presence, roster/guests, and sensor override."""
    from custom_components.hvac_butler.prompts import (
        build_briefing_prompt,
        build_calendar_triage_prompt,
        get_intraday_instruction_prose,
        get_nightly_instruction_prose,
    )

    nightly = get_nightly_instruction_prose(
        GuardrailConfig(), include_calendar_events=True
    )
    assert "expectations, not guarantees" in nightly
    assert "`people`" in nightly
    assert "household roster" in nightly
    assert "One person being away does not make the house unoccupied" in nightly

    intraday = get_intraday_instruction_prose(include_calendar_events=True)
    assert "expectations, not guarantees" in intraday
    assert "`people`" in intraday
    assert "trust the sensors" in intraday

    brief = build_briefing_prompt(
        now_iso="2026-12-09T19:00:00-05:00",
        today_day="wednesday",
        spaces=[{"space_id": "loft", "name": "Loft"}],
        upcoming_events=[],
        messages=[{"role": "user", "content": "Doug has a dentist appointment at 2pm"}],
    )
    assert '"people": {"<name>": "home" | "away"}' in brief
    assert '"people": {"<guest>": "home"}' in brief
    assert "standing household roster" in brief
    assert "overnight or multi-day guests, housesitters" in brief
    assert "spanning multiple days" in brief
    assert "`snowy-rainy`" in brief

    triage = build_calendar_triage_prompt(
        now_iso="2026-12-09T19:00:00-05:00",
        today_day="wednesday",
        events_to_triage=[{"event_key": "k1", "summary": "Dentist"}],
        spaces=[{"space_id": "loft", "name": "Loft"}],
        standing_notes=[],
        existing_butler_events=[],
    )
    assert '"people": {"<name>": "home" | "away"}' in triage
    assert 'people: {"<owner>": "away"}' in triage
    assert (
        "Do not assume an event on one person's calendar empties the whole house"
        in triage
    )
    assert "temporary visitors" in triage.lower()


def test_stage4_prompts_include_watch_capabilities_speaker_and_certainty() -> None:
    """Nightly, Intraday, and Call Butler share exported watch capabilities; speaker & certainty are wired."""
    from custom_components.hvac_butler.const import WatchTriggerKind
    from custom_components.hvac_butler.prompts import build_briefing_prompt

    nightly = build_nightly_prompt(
        NightlyPlanContext(
            timestamp_iso="2026-12-16T21:00:00-05:00",
            tonight_day="wednesday",
            tomorrow_day="thursday",
            is_weekend_tomorrow=False,
            weather_summary={
                "current": {"temperature": 32.0, "entity_id": "weather.home"}
            },
            spaces=[
                SpaceNightlyContext(
                    space_id="first_floor",
                    name="First Floor",
                    default_mode="occupied",
                    current_temp=68.0,
                    active_preset="Butler",
                    occupied_tonight=[
                        ScheduleBlock(1260, 1440, "heat_cool", 68.0, 74.0)
                    ],
                    occupied_tomorrow=[ScheduleBlock(0, 1440, "heat_cool", 68.0, 74.0)],
                    unoccupied_tonight=[],
                    unoccupied_tomorrow=[],
                )
            ],
        ),
        GuardrailConfig(),
    )
    assert '"watch"' in nightly
    assert '"recheck_at"' in nightly
    for kind in WatchTriggerKind:
        assert f"`{kind.value}`" in nightly

    intraday = build_intraday_prompt(
        IntradayPlanContext(
            timestamp_iso="2026-12-16T16:30:00-05:00",
            current_day="wednesday",
            now_time="16:30:00",
            trigger_event={"type": "watch_triggered", "reason": "recheck_at"},
            current_weather={"temperature": 38.0, "entity_id": "weather.home"},
            spaces=[
                SpaceIntradayContext(
                    space_id="first_floor",
                    name="First Floor",
                    default_mode="occupied",
                    current_temp=65.0,
                    active_preset="Butler",
                    occupied_remaining=[
                        ScheduleBlock(990, 1440, "heat_cool", 68.0, 74.0)
                    ],
                    unoccupied_remaining=[
                        ScheduleBlock(990, 1440, "heat_cool", 60.0, 80.0)
                    ],
                    current_butler_remaining=[
                        ScheduleBlock(990, 1440, "heat_cool", 60.0, 80.0)
                    ],
                    occupancy_certainty={
                        "occupied": 70,
                        "unoccupied": 85,
                        "contradiction": True,
                    },
                    previous_watch_warnings=["recheck_at was omitted; fell back"],
                )
            ],
        ),
        GuardrailConfig(),
    )
    assert '"watch"' in intraday
    assert '"occupancy_certainty"' in intraday
    assert '"previous_watch_warnings"' in intraday
    assert "suspected_occupied" not in intraday
    assert "suspected_unoccupied" not in intraday
    for kind in WatchTriggerKind:
        assert f"`{kind.value}`" in intraday

    brief = build_briefing_prompt(
        now_iso="2026-12-16T20:00:00-05:00",
        today_day="wednesday",
        spaces=[{"space_id": "first_floor", "name": "First Floor"}],
        upcoming_events=[],
        speaker="Doug",
        messages=[{"role": "user", "content": "When I arrive at the train station..."}],
    )
    assert '"speaker":"Doug"' in brief
    assert "search__search" in brief
    assert "homeassistant__render_template" in brief
    assert "history__get_history" in brief
    assert "Sensor Visibility Blind Spot" not in brief
    for kind in WatchTriggerKind:
        assert f"`{kind.value}`" in brief

    # Fix 4: Watch guidance enforces exceptions-only, multi-sensor hygiene, optional recheck_at, and baked calendar events
    from custom_components.hvac_butler.prompts import (
        get_intraday_instruction_prose,
        get_nightly_instruction_prose,
    )

    for prompt_txt in (nightly, intraday):
        assert "Exceptions Only" in prompt_txt
        assert "Optional Expiration (`recheck_at`)" in prompt_txt
        assert "Never** set `recheck_at` for future block transitions" in prompt_txt
        assert "all_of" in prompt_txt
        assert "for_minutes" in prompt_txt
    assert "all_of" in brief and "for_minutes" in brief and "recheck_at" in brief
    assert "do not wake you at start/end" in get_intraday_instruction_prose(
        include_calendar_events=True
    )
    assert "do not wake you at start/end" in get_nightly_instruction_prose(
        GuardrailConfig(), include_calendar_events=True
    )
    assert "baked into the active schedule at Nightly Plan" in brief


def test_degraded_space_temp_context_omitted_when_healthy_and_included_when_degraded() -> (
    None
):
    """Progressive enhancement: degraded temp & range appear ONLY when temp_sensor_degraded=True."""
    import json

    healthy_nightly = SpaceNightlyContext(
        space_id="living_room",
        name="Living Room",
        default_mode="occupied",
        current_temp=68.0,
        active_preset="Butler",
        occupied_tonight=[],
        occupied_tomorrow=[],
        unoccupied_tonight=[],
        unoccupied_tomorrow=[],
    )
    degraded_nightly = SpaceNightlyContext(
        space_id="guest_room",
        name="Guest Room",
        default_mode="unoccupied",
        current_temp=62.5,
        active_preset="Butler",
        occupied_tonight=[],
        occupied_tomorrow=[],
        unoccupied_tonight=[],
        unoccupied_tomorrow=[],
        temp_sensor_degraded=True,
        temp_confidence_range=[61.2, 67.1],
    )
    nightly_prompt = build_nightly_prompt(
        NightlyPlanContext(
            timestamp_iso="2026-12-20T21:00:00-05:00",
            tonight_day="sunday",
            tomorrow_day="monday",
            is_weekend_tomorrow=False,
            weather_summary={"status": "ok"},
            spaces=[healthy_nightly, degraded_nightly],
        ),
        GuardrailConfig(),
    )
    ctx_json = json.loads(nightly_prompt.rsplit("Context:\n", 1)[1])
    assert "temp_sensor_degraded" not in ctx_json["spaces"]["living_room"]
    assert "temp_confidence_range" not in ctx_json["spaces"]["living_room"]
    assert ctx_json["spaces"]["guest_room"]["temp_sensor_degraded"] is True
    assert ctx_json["spaces"]["guest_room"]["temp_confidence_range"] == [61.2, 67.1]
    assert "temp_sensor_degraded" in nightly_prompt

    intraday_prompt = build_intraday_prompt(
        IntradayPlanContext(
            timestamp_iso="2026-12-20T14:00:00-05:00",
            current_day="sunday",
            now_time="14:00:00",
            trigger_event={"type": "manual_intraday"},
            current_weather={"status": "ok"},
            spaces=[
                SpaceIntradayContext(
                    space_id="living_room",
                    name="Living Room",
                    default_mode="occupied",
                    current_temp=68.0,
                    active_preset="Butler",
                    occupied_remaining=[],
                    unoccupied_remaining=[],
                    current_butler_remaining=[],
                ),
                SpaceIntradayContext(
                    space_id="guest_room",
                    name="Guest Room",
                    default_mode="unoccupied",
                    current_temp=62.5,
                    active_preset="Butler",
                    occupied_remaining=[],
                    unoccupied_remaining=[],
                    current_butler_remaining=[],
                    temp_sensor_degraded=True,
                    temp_confidence_range=[61.2, 67.1],
                ),
            ],
        ),
        GuardrailConfig(),
    )
    intra_json = json.loads(intraday_prompt.rsplit("Context:\n", 1)[1])
    assert "temp_sensor_degraded" not in intra_json["spaces"]["living_room"]
    assert intra_json["spaces"]["guest_room"]["temp_sensor_degraded"] is True
    assert intra_json["spaces"]["guest_room"]["temp_confidence_range"] == [61.2, 67.1]


def test_summarize_forecast_converts_utc_timestamps_to_local_tz() -> None:
    """UTC weather forecast entries bucket into local wall-clock periods when local_tz is set."""
    from zoneinfo import ZoneInfo

    from custom_components.hvac_butler.store_utils import project_mapping

    ny_tz = ZoneInfo("America/New_York")
    # 13:00Z = 08:00 EST (morning); 18:00Z = 13:00 EST (midday); 03:00Z = 22:00 EST (overnight)
    utc_entries = [
        {
            "datetime": "2026-11-23T13:00:00+00:00",
            "temperature": 28.0,
            "condition": "cloudy",
        },
        {"datetime": "2026-11-23T18:00:00Z", "temperature": 41.0, "condition": "sunny"},
        {"datetime": "2026-11-24T03:00:00Z", "temperature": 24.0, "condition": "snowy"},
    ]
    summary = summarize_forecast(utc_entries, local_tz=ny_tz)
    assert summary["periods"]["morning"]["temp_min"] == 28.0
    assert summary["periods"]["midday"]["temp_max"] == 41.0
    assert summary["periods"]["overnight"]["conditions"] == ["snowy"]

    # GuardrailConfig.to_dict() and project_mapping produce clean JSON-safe dicts
    gd = GuardrailConfig().to_dict()
    assert gd["min_heat_temp"] == 50.0
    assert project_mapping(
        gd, {"lo": "min_heat_temp", "hi": ("max_heat_temp", 76.0)}
    ) == {
        "lo": 50.0,
        "hi": 76.0,
    }


def test_briefing_prompt_immediate_overrides_and_comfort_boost_validation() -> None:
    """Call Butler prompt covers timed overrides vs comfort_boost, and emission validator checks fields."""
    from custom_components.hvac_butler.ai_validation import validate_briefing_emission
    from custom_components.hvac_butler.prompts import build_briefing_prompt

    prompt = build_briefing_prompt(
        now_iso="2026-12-26T13:45:00-05:00",
        today_day="saturday",
        spaces=[
            {
                "space_id": "first_floor",
                "name": "First Floor",
                "default_mode": "occupied",
                "active_preset": "Butler",
                "comfort_boost_available": True,
            }
        ],
        upcoming_events=[],
        messages=[
            {"role": "user", "content": "Make the first floor warmer"},
        ],
    )
    assert '"comfort_boost_actions"' in prompt
    assert "comfort_boost_available" in prompt
    assert "shadow_mode: true" in prompt
    assert "cannot edit baseline `schedule.*` entities directly" in prompt
    assert "specific target temperature" in prompt
    assert "occupancy state" in prompt

    valid_spaces = {"first_floor", "loft"}
    assert (
        validate_briefing_emission(
            {
                "comfort_boost_actions": [
                    {
                        "space_id": "first_floor",
                        "feeling": "too_cold",
                        "delta_f": 2.0,
                        "duration_minutes": 60,
                    }
                ]
            },
            valid_spaces,
        )
        == []
    )

    errs = validate_briefing_emission(
        {
            "comfort_boost_actions": [
                {
                    "space_id": "unknown_room",
                    "feeling": "warmer",
                    "delta_f": "lots",
                    "duration_minutes": float("nan"),
                }
            ]
        },
        valid_spaces,
    )
    assert len(errs) == 4
    assert any("space_id" in e for e in errs)
    assert any("feeling" in e for e in errs)
    assert any("delta_f" in e for e in errs)
    assert any("duration_minutes" in e for e in errs)
