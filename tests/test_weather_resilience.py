"""Tests for HVAC Butler weather failover, degraded-mode contract, recovery re-plan & Repair Issue."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.const import (
    CONF_AI_TASK_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_FALLBACK_ENTITIES,
    DAYS_OF_WEEK,
    DOMAIN,
    WEATHER_OUTAGE_ISSUE_ID,
    WEATHER_OUTAGE_REPAIR_THRESHOLD,
    TriggerType,
    WeatherSource,
    WeatherStatus,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.schedule_utils import ScheduleBlock


def _make_baseline_week() -> dict[str, list[ScheduleBlock]]:
    blk = ScheduleBlock(
        start_min=0,
        end_min=1440,
        hvac_mode="heat_cool",
        heat_to=68.0,
        cool_to=74.0,
    )
    return {day: [blk] for day in DAYS_OF_WEEK}


async def _make_coordinator(
    hass: HomeAssistant,
    *,
    primary_weather: str = "weather.primary",
    fallback_weather: list[str] | None = None,
) -> tuple[MockConfigEntry, HvacButlerCoordinator]:
    data: dict[str, Any] = {
        CONF_NAME: "HVAC Butler",
        CONF_AI_TASK_ENTITY: "ai_task.test",
        CONF_WEATHER_ENTITY: primary_weather,
        CONF_WEATHER_FALLBACK_ENTITIES: list(fallback_weather or []),
        CONF_SPACES: [
            {
                CONF_CLIMATE_ENTITY: "climate.living_room_space",
                CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                CONF_UNOCCUPIED_SCHEDULE: "",
                CONF_DEFAULT_MODE: "occupied",
            }
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, title="HVAC Butler", data=data)
    entry.add_to_hass(hass)
    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "space_id": "living_room",
            "friendly_name": "Living Room Space",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
        },
    )
    coord = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))
    await coord.journal.async_load()
    await coord.calendar_store.async_load()
    await coord.notebook_store.async_load()
    await coord.external_calendars.async_load()
    coord.butler_schedules["living_room"] = "schedule.living_room_butler"
    return entry, coord


@pytest.mark.asyncio
async def test_weather_failover_primary_to_fallback_current_and_forecast(
    hass: HomeAssistant,
) -> None:
    """When primary weather is offline, Butler fails over to fallback for current + forecast."""
    hass.states.async_set("weather.primary", "unavailable")
    hass.states.async_set(
        "weather.backup_nws", "cloudy", {"temperature": 24.0, "wind_speed": 10.0}
    )

    async def _get_forecasts(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "weather.backup_nws":
            return {
                eid: {
                    "forecast": [
                        {
                            "datetime": "2026-12-21T08:00:00-05:00",
                            "temperature": 22.0,
                            "condition": "cloudy",
                            "wind_speed": 12.0,
                        }
                    ]
                }
            }
        raise RuntimeError("Primary forecast down")

    hass.services.async_register(
        Platform.WEATHER,
        "get_forecasts",
        _get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )

    _entry, coord = await _make_coordinator(
        hass,
        primary_weather="weather.primary",
        fallback_weather=["weather.backup_nws"],
    )
    summary, temp = await coord._async_get_weather_context("2026-12-21")

    assert temp == pytest.approx(24.0)
    assert summary["status"] == WeatherStatus.OK.value
    assert summary["source"] == WeatherSource.FALLBACK.value
    assert summary["current"]["entity_id"] == "weather.backup_nws"
    assert "periods" in summary
    ws = coord.get_weather_status()
    assert ws["source"] == WeatherSource.FALLBACK.value
    assert ws["active_entity"] == "weather.backup_nws"
    assert ws["repair_issue_raised"] is False


@pytest.mark.asyncio
async def test_weather_all_unavailable_degraded_plan_repair_issue_and_recovery_replan(
    hass: HomeAssistant,
) -> None:
    """
    When all weather entities are offline at nightly planning:
    1. Prompt explicitly carries status='unavailable' + anti-hallucination guidance.
    2. Plan records weather_degraded=True and arms a one-shot recovery listener.
    3. Outage past 30 min raises HA Repair Issue ('weather_outage').
    4. When a weather entity recovers, listener disarms, triggers one catch-up
       nightly re-plan (trigger.type='weather_recovered'), clears weather_degraded,
       and deletes the Repair Issue.
    """
    hass.states.async_set("weather.primary", "unavailable")
    hass.states.async_set("weather.backup", "unavailable")

    forecast_available = False

    async def _get_forecasts(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if forecast_available and eid == "weather.primary":
            return {
                eid: {
                    "forecast": [
                        {
                            "datetime": "2026-12-21T08:00:00-05:00",
                            "temperature": 18.0,
                            "condition": "snowy",
                            "wind_speed": 15.0,
                        }
                    ]
                }
            }
        return {eid: {"forecast": []}}

    hass.services.async_register(
        Platform.WEATHER,
        "get_forecasts",
        _get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )

    _entry, coord = await _make_coordinator(
        hass,
        primary_weather="weather.primary",
        fallback_weather=["weather.backup"],
    )

    captured_prompts: list[str] = []

    async def _fake_ai(
        task_name: str,
        instructions: str,
        *,
        validator: Any = None,
        enable_lookup_tools: bool = False,
        include_history_tool: bool = False,
    ) -> dict[str, Any]:
        captured_prompts.append(instructions)
        return {
            "spaces": {
                "living_room": {
                    "tonight_remaining": [
                        {
                            "from": "00:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 68.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "tomorrow": [
                        {
                            "from": "00:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 68.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "daily_plan_summary": "Kept baseline.",
                    "watch": {
                        "triggers": [],
                        "recheck_at": None,
                        "watching_summary": "Standing by.",
                    },
                }
            }
        }

    debounce_callbacks: list[Any] = []

    def _fake_call_later(_hass: Any, _delay: float, action: Any) -> Any:
        debounce_callbacks.append(action)
        return lambda: None

    with (
        patch(
            "custom_components.hvac_butler.coordinator.async_read_schedule",
            new=AsyncMock(return_value=_make_baseline_week()),
        ),
        patch(
            "custom_components.hvac_butler.coordinator.async_write_butler_schedule",
            new=AsyncMock(return_value=True),
        ),
        patch.object(coord, "_async_call_ai_task", side_effect=_fake_ai),
        patch(
            "custom_components.hvac_butler.coordinator.async_call_later",
            side_effect=_fake_call_later,
        ),
    ):
        # 1. Run nightly plan while weather is offline
        await coord.async_run_nightly_plan()

        assert len(captured_prompts) == 1
        assert '"status": "unavailable"' in captured_prompts[0]
        assert (
            "do not assume or invent weather conditions" in captured_prompts[0].lower()
        )

        latest = coord.journal.get_latest_plan()
        assert latest is not None
        assert latest["weather_degraded"] is True
        assert coord.get_weather_status()["degraded"] is True
        assert coord.get_weather_status()["recovery_listener_armed"] is True

        # 2. Simulate outage lasting past 30 min -> Repair Issue created
        coord._weather_outage_started_utc = datetime.now(UTC) - (
            WEATHER_OUTAGE_REPAIR_THRESHOLD + timedelta(minutes=5)
        )
        await coord._async_get_weather_context("2026-12-21")
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, WEATHER_OUTAGE_ISSUE_ID)
            is not None
        )

        # 3. Primary weather recovers -> listener disarms & schedules debounced catch-up re-plan
        forecast_available = True
        hass.states.async_set(
            "weather.primary", "snowy", {"temperature": 20.0, "wind_speed": 14.0}
        )
        await hass.async_block_till_done()

        assert coord.get_weather_status()["recovery_listener_armed"] is False
        assert len(debounce_callbacks) == 1

        # Fire debounce timer -> triggers catch-up re-plan + immediate intraday reconciliation
        debounce_callbacks[0](datetime.now(UTC))
        await hass.async_block_till_done()

        assert len(captured_prompts) == 3
        recovered_plan = coord.journal.get_latest_plan()
        assert recovered_plan is not None
        assert recovered_plan["weather_degraded"] is False
        assert recovered_plan["trigger"]["type"] == TriggerType.WEATHER_RECOVERED.value
        assert (
            coord.journal.entries[0]["trigger"]["type"]
            == TriggerType.WEATHER_RECOVERED.value
        )
        assert coord.journal.entries[0]["kind"] == "intraday"
        assert coord.get_weather_status()["degraded"] is False
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, WEATHER_OUTAGE_ISSUE_ID) is None
        )

    await coord.async_unload()


@pytest.mark.asyncio
async def test_options_flow_weather_fallback_entities_deduplicated(
    hass: HomeAssistant,
) -> None:
    """Global Settings saves ordered weather_fallback_entities deduplicated against primary."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "weather.primary",
            CONF_SPACES: [],
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    res = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "global_settings"}
    )
    assert res["step_id"] == "global_settings"

    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "weather.primary",
            CONF_WEATHER_FALLBACK_ENTITIES: [
                "weather.primary",
                "weather.nws",
                "weather.met_no",
                "weather.nws",
            ],
            "safety_bounds": {
                "min_heat_temp": 50,
                "max_heat_temp": 76,
                "min_cool_temp": 68,
                "max_cool_temp": 85,
                "max_ai_delta_f": 4,
            },
        },
    )
    assert res["step_id"] == "init"

    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "finish"}
    )
    await hass.async_block_till_done()
    assert res["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_WEATHER_ENTITY] == "weather.primary"
    assert entry.options[CONF_WEATHER_FALLBACK_ENTITIES] == [
        "weather.nws",
        "weather.met_no",
    ]

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_degraded_space_temp_briefing_inventory_and_fingerprint_drift_skip(
    hass: HomeAssistant,
) -> None:
    """Degraded climate temp surfaces in briefing inventory and skips indoor drift wakeups while degraded."""
    from datetime import UTC, datetime

    from custom_components.hvac_butler.const import (
        CONF_CLIMATE_ENTITY,
        CONF_DEFAULT_MODE,
        CONF_OCCUPIED_SCHEDULE,
        CONF_PRESENCE_SENSORS,
        CONF_UNOCCUPIED_SCHEDULE,
    )

    hass.states.async_set(
        "climate.guest_room_space",
        "heat_cool",
        {
            "friendly_name": "Guest Room Space",
            "current_temperature": 62.5,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "temp_sensor_degraded": True,
            "temp_confidence_range": [61.2, 67.1],
        },
    )
    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "temp_sensor_degraded": False,
            "temp_confidence_range": [67.5, 68.5],
        },
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "weather.primary",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.guest_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.guest_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "",
                    CONF_DEFAULT_MODE: "unoccupied",
                    CONF_PRESENCE_SENSORS: [],
                },
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "",
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: [],
                },
            ],
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coord = hass.data[DOMAIN][entry.entry_id]
    spaces_info, entities = coord._build_briefing_inventory()
    by_id = {s["space_id"]: s for s in spaces_info}
    assert by_id["guest_room"]["temp_sensor_degraded"] is True
    assert by_id["guest_room"]["temp_confidence_range"] == [61.2, 67.1]
    assert "temp_sensor_degraded" not in by_id["living_room"]

    ent_by_id = {e["entity_id"]: e for e in entities}
    assert ent_by_id["climate.guest_room_space"]["temp_sensor_degraded"] is True
    assert ent_by_id["climate.guest_room_space"]["temp_confidence_range"] == [
        61.2,
        67.1,
    ]
    assert "temp_sensor_degraded" not in ent_by_id["climate.living_room_space"]

    # Fingerprint check: drifting indoor_temp while degraded stays materially unchanged
    now_utc = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    fp1 = coord._build_space_fingerprint(
        space_id="guest_room",
        current_day="sunday",
        unsliced_today_blocks=[],
        alarm_state="disarmed",
        calendar_events=[],
        indoor_temp=62.5,
        outdoor_temp=35.0,
        now_utc=now_utc,
        indoor_temp_degraded=True,
    )
    fp2 = coord._build_space_fingerprint(
        space_id="guest_room",
        current_day="sunday",
        unsliced_today_blocks=[],
        alarm_state="disarmed",
        calendar_events=[],
        indoor_temp=58.0,  # 4.5°F drop while degraded -> still ignored
        outdoor_temp=35.0,
        now_utc=now_utc,
        indoor_temp_degraded=True,
    )
    assert coord._is_fingerprint_materially_unchanged(fp1, fp2) is True

    # Transitioning degraded -> healthy DOES trigger a fresh check
    fp3 = coord._build_space_fingerprint(
        space_id="guest_room",
        current_day="sunday",
        unsliced_today_blocks=[],
        alarm_state="disarmed",
        calendar_events=[],
        indoor_temp=67.0,
        outdoor_temp=35.0,
        now_utc=now_utc,
        indoor_temp_degraded=False,
    )
    assert coord._is_fingerprint_materially_unchanged(fp2, fp3) is False

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_intraday_unavailable_weather_status_partial_degraded_and_flap_guard(
    hass: HomeAssistant,
) -> None:
    """Verify intraday status='unavailable', partial forecast degradation/repair, temp backfill, and flap guard."""
    import json

    hass.states.async_set("weather.primary", "cloudy", {"temperature": None})
    hass.states.async_set("weather.backup", "cloudy", {"temperature": 29.5})

    async def _empty_forecasts(call: ServiceCall) -> dict[str, Any]:
        return {call.data["entity_id"]: {"forecast": []}}

    hass.services.async_register(
        Platform.WEATHER,
        "get_forecasts",
        _empty_forecasts,
        supports_response=SupportsResponse.ONLY,
    )

    _entry, coord = await _make_coordinator(
        hass,
        primary_weather="weather.primary",
        fallback_weather=["weather.backup"],
    )

    # 1. Partial weather (valid state, empty forecasts across all providers):
    #    backfills temperature from backup, sets status='partial', tracks failure for Repair Issue
    summary, temp = await coord._async_get_weather_context("2026-12-21")
    assert temp == pytest.approx(29.5)
    assert summary["status"] == WeatherStatus.PARTIAL.value
    assert coord._weather_outage_started_utc is not None

    # Past 30 min of forecast-only outage -> raises weather_outage Repair Issue
    coord._weather_outage_started_utc = datetime.now(UTC) - (
        WEATHER_OUTAGE_REPAIR_THRESHOLD + timedelta(minutes=5)
    )
    await coord._async_get_weather_context("2026-12-21")
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, WEATHER_OUTAGE_ISSUE_ID) is not None
    )

    # 2. Nightly run with PARTIAL weather marks weather_degraded=True & arms recovery listener
    captured: list[str] = []

    async def _fake_ai(
        task_name: str,
        instructions: str,
        *,
        validator: Any = None,
        enable_lookup_tools: bool = False,
        include_history_tool: bool = False,
    ) -> dict[str, Any]:
        captured.append(instructions)
        return {
            "spaces": {
                "living_room": {
                    "tonight_remaining": [
                        {
                            "from": "00:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 68.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "tomorrow": [
                        {
                            "from": "00:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 68.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "daily_plan_summary": "Kept baseline.",
                    "intraday_explanation": "No change.",
                    "watch": {
                        "triggers": [],
                        "recheck_at": None,
                        "watching_summary": "Standing by.",
                    },
                }
            }
        }

    debounce_cbs: list[Any] = []

    def _fake_call_later(_hass: Any, _delay: float, action: Any) -> Any:
        debounce_cbs.append(action)
        return lambda: None

    with (
        patch(
            "custom_components.hvac_butler.coordinator.async_read_schedule",
            new=AsyncMock(return_value=_make_baseline_week()),
        ),
        patch(
            "custom_components.hvac_butler.coordinator.async_write_butler_schedule",
            new=AsyncMock(return_value=True),
        ),
        patch.object(coord, "_async_call_ai_task", side_effect=_fake_ai),
        patch(
            "custom_components.hvac_butler.coordinator.async_call_later",
            side_effect=_fake_call_later,
        ),
    ):
        await coord.async_run_nightly_plan()
        assert coord.get_weather_status()["degraded"] is True
        assert coord.get_weather_status()["recovery_listener_armed"] is True

        # 3. Intraday run when all weather is unavailable emits current_weather.status='unavailable'
        hass.states.async_set("weather.primary", "unavailable")
        hass.states.async_set("weather.backup", "unavailable")
        await coord.async_run_intraday_revision(
            trigger_event={"type": "manual_intraday"}, bypass_cooldown=True
        )
        intra_ctx = json.loads(captured[-1].rsplit("Context:\n", 1)[1])
        assert intra_ctx["current_weather"]["status"] == WeatherStatus.UNAVAILABLE.value
        assert "note" in intra_ctx["current_weather"]

        # 4. Flapping weather during debounce (unavailable -> cloudy -> unavailable) re-arms instead of calling AI
        hass.states.async_set("weather.primary", "cloudy", {"temperature": 31.0})
        await hass.async_block_till_done()
        assert len(debounce_cbs) == 1
        hass.states.async_set("weather.primary", "unavailable")
        await hass.async_block_till_done()

        calls_before = len(captured)
        debounce_cbs[0](datetime.now(UTC))
        await hass.async_block_till_done()
        assert len(captured) == calls_before
        assert coord.get_weather_status()["recovery_listener_armed"] is True

    # 5. Clearing all configured weather entities clears persisted weather_outage Repair Issue
    coord.config[CONF_WEATHER_ENTITY] = ""
    coord.config[CONF_WEATHER_FALLBACK_ENTITIES] = []
    await coord._async_get_weather_context("2026-12-21")
    assert ir.async_get(hass).async_get_issue(DOMAIN, WEATHER_OUTAGE_ISSUE_ID) is None
    assert coord.get_weather_status()["degraded"] is False
    assert coord.get_weather_status()["recovery_listener_armed"] is False

    await coord.async_unload()
