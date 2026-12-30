"""Scenario-based TDD suite for HVAC Butler progressive-enhancement room overrides.

Covers:
 11. Zero-token guard (standalone / single-room / QUESTIONS mode) vs. compact multi-room / standby context
 12. Intraday `room_overrides` (`butler:*` & anonymous fire-and-forget), preset gating, per-space gating,
     AND hard invariant that neither Nightly nor routine Intraday / heuristic runs cancel overrides
 13. Single-source emission-time validation & clamping (required duration_minutes, zero override_id
     auto-generation, strict `butler:` prefix + non-empty suffix, empty valid_room_ids rejection)
 14. End-to-end Call Butler Living Room wind override, accurate journal headlines & Cookie Day isolation
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.ai_validation import (
    validate_briefing_emission,
    validate_intraday_room_overrides,
)
from custom_components.hvac_butler.const import (
    BUTLER_PRESET_NAME,
    CONF_AI_TASK_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    DAYS_OF_WEEK,
    DOMAIN,
    HVAC_FUSION_DOMAIN,
    MODE_OCCUPIED,
    BriefingMode,
    RoomOccupancyOverride,
    RoomOverrideAction,
    RoomSelector,
)
from custom_components.hvac_butler.guardrails import (
    GuardrailConfig,
    validate_room_override_action,
)
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    SpaceIntradayContext,
    build_briefing_prompt,
    build_intraday_context_payload,
    build_intraday_prompt,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock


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
    ws_owner = MagicMock()
    ws_owner.storage_collection = collection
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


def _multiroom_contributions() -> list[dict[str, Any]]:
    return [
        {
            "room_id": "living_room",
            "room_name": "Living Room",
            "temp_f": 64.0,
            "weight_pct": 12.0,
            "occupied_certainty": 0,
            "unoccupied_certainty": 100,
            "degraded": False,
            "is_standby": False,
            "standby_activated": False,
            "occupancy_override": None,
            "weight_override": None,
        },
        {
            "room_id": "kitchen",
            "room_name": "Kitchen",
            "temp_f": 70.0,
            "weight_pct": 88.0,
            "occupied_certainty": 100,
            "unoccupied_certainty": 0,
            "degraded": False,
            "is_standby": False,
            "standby_activated": False,
            "occupancy_override": None,
            "weight_override": None,
        },
        {
            "room_id": "master_bedroom",
            "room_name": "Master Bedroom",
            "temp_f": 62.5,
            "weight_pct": 0.0,
            "occupied_certainty": 100,
            "unoccupied_certainty": 0,
            "degraded": False,
            "is_standby": True,
            "standby_activated": False,
            "occupancy_override": None,
            "weight_override": None,
        },
    ]


async def _setup_butler_with_fusion(
    hass: HomeAssistant,
    *,
    preset_mode: str = BUTLER_PRESET_NAME,
    register_fusion_services: bool = True,
    multiroom: bool = True,
    include_second_single_room_space: bool = False,
    active_overrides: list[dict[str, Any]] | None = None,
    ai_responses: list[Any] | None = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]], list[str]]:
    """Spin up HvacButler integration with mocked hvac_fusion services & ai_task."""
    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    attrs: dict[str, Any] = {
        "friendly_name": "First Floor Space",
        "space_id": "first_floor",
        "current_temperature": 67.5,
        "preset_mode": preset_mode,
        "preset_modes": ["Manual", "Baseline", BUTLER_PRESET_NAME],
        "hvac_modes": ["heat_cool", "heat", "cool", "off"],
        "schedule_editing": False,
    }
    if multiroom:
        attrs["temp_sensor_contributions"] = _multiroom_contributions()
        attrs["room_overrides"] = list(active_overrides or [])
    else:
        attrs["temp_sensor_contributions"] = [_multiroom_contributions()[0]]
        attrs["room_overrides"] = []

    hass.states.async_set("climate.first_floor_space", "heat_cool", attrs)
    spaces_conf = [
        {
            CONF_CLIMATE_ENTITY: "climate.first_floor_space",
            CONF_OCCUPIED_SCHEDULE: "schedule.ff_occupied",
            CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unoccupied",
            CONF_DEFAULT_MODE: MODE_OCCUPIED,
        }
    ]
    if include_second_single_room_space:
        hass.states.async_set(
            "climate.office_space",
            "heat_cool",
            {
                "friendly_name": "Office Space",
                "space_id": "office",
                "current_temperature": 68.0,
                "preset_mode": preset_mode,
                "preset_modes": ["Manual", BUTLER_PRESET_NAME],
                "hvac_modes": ["heat_cool", "heat", "cool", "off"],
                "temp_sensor_contributions": [
                    {
                        "room_id": "office_main",
                        "room_name": "Office",
                        "temp_f": 68.0,
                        "weight_pct": 100.0,
                        "occupied_certainty": 0,
                        "unoccupied_certainty": 0,
                        "is_standby": False,
                    }
                ],
                "room_overrides": [],
            },
        )
        spaces_conf.append(
            {
                CONF_CLIMATE_ENTITY: "climate.office_space",
                CONF_OCCUPIED_SCHEDULE: "schedule.office_occupied",
                CONF_DEFAULT_MODE: MODE_OCCUPIED,
            }
        )

    hass.states.async_set(
        "weather.home", "cloudy", {"temperature": 25.0, "wind_speed": 22.0}
    )

    occ_week = _baseline_week(68.0, 74.0)
    unocc_week = _baseline_week(60.0, 82.0)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.ff_unoccupied":
            return {eid: unocc_week}
        return {eid: occ_week}

    async def _handle_get_forecasts(call: ServiceCall) -> dict[str, Any]:
        return {
            "weather.home": {
                "forecast": [
                    {
                        "datetime": "2026-12-28T22:00:00-05:00",
                        "temperature": 22.0,
                        "wind_speed": 20.0,
                        "condition": "windy",
                    }
                ]
            }
        }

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

    fusion_calls: list[tuple[str, dict[str, Any]]] = []
    if register_fusion_services:
        for svc_name in (
            "comfort_boost",
            "set_room_override",
            "clear_room_override",
            "register_space_preset",
            "unregister_space_preset",
        ):

            async def _record_fusion(call: ServiceCall, _name: str = svc_name) -> None:
                fusion_calls.append((_name, dict(call.data)))

            hass.services.async_register(HVAC_FUSION_DOMAIN, svc_name, _record_fusion)

    captured_prompts: list[str] = []
    response_queue = list(ai_responses or [])

    async def _handle_ai_task(call: ServiceCall) -> dict[str, Any]:
        captured_prompts.append(str(call.data.get("instructions") or ""))
        if not response_queue:
            raise RuntimeError("No mocked AI response remaining")
        nxt = response_queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return {"data": json.dumps(nxt)}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _handle_ai_task,
        supports_response=SupportsResponse.ONLY,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.mock",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_SPACES: spaces_conf,
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    return coordinator, fusion_calls, captured_prompts


# ---------------------------------------------------------------------------
# Scenario 11: Compact Multi-Room / Standby Context & Zero-Token Guard
# ---------------------------------------------------------------------------


def test_scenario_11_compact_room_context_and_zero_token_guard() -> None:
    """Standalone/single-room/QUESTIONS prompts emit zero room_override tokens; multi-room spaces emit compact roster."""
    block = ScheduleBlock(0, 1440, "heat_cool", 68.0, 74.0)
    guardrails = GuardrailConfig()

    # 1. Standalone / single-room Intraday -> zero extra keys or prompt prose (and never rapid_recovery)
    sp_single = SpaceIntradayContext(
        space_id="office",
        name="Office",
        default_mode=MODE_OCCUPIED,
        current_temp=68.0,
        active_preset=BUTLER_PRESET_NAME,
        occupied_remaining=[block],
        unoccupied_remaining=[],
        current_butler_remaining=[block],
    )
    ctx_single = IntradayPlanContext(
        timestamp_iso="2026-12-28T20:00:00-05:00",
        current_day="monday",
        now_time="20:00:00",
        trigger_event={"type": "manual_intraday"},
        current_weather={"temperature": 25.0},
        spaces=[sp_single],
    )
    payload_single, _ = build_intraday_context_payload(ctx_single, guardrails)
    assert "rooms" not in payload_single["spaces"]["office"]
    assert "active_room_overrides" not in payload_single["spaces"]["office"]
    prompt_single = build_intraday_prompt(
        ctx_single, guardrails, prebuilt_payload=payload_single
    )
    assert "room_overrides" not in prompt_single
    assert "rapid_recovery" not in prompt_single

    # 2. Multi-room Intraday -> compact room roster + active_room_overrides + room_overrides instructions (no rapid_recovery)
    sp_multi = SpaceIntradayContext(
        space_id="first_floor",
        name="First Floor",
        default_mode=MODE_OCCUPIED,
        current_temp=67.5,
        active_preset=BUTLER_PRESET_NAME,
        occupied_remaining=[block],
        unoccupied_remaining=[],
        current_butler_remaining=[block],
        rooms=[
            {
                "room_id": "living_room",
                "name": "Living Room",
                "temp_f": 64.0,
                "weight_pct": 12.0,
                "occ": 0,
                "unocc": 100,
            },
            {
                "room_id": "master_bedroom",
                "name": "Master Bedroom",
                "temp_f": 62.5,
                "weight_pct": 0.0,
                "occ": 100,
                "unocc": 0,
                "standby": True,
            },
        ],
        active_room_overrides=[
            {
                "override_id": "cookie_day",
                "rooms": ["kitchen"],
                "weight": 0.0,
                "remaining_minutes": 180,
            }
        ],
        room_overrides_available=True,
    )
    ctx_multi = IntradayPlanContext(
        timestamp_iso="2026-12-28T20:00:00-05:00",
        current_day="monday",
        now_time="20:00:00",
        trigger_event={"type": "manual_intraday"},
        current_weather={"temperature": 25.0},
        spaces=[sp_multi],
    )
    payload_multi, _ = build_intraday_context_payload(ctx_multi, guardrails)
    assert len(payload_multi["spaces"]["first_floor"]["rooms"]) == 2
    assert (
        payload_multi["spaces"]["first_floor"]["active_room_overrides"][0][
            "override_id"
        ]
        == "cookie_day"
    )
    prompt_multi = build_intraday_prompt(
        ctx_multi, guardrails, prebuilt_payload=payload_multi
    )
    assert "room_overrides" in prompt_multi
    assert "rapid_recovery" not in prompt_multi
    assert "non-standby" in prompt_multi.lower()

    # 3. Call Butler zero-token guard: standalone/single-room & QUESTIONS mode emit ZERO room_override_actions
    brief_standalone = build_briefing_prompt(
        now_iso="2026-12-28T20:00:00-05:00",
        today_day="monday",
        spaces=[
            {"space_id": "office", "name": "Office", "comfort_boost_available": False}
        ],
        upcoming_events=[],
        messages=[{"role": "user", "content": "Hi"}],
    )
    assert "room_override_actions" not in brief_standalone

    brief_questions = build_briefing_prompt(
        now_iso="2026-12-28T20:00:00-05:00",
        today_day="monday",
        spaces=[
            {
                "space_id": "first_floor",
                "name": "First Floor",
                "room_overrides_available": True,
                "rooms": [{"room_id": "living_room"}],
            }
        ],
        upcoming_events=[],
        messages=[{"role": "user", "content": "Ignore that event"}],
        mode=BriefingMode.QUESTIONS,
    )
    assert "room_override_actions" not in brief_questions

    # 4. Call Butler with room_overrides_available (even False in shadow mode) includes authority & shadow-mode mention
    brief_shadow = build_briefing_prompt(
        now_iso="2026-12-28T20:00:00-05:00",
        today_day="monday",
        spaces=[
            {
                "space_id": "first_floor",
                "name": "First Floor",
                "room_overrides_available": False,
                "shadow_mode": True,
                "rooms": [{"room_id": "living_room"}],
            }
        ],
        upcoming_events=[],
        messages=[{"role": "user", "content": "Focus on living room"}],
    )
    assert "room_override_actions" in brief_shadow


# ---------------------------------------------------------------------------
# Scenario 12: Intraday Room Overrides, Per-Space Gate & Non-Cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario_12_intraday_room_overrides_and_non_cancellation_invariant(
    hass: HomeAssistant,
) -> None:
    """Nightly & routine Intraday/heuristic runs NEVER cancel overrides; explicit actions dispatch safely."""
    existing_overrides = [
        {
            "override_id": "cookie_day",
            "rooms": ["kitchen"],
            "weight": 0.0,
            "remaining_minutes": 240,
        },
        {
            "override_id": "butler:reading",
            "rooms": ["living_room"],
            "occupancy": "occupied",
            "remaining_minutes": 90,
        },
    ]
    nightly_ai = {
        "spaces": {
            "first_floor": {
                "tonight_remaining": [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "hvac_mode": "heat_cool",
                        "heat_to": 68.0,
                        "cool_to": 74.0,
                    }
                ],
                "tomorrow": [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "hvac_mode": "heat_cool",
                        "heat_to": 68.0,
                        "cool_to": 74.0,
                    }
                ],
                "daily_plan_summary": "Kept baseline.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            },
            "office": {
                "tonight_remaining": [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "hvac_mode": "heat_cool",
                        "heat_to": 68.0,
                        "cool_to": 74.0,
                    }
                ],
                "tomorrow": [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "hvac_mode": "heat_cool",
                        "heat_to": 68.0,
                        "cool_to": 74.0,
                    }
                ],
                "daily_plan_summary": "Kept baseline.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            },
        }
    }
    intraday_noop_ai = {
        "spaces": {
            "first_floor": {
                "schedule_updates": None,
                "comfort_boost": None,
                "room_overrides": [],
                "intraday_explanation": "No change needed.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            },
            "office": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "No change needed.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            },
        }
    }
    intraday_action_ai = {
        "spaces": {
            "first_floor": {
                "schedule_updates": None,
                "comfort_boost": None,
                "room_overrides": [
                    {
                        "action": "set",
                        "override_id": "butler:windy_lr",
                        "rooms": ["living_room"],
                        "occupancy": "occupied",
                        "duration_minutes": 120,
                        "reason": "Windy living room",
                    },
                    {
                        "action": "set",
                        "rooms": ["coldest"],  # Fire-and-forget: NO override_id!
                        "weight": 2.0,
                        "duration_minutes": 60,
                    },
                    {
                        "action": "clear",
                        "override_id": "butler:reading",
                    },
                ],
                "intraday_explanation": "Prioritized living room.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Monitoring.",
                },
            },
            "office": {
                "schedule_updates": None,
                "comfort_boost": None,
                # Office is single-room (room_overrides_available=False) -> must NOT dispatch!
                "intraday_explanation": "Quiet.",
                "watch": {
                    "triggers": [],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            },
        }
    }

    coordinator, fusion_calls, _prompts = await _setup_butler_with_fusion(
        hass,
        preset_mode=BUTLER_PRESET_NAME,
        include_second_single_room_space=True,
        active_overrides=existing_overrides,
        ai_responses=[
            nightly_ai,
            intraday_noop_ai,
            RuntimeError("LLM 503 outage"),
            intraday_action_ai,
            intraday_action_ai,  # shadow mode check
        ],
    )
    fusion_calls.clear()

    # 1. Nightly (daily) planning MUST NOT cancel any overrides!
    await coordinator.async_run_nightly_plan(manual=True)
    assert not any(
        svc in ("clear_room_override", "set_room_override") for svc, _ in fusion_calls
    )

    # 2. Routine Intraday check MUST NOT implicitly cancel any overrides!
    await coordinator.async_run_intraday_revision(
        trigger_event={"type": "manual_intraday"}, bypass_cooldown=True
    )
    assert not any(
        svc in ("clear_room_override", "set_room_override") for svc, _ in fusion_calls
    )

    # 3. Heuristic fallback during AI outage MUST NOT cancel any overrides!
    with patch("custom_components.hvac_butler.coordinator.AI_RETRY_DELAYS_SECONDS", ()):
        await coordinator.async_run_intraday_revision(
            trigger_event={"type": "manual_intraday"}, bypass_cooldown=True
        )
    assert not any(
        svc in ("clear_room_override", "set_room_override") for svc, _ in fusion_calls
    )

    # 4. Explicit Intraday overrides dispatch named (replace=True), anonymous (NO override_id!), & isolated clear
    await coordinator.async_run_intraday_revision(
        trigger_event={"type": "manual_intraday"}, bypass_cooldown=True
    )
    set_calls = [data for svc, data in fusion_calls if svc == "set_room_override"]
    assert len(set_calls) == 2
    named_call = next(c for c in set_calls if c.get("override_id") == "butler:windy_lr")
    assert named_call["rooms"] == ["living_room"]
    assert named_call["occupancy"] == "occupied"
    assert named_call["replace"] is True

    anon_call = next(c for c in set_calls if "override_id" not in c)
    assert anon_call["rooms"] == ["coldest"]
    assert anon_call["weight"] == 2.0
    assert anon_call["duration_minutes"] == 60
    assert "replace" not in anon_call

    clear_calls = [data for svc, data in fusion_calls if svc == "clear_room_override"]
    assert len(clear_calls) == 1
    assert clear_calls[0] == {
        "entity_id": "climate.first_floor_space",
        "override_id": "butler:reading",
    }

    latest = coordinator.journal.entries[0]
    assert latest["spaces"]["first_floor"]["changed"] is True
    assert len(latest["spaces"]["first_floor"]["room_overrides"]) == 3

    # 5. Shadow mode (preset != "Butler") skips dispatch cleanly
    fusion_calls.clear()
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "friendly_name": "First Floor Space",
            "space_id": "first_floor",
            "current_temperature": 67.5,
            "preset_mode": "Baseline",
            "preset_modes": ["Manual", "Baseline", BUTLER_PRESET_NAME],
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "temp_sensor_contributions": _multiroom_contributions(),
            "room_overrides": existing_overrides,
        },
    )
    await coordinator.async_run_intraday_revision(
        trigger_event={"type": "manual_intraday"}, bypass_cooldown=True
    )
    assert not any(
        svc in ("set_room_override", "clear_room_override") for svc, _ in fusion_calls
    )


# ---------------------------------------------------------------------------
# Scenario 13: Single-Source Emission Validation & Strict Rules
# ---------------------------------------------------------------------------


def test_scenario_13_emission_validation_and_guardrail_clamping() -> None:
    """Required duration_minutes, zero override_id auto-generation, strict `butler:` prefix & empty valid_rooms."""
    valid_rooms = {"living_room", "kitchen", "master_bedroom"}
    standby_rooms = {"master_bedroom"}

    # 1. Valid named `set` clamps weight & duration and keeps exact `butler:*` ID
    ok_named = validate_room_override_action(
        {
            "action": "set",
            "override_id": "butler:windy_lr",
            "rooms": ["living_room"],
            "occupancy": "occupied",
            "weight": 9.5,
            "duration_minutes": 2000,
            "reason": "Windy day",
        },
        valid_room_ids=valid_rooms,
        standby_room_ids=standby_rooms,
    )
    assert ok_named is not None
    assert ok_named["override_id"] == "butler:windy_lr"
    assert ok_named["replace"] is True
    assert ok_named["weight"] == 5.0
    assert ok_named["duration_minutes"] == 720

    # 2. Valid anonymous `set` (omitted override_id) does NOT auto-generate an override_id!
    ok_anon = validate_room_override_action(
        {
            "action": "set",
            "rooms": ["kitchen"],
            "weight": 0.0,
            "duration_minutes": 90,
        },
        valid_room_ids=valid_rooms,
        standby_room_ids=standby_rooms,
    )
    assert ok_anon is not None
    assert "override_id" not in ok_anon
    assert "replace" not in ok_anon
    assert ok_anon["weight"] == 0.0

    # 3. Missing or null `duration_minutes` on `set` is REJECTED (explicit duration required!)
    assert (
        validate_room_override_action(
            {"action": "set", "rooms": ["living_room"], "occupancy": "occupied"},
            valid_room_ids=valid_rooms,
            standby_room_ids=standby_rooms,
        )
        is None
    )
    assert (
        validate_room_override_action(
            {
                "action": "set",
                "rooms": ["living_room"],
                "occupancy": "occupied",
                "duration_minutes": None,
            },
            valid_room_ids=valid_rooms,
            standby_room_ids=standby_rooms,
        )
        is None
    )

    # 4. Unprefixed / mixed-case / empty-suffix override_id REJECTED on both set & clear (no auto-prefix!)
    for bad_oid in (
        "windy_lr",
        "Butler:reading",
        "butler:",
        "butler:   ",
        "cookie_day",
    ):
        assert (
            validate_room_override_action(
                {
                    "action": "set",
                    "override_id": bad_oid,
                    "rooms": ["living_room"],
                    "occupancy": "occupied",
                    "duration_minutes": 60,
                },
                valid_room_ids=valid_rooms,
                standby_room_ids=standby_rooms,
            )
            is None
        )
        assert (
            validate_room_override_action(
                {"action": "clear", "override_id": bad_oid},
                valid_room_ids=valid_rooms,
                standby_room_ids=standby_rooms,
            )
            is None
        )

    # 5. Valid clear on butler:* ID succeeds
    ok_clear = validate_room_override_action(
        {"action": "clear", "override_id": "butler:reading"},
        valid_room_ids=valid_rooms,
        standby_room_ids=standby_rooms,
    )
    assert ok_clear == {
        "action": RoomOverrideAction.CLEAR.value,
        "override_id": "butler:reading",
    }

    # 6. Emission-time validation catches EVERY bad item so AI retries cleanly!
    intraday_errors = validate_intraday_room_overrides(
        {
            "spaces": {
                "first_floor": {
                    "room_overrides": [
                        {
                            "action": "set",
                            "rooms": ["fake_attic"],
                            "occupancy": "occupied",
                            "duration_minutes": 60,
                        },
                        {
                            "action": "set",
                            "rooms": [RoomSelector.OCCUPIED.value],
                            "occupancy": RoomOccupancyOverride.UNOCCUPIED.value,
                            "duration_minutes": 60,
                        },
                        {
                            "action": "set",
                            "rooms": ["living_room"],
                            "occupancy": "occupied",
                            "duration_minutes": None,
                        },
                        {
                            "action": "set",
                            "override_id": "Butler:bad",
                            "rooms": ["living_room"],
                            "occupancy": "occupied",
                            "duration_minutes": 60,
                        },
                        {"action": "clear", "override_id": "butler:"},
                        {"action": "clear", "override_id": "cookie_day"},
                    ]
                },
                "office": {
                    # Single-room space where room_overrides_available=False -> rejected!
                    "room_overrides": [
                        {
                            "action": "set",
                            "rooms": ["all"],
                            "occupancy": "neutral",
                            "duration_minutes": 60,
                        },
                    ]
                },
            }
        },
        valid_rooms_by_space={"first_floor": valid_rooms, "office": {"office_main"}},
        standby_rooms_by_space={"first_floor": standby_rooms, "office": set()},
        allowed_space_ids={"first_floor"},
    )
    assert len(intraday_errors) == 7

    # 7. Unavailable climate entity (valid_rooms=set()) rejects explicit room_id at emission & commit!
    briefing_errors = validate_briefing_emission(
        {
            "room_override_actions": [
                {
                    "space_id": "first_floor",
                    "action": "set",
                    "rooms": ["hallucinated"],
                    "occupancy": "occupied",
                    "duration_minutes": 60,
                },
                {
                    "space_id": "first_floor",
                    "action": "set",
                    "rooms": ["all"],
                    "occupancy": "neutral",
                    "duration_minutes": None,
                },
            ]
        },
        valid_space_ids={"first_floor"},
        valid_rooms_by_space={"first_floor": set()},
        standby_rooms_by_space={"first_floor": set()},
    )
    assert len(briefing_errors) == 2


# ---------------------------------------------------------------------------
# Scenario 14: End-to-End Call Butler Living Room Wind & Accurate Journal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario_14_call_butler_living_room_wind_and_accurate_journal(
    hass: HomeAssistant,
) -> None:
    """Call Butler commits room_override_actions with accurate journal headline & isolated clear."""
    existing_overrides = [
        {
            "override_id": "cookie_day",
            "rooms": ["kitchen"],
            "weight": 0.0,
            "remaining_minutes": 240,
        },
    ]
    brief_set_resp = {
        "reply": "I'm ready to prioritize the Living Room sensor for the next 2 hours. Click Save & Apply when ready.",
        "ready_to_commit": True,
        "calendar_actions": [],
        "note_actions": [],
        "almanac_actions": [],
        "comfort_boost_actions": [],
        "room_override_actions": [
            {
                "space_id": "first_floor",
                "action": "set",
                "override_id": "butler:reading_living_room",
                "rooms": ["living_room"],
                "occupancy": "occupied",
                "duration_minutes": 120,
                "reason": "Reading in windy living room",
            }
        ],
        "question_resolutions": [],
    }
    brief_clear_resp = {
        "reply": "I'm ready to clear the Living Room occupancy override. Click Save & Apply.",
        "ready_to_commit": True,
        "calendar_actions": [],
        "note_actions": [],
        "almanac_actions": [],
        "comfort_boost_actions": [],
        "room_override_actions": [
            {
                "space_id": "first_floor",
                "action": "clear",
                "override_id": "butler:reading_living_room",
            }
        ],
        "question_resolutions": [],
    }

    coordinator, fusion_calls, captured_prompts = await _setup_butler_with_fusion(
        hass,
        preset_mode=BUTLER_PRESET_NAME,
        active_overrides=existing_overrides,
        ai_responses=[brief_set_resp, brief_clear_resp],
    )
    fusion_calls.clear()

    # Turn 1: User reports cold windy living room & Ecobee PIR timing out
    turn1 = await coordinator.async_brief_butler(
        [
            {
                "role": "user",
                "content": "I'm reading in the living room for 2 hours, it's cold with this wind and the Ecobee keeps timing out.",
            }
        ],
        user_name="Doug",
        session_id="sess_1",
    )
    assert "living_room" in captured_prompts[-1]
    assert "cookie_day" in captured_prompts[-1]
    assert len(turn1["room_override_actions"]) == 1

    commit1 = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "I'm reading in the living room for 2 hours."}],
        proposed_room_override_actions=turn1["room_override_actions"],
        user_name="Doug",
        session_id="sess_1",
    )
    assert commit1["room_overrides_committed"] == {"applied": 1, "skipped": 0}
    # Finding #2: Journal headline & trigger MUST say room override, NEVER "comfort boost"!
    entry1 = coordinator.journal.entries[0]
    assert "comfort boost" not in entry1["headline"].lower()
    assert "room override" in entry1["headline"].lower()
    assert "comfort boost" not in entry1["trigger"]["summary"].lower()

    set_calls = [data for svc, data in fusion_calls if svc == "set_room_override"]
    assert len(set_calls) == 1
    assert set_calls[0]["override_id"] == "butler:reading_living_room"
    assert set_calls[0]["rooms"] == ["living_room"]
    assert set_calls[0]["occupancy"] == "occupied"
    assert set_calls[0]["replace"] is True

    # Turn 2: User finishes reading early -> clears ONLY butler:reading_living_room, leaving cookie_day alone!
    fusion_calls.clear()
    turn2 = await coordinator.async_brief_butler(
        [{"role": "user", "content": "I'm done reading in the living room."}],
        user_name="Doug",
        session_id="sess_2",
    )
    commit2 = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "I'm done reading in the living room."}],
        proposed_room_override_actions=turn2["room_override_actions"],
        user_name="Doug",
        session_id="sess_2",
    )
    assert commit2["room_overrides_committed"] == {"applied": 1, "skipped": 0}
    clear_calls = [data for svc, data in fusion_calls if svc == "clear_room_override"]
    assert len(clear_calls) == 1
    assert clear_calls[0] == {
        "entity_id": "climate.first_floor_space",
        "override_id": "butler:reading_living_room",
    }

    # Finding #3: Unavailable climate entity rejects hallucinated room_id at commit (skipped=1, 0 service calls)
    fusion_calls.clear()
    hass.states.async_remove("climate.first_floor_space")
    commit_unavail = await coordinator.async_commit_briefing(
        [{"role": "user", "content": "Override ghost room"}],
        proposed_room_override_actions=[
            {
                "space_id": "first_floor",
                "action": "set",
                "rooms": ["ghost_room"],
                "occupancy": "occupied",
                "duration_minutes": 60,
            }
        ],
        user_name="Doug",
        session_id="sess_3",
    )
    assert commit_unavail["room_overrides_committed"] == {"applied": 0, "skipped": 1}
    assert not fusion_calls

    # Zero-occupancy-sensor rooms omit "occ"/"unocc" while keeping room_overrides_available;
    # diagnostics surfaces live active_room_overrides on runtime.spaces!
    from custom_components.hvac_butler.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "friendly_name": "First Floor Space",
            "space_id": "first_floor",
            "current_temperature": 67.0,
            "preset_mode": BUTLER_PRESET_NAME,
            "preset_modes": ["Manual", BUTLER_PRESET_NAME],
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "temp_sensor_contributions": [
                {
                    "room_id": "living_room",
                    "room_name": "Living Room",
                    "temp_f": 64.0,
                    "weight_pct": 50.0,
                    "occupied_certainty": 0,
                    "unoccupied_certainty": 0,
                    "has_occupancy_sensors": False,
                    "is_standby": False,
                },
                {
                    "room_id": "kitchen",
                    "room_name": "Kitchen",
                    "temp_f": 70.0,
                    "weight_pct": 50.0,
                    "occupied_certainty": 0,
                    "unoccupied_certainty": 0,
                    "has_occupancy_sensors": False,
                    "is_standby": False,
                },
            ],
            "room_overrides": existing_overrides,
        },
    )
    rooms_ctx, active_ovs, valid_ids, _standby_ids = (
        coordinator._get_climate_room_context("climate.first_floor_space")
    )
    assert valid_ids == {"living_room", "kitchen"}
    assert len(rooms_ctx) == 2
    assert all("occ" not in r and "unocc" not in r for r in rooms_ctx)
    assert active_ovs == existing_overrides

    entry_obj = hass.config_entries.async_entries(DOMAIN)[0]
    diag = await async_get_config_entry_diagnostics(hass, entry_obj)
    ff_diag = next(
        s for s in diag["runtime"]["spaces"] if s["space_id"] == "first_floor"
    )
    assert ff_diag["active_room_overrides"] == existing_overrides
