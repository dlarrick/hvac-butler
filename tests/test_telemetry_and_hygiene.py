"""Tests for Handle 1/2 prompt hygiene, Call Butler modes/tools, and rolling telemetry."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from custom_components.hvac_butler.almanac_store import HouseAlmanacStore
from custom_components.hvac_butler.butler_llm_api import ButlerLookupAPI
from custom_components.hvac_butler.const import BriefingMode
from custom_components.hvac_butler.guardrails import GuardrailConfig
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    SpaceIntradayContext,
    build_briefing_prompt,
    build_intraday_context_payload,
    build_intraday_prompt,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock
from custom_components.hvac_butler.telemetry import (
    ACTIVE_TELEMETRY_CONTEXT,
    ButlerTelemetryStore,
    extract_tool_targets,
    measure_prompt_sections,
)


def _sample_blocks() -> list[ScheduleBlock]:
    return [
        ScheduleBlock(
            start_min=600,
            end_min=1440,
            hvac_mode="heat_cool",
            heat_to=68.0,
            cool_to=74.0,
        )
    ]


def test_intraday_prefix_caching_and_matches_plan_diff_trimming() -> None:
    """Intraday instructions stay byte-identical across times and compress identical plans."""
    blocks = _sample_blocks()
    guardrails = GuardrailConfig()

    ctx1 = IntradayPlanContext(
        timestamp_iso="2026-12-24T10:00:00-05:00",
        current_day="thursday",
        now_time="10:00:00",
        trigger_event={"type": "watch_triggered", "space_id": "living_room"},
        current_weather={"temperature": 32.0, "status": "ok"},
        spaces=[
            SpaceIntradayContext(
                space_id="living_room",
                name="Living Room",
                default_mode="occupied",
                current_temp=68.0,
                active_preset="Butler",
                occupied_remaining=blocks,
                unoccupied_remaining=[],
                current_butler_remaining=blocks,
                planned_remaining=blocks,
            )
        ],
        house_notes="- Household: Doug & Alissa.",
        other_spaces_summary=[
            {
                "space_id": "upstairs",
                "name": "Upstairs",
                "current_temp": 66.0,
                "active_preset": "Butler",
                "occupied_certainty": 0,
                "unoccupied_certainty": 85,
            }
        ],
    )
    ctx2 = IntradayPlanContext(
        timestamp_iso="2026-12-24T14:30:00-05:00",
        current_day="thursday",
        now_time="14:30:00",
        trigger_event={"type": "watch_triggered", "space_id": "living_room"},
        current_weather={"temperature": 35.0, "status": "ok"},
        spaces=ctx1.spaces,
        house_notes=ctx1.house_notes,
    )

    p1 = build_intraday_prompt(ctx1, guardrails)
    p2 = build_intraday_prompt(ctx2, guardrails)
    # Entire instruction + schema + static JSON prefix ahead of `timestamp` matches byte-for-byte
    prefix1 = p1.split('"timestamp":')[0]
    prefix2 = p2.split('"timestamp":')[0]
    assert prefix1 == prefix2

    payload, matches_count = build_intraday_context_payload(ctx1, guardrails)
    assert matches_count == 1
    lr = payload["spaces"]["living_room"]
    assert lr["matches_plan"] is True
    assert "planned_schedule_remaining" not in lr
    assert payload["other_spaces_summary"][0]["space_id"] == "upstairs"

    # Keys in static prefix come before volatile keys
    keys = list(payload.keys())
    assert keys.index("guardrails") < keys.index("timestamp")
    assert keys.index("house_notes") < keys.index("timestamp")


def test_call_butler_questions_mode_is_lean_while_general_includes_almanac_index() -> (
    None
):
    """BriefingMode.QUESTIONS omits planner/watch prose & Almanac index; GENERAL includes them."""
    common = {
        "now_iso": "2026-12-24T12:00:00-05:00",
        "today_day": "thursday",
        "spaces": [{"space_id": "living_room", "name": "Living Room"}],
        "upcoming_events": [],
        "messages": [{"role": "user", "content": "That dentist appt is WFH."}],
        "standing_notes": [{"uid": "n1", "scope": "house", "text": "Doug & Alissa"}],
        "pending_calendar_questions": [
            {
                "question_id": "q1",
                "summary": "Dentist",
                "question": "Are you working from home?",
            }
        ],
        "almanac_index": [
            {"slug": "layout", "title": "House Layout", "summary": "3-story Victorian"}
        ],
        "due_advisor_checkins": [
            {"uid": "adv_1", "summary": "HVAC Advisor: Initial House Tour & Setup"}
        ],
    }
    gen_prompt = build_briefing_prompt(**common, mode=BriefingMode.GENERAL)
    q_prompt = build_briefing_prompt(**common, mode=BriefingMode.QUESTIONS)

    assert len(q_prompt) < len(gen_prompt) - 1500
    assert '"almanac_index"' in gen_prompt
    assert '"due_advisor_checkins"' in gen_prompt
    assert '"almanac_index"' not in q_prompt
    assert '"due_advisor_checkins"' not in q_prompt
    assert "get_almanac_entries(slugs)" in q_prompt


async def test_briefing_lookup_tools_and_telemetry_store(hass: HomeAssistant) -> None:
    """Call Butler exposes batchable get_almanac_entries & get_setup_help with telemetry tracking."""
    almanac = HouseAlmanacStore(hass)
    await almanac.async_load()
    await almanac.async_upsert_entry(
        slug="sensors",
        title="Sensor Quirks",
        summary="Sunroom probe excluded.",
        content="AEON MultiSensor 6 is in the unconditioned sunroom.",
    )
    telemetry = ButlerTelemetryStore(hass)
    await telemetry.async_load()

    api = ButlerLookupAPI(
        hass,
        include_history=True,
        almanac_store=almanac,
        on_tool_call=telemetry.record_tool_call,
    )
    ctx = llm.LLMContext(
        platform="hvac_butler",
        context=None,
        language="en",
        assistant=None,
        device_id=None,
    )
    inst = await api.async_get_api_instance(ctx)
    tools_by_name = {t.name: t for t in inst.tools}
    assert "get_almanac_entries" in tools_by_name
    assert "get_setup_help" in tools_by_name

    tok = ACTIVE_TELEMETRY_CONTEXT.set("call_butler:general")
    try:
        res = await tools_by_name["get_almanac_entries"].async_call(
            hass,
            llm.ToolInput(
                tool_name="get_almanac_entries",
                tool_args={"slugs": ["sensors", "missing"]},
            ),
            ctx,
        )
        help_res = await tools_by_name["get_setup_help"].async_call(
            hass,
            llm.ToolInput(tool_name="get_setup_help", tool_args={"topic": "mcp"}),
            ctx,
        )
    finally:
        ACTIVE_TELEMETRY_CONTEXT.reset(tok)

    assert isinstance(res, llm.ToolResult)
    assert isinstance(help_res, llm.ToolResult)
    assert len(res.data["entries"]) == 1
    assert res.data["entries"][0]["slug"] == "sensors"
    assert res.data["missing_slugs"] == ["missing"]
    assert help_res.data["steps"]

    await telemetry.async_record_run(
        "call_butler:general",
        section_chars=measure_prompt_sections(
            "Instructions\nContext:\n{}", {"house_notes": "abc"}
        ),
        changed=False,
        now_utc=datetime.now(UTC),
    )
    # Older deep-season run (45 days ago): visible in season_90d, outside 30-day window
    await telemetry.async_record_run(
        "nightly",
        section_chars=measure_prompt_sections(
            "Instructions\nContext:\n{}", {"house_notes": "abc"}
        ),
        changed=True,
        now_utc=datetime.now(UTC) - timedelta(days=45),
    )

    reloaded = ButlerTelemetryStore(hass)
    await reloaded.async_load()
    summary = reloaded.get_dual_window_summary()
    assert summary["window_days"] == 30
    assert "nightly" not in summary["by_context"]
    assert summary["season_90d"]["window_days"] == 90
    assert summary["season_90d"]["by_context"]["nightly"]["runs"] == 1
    assert summary["by_context"]["call_butler:general"]["runs"] == 1
    assert summary["by_context"]["call_butler:general"]["tool_calls"] == 2
    assert summary["tool_calls"]["get_almanac_entries"]["top_targets"]["sensors"] == 1
    assert summary["tool_calls"]["get_setup_help"]["count"] == 1
    assert extract_tool_targets(
        "homeassistant__render_template",
        {"template": "{{ states('sensor.sunroom_temp') }}"},
    ) == ["sensor.sunroom_temp"]
    # Verify summary is cleanly JSON-serializable for MCP snapshot / diagnostics
    assert json.dumps(summary)
