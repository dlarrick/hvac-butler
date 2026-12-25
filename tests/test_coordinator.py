"""Integration tests for HvacButlerCoordinator, sensors, button, and native schedule writes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from pytest_homeassistant.common import MockConfigEntry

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
    MODE_OCCUPIED,
)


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
    """Attach FakeScheduleStorageCollection to hass.data['websocket_api'] like HA core."""
    ws_owner = MagicMock()
    ws_owner.storage_collection = collection

    def _dummy_handler():
        pass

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


@pytest.mark.asyncio
async def test_nightly_plan_and_button_writes_native_schedule(
    hass: HomeAssistant,
) -> None:
    """Nightly plan reads baselines, calls ai_task, writes native schedule, updates sensors."""
    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "space_id": "living_room",
            "current_temperature": 67.5,
            "preset_mode": "Baseline",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )
    hass.states.async_set(
        "weather.home",
        "cloudy",
        {"temperature": 28.0, "wind_speed": 14.0},
    )

    occ_week = _baseline_week(68.0, 74.0)
    unocc_week = _baseline_week(58.0, 82.0)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.lr_occupied":
            return {eid: occ_week}
        if eid == "schedule.lr_unoccupied":
            return {eid: unocc_week}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    async def _handle_get_forecasts(call: ServiceCall) -> dict[str, Any]:
        return {
            "weather.home": {
                "forecast": [
                    {
                        "datetime": "2026-11-22T22:00:00-05:00",
                        "temperature": 24.0,
                        "wind_speed": 18.0,
                        "condition": "snowy",
                    }
                ]
            }
        }

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        # Match the dynamic start time requested by the prompt (00:00:00 daytime vs 21:00:00 nightly)
        start_time = (
            "00:00:00"
            if "tonight_remaining: 00:00:00 to 24:00:00" in call.data["instructions"]
            else "21:00:00"
        )
        payload = {
            "spaces": {
                "living_room": {
                    "tonight_remaining": [
                        {
                            "from": start_time,
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 67.0,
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
                                "heat_to": 69.0,
                                "cool_to": 74.0,
                            },
                        }
                    ],
                    "daily_plan_summary": "Added +1F tomorrow for cold windy snow.",
                    "watch": {
                        "triggers": [],
                        "recheck_at": (
                            datetime.now(UTC) + timedelta(hours=4)
                        ).isoformat(),
                        "watching_summary": "Quiet overnight hold.",
                    },
                }
            }
        }
        return {"data": json.dumps(payload)}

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
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_ALARM_ENTITY: "",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occupied",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.lr_unoccupied",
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

    # Auto-created native butler schedule
    assert "living_room_butler" in collection.data

    # Press the manual "Run nightly plan now" button
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.hvac_butler_run_nightly_plan_now"},
        blocking=True,
    )
    await hass.async_block_till_done()

    status_state = hass.states.get("sensor.hvac_butler_status")
    summary_state = hass.states.get("sensor.hvac_butler_daily_plan_summary")
    assert status_state is not None
    assert status_state.state == "ok"
    assert summary_state is not None
    assert summary_state.state == "1 of 1 spaces differ from baseline"
    assert "cold windy snow" in summary_state.attributes["full_summary"]

    # Verify only tonight + tomorrow are populated in native storage schedule
    stored = collection.data["living_room_butler"]
    non_empty_days = [d for d in DAYS_OF_WEEK if stored[d]]
    assert len(non_empty_days) == 2

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_intraday_shadow_mode_vs_active_butler_comfort_boost(
    hass: HomeAssistant,
) -> None:
    """Intraday updates schedule in shadow mode, but only calls comfort_boost on 'Butler' preset."""
    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.guest_room_space",
        "heat_cool",
        {
            "friendly_name": "Guest Room Space",
            "space_id": "guest_room",
            "current_temperature": 60.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )

    occ_week = _baseline_week(68.0, 74.0)
    unocc_week = _baseline_week(58.0, 82.0)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.guest_occupied":
            return {eid: occ_week}
        return {eid: unocc_week}

    boost_calls: list[dict[str, Any]] = []
    preset_reg_calls: list[dict[str, Any]] = []
    preset_unreg_calls: list[dict[str, Any]] = []

    async def _handle_comfort_boost(call: ServiceCall) -> None:
        boost_calls.append(dict(call.data))

    async def _handle_register_preset(call: ServiceCall) -> None:
        preset_reg_calls.append(dict(call.data))

    async def _handle_unregister_preset(call: ServiceCall) -> None:
        preset_unreg_calls.append(dict(call.data))

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        # Extract now_time from instructions so replacement block matches exact window
        import re

        m = re.search(r'"now_time": "(\d\d:\d\d:\d\d)"', call.data["instructions"])
        now_str = m.group(1) if m else "10:00:00"
        return {
            "data": json.dumps(
                {
                    "spaces": {
                        "guest_room": {
                            "schedule_updates": [
                                {
                                    "from": now_str,
                                    "to": "24:00:00",
                                    "data": {
                                        "hvac_mode": "heat_cool",
                                        "heat_to": 68.0,
                                        "cool_to": 74.0,
                                    },
                                }
                            ],
                            "comfort_boost": {
                                "feeling": "too_cold",
                                "delta_f": 2.0,
                                "duration_minutes": 60,
                            },
                            "intraday_explanation": "Guest arrived; warming room and boosting.",
                            "watch": {
                                "triggers": [],
                                "recheck_at": (
                                    datetime.now(UTC) + timedelta(hours=3)
                                ).isoformat(),
                                "watching_summary": "Holding occupied for guest.",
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
    hass.services.async_register("hvac_fusion", "comfort_boost", _handle_comfort_boost)
    hass.services.async_register(
        "hvac_fusion", "register_space_preset", _handle_register_preset
    )
    hass.services.async_register(
        "hvac_fusion", "unregister_space_preset", _handle_unregister_preset
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.gemini",
            CONF_WEATHER_ENTITY: "",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.guest_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.guest_occupied",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.guest_unoccupied",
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

    coordinator = hass.data[DOMAIN][entry.entry_id]

    # Verify Butler auto-registered the "Butler" preset on hvac_fusion
    assert len(preset_reg_calls) == 1
    assert preset_reg_calls[0] == {
        "entity_id": "climate.guest_room_space",
        "preset_name": "Butler",
        "schedule_entity": "schedule.guest_room_butler",
    }

    # 1. Active Butler preset -> comfort_boost SHOULD fire
    await coordinator.async_run_intraday_revision(
        {"type": "presence_change", "space_id": "guest_room", "state": "on"},
        target_space_ids=["guest_room"],
        bypass_cooldown=True,
    )
    await hass.async_block_till_done()
    assert len(boost_calls) == 1
    assert boost_calls[0]["entity_id"] == "climate.guest_room_space"
    assert boost_calls[0]["feeling"] == "too_cold"

    expl_state = hass.states.get("sensor.hvac_butler_intraday_explanation")
    assert expl_state is not None
    assert "1 of 1 spaces revised" in expl_state.state
    assert "Guest arrived" in expl_state.attributes["full_explanation"]

    # 2. Shadow mode (preset_mode == "Baseline") -> comfort_boost MUST NOT fire
    hass.states.async_set(
        "climate.guest_room_space",
        "heat_cool",
        {
            "friendly_name": "Guest Room Space",
            "space_id": "guest_room",
            "current_temperature": 60.0,
            "preset_mode": "Baseline",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )
    await coordinator.async_run_intraday_revision(
        {"type": "alarm_change", "from": "armed_away", "to": "disarmed"},
        bypass_cooldown=True,
    )
    await hass.async_block_till_done()
    assert len(boost_calls) == 1  # Still 1 — no new boost fired in shadow mode!

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # Normal reload/unload must preserve active "Butler" presets on hvac_fusion
    assert preset_unreg_calls == []

    # Permanent entry removal DOES cleanly unregister the dynamic "Butler" preset
    from custom_components.hvac_butler import async_remove_entry

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert preset_unreg_calls == [
        {
            "entity_id": "climate.guest_room_space",
            "preset_name": "Butler",
        }
    ]


@pytest.mark.asyncio
async def test_sensors_restore_state_across_restart(hass: HomeAssistant) -> None:
    """Verify all 3 observability sensors restore state and attributes across restarts."""
    from homeassistant.core import State

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.sensor import (
        HvacButlerDailyPlanSummarySensor,
        HvacButlerIntradayExplanationSensor,
        HvacButlerStatusSensor,
    )

    coordinator = HvacButlerCoordinator(
        hass, "restore_entry", {CONF_NAME: "HVAC Butler"}
    )

    status_sensor = HvacButlerStatusSensor(coordinator)
    status_sensor.hass = hass
    status_sensor.async_write_ha_state = MagicMock()
    status_sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.hvac_butler_status",
            "ok",
            {
                "last_nightly_run": "2026-11-22T21:00:00-05:00",
                "last_intraday_run": "2026-11-23T08:15:00-05:00",
                "last_error": None,
            },
        )
    )
    await status_sensor.async_added_to_hass()
    assert coordinator.status == "ok"
    assert coordinator.last_nightly_run == "2026-11-22T21:00:00-05:00"

    summary_sensor = HvacButlerDailyPlanSummarySensor(coordinator)
    summary_sensor.hass = hass
    summary_sensor.async_write_ha_state = MagicMock()
    # Simulate fresh coordinator where status sensor hasn't set last_nightly_run yet
    coordinator.last_nightly_run = None
    summary_sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.hvac_butler_daily_plan_summary",
            "2 of 4 spaces differ from baseline",
            {
                "full_summary": "Living Room: +1F for storm.",
                "space_summaries": {"living_room": "+1F for storm."},
                "updated_at": "2026-11-22T21:00:00-05:00",
            },
        )
    )
    await summary_sensor.async_added_to_hass()
    assert summary_sensor.native_value == "2 of 4 spaces differ from baseline"
    assert summary_sensor.extra_state_attributes["space_summaries"] == {
        "living_room": "+1F for storm."
    }

    intraday_sensor = HvacButlerIntradayExplanationSensor(coordinator)
    intraday_sensor.hass = hass
    intraday_sensor.async_write_ha_state = MagicMock()
    coordinator.last_intraday_run = None
    intraday_sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.hvac_butler_intraday_explanation",
            "1 of 1 spaces revised (presence change)",
            {
                "full_explanation": "Guest Room: Warming for arrival.",
                "space_explanations": {"guest_room": "Warming for arrival."},
                "last_trigger": {"type": "presence_change"},
                "updated_at": "2026-11-23T08:15:00-05:00",
            },
        )
    )
    await intraday_sensor.async_added_to_hass()
    assert intraday_sensor.native_value == "1 of 1 spaces revised (presence change)"
    assert intraday_sensor.extra_state_attributes["last_trigger"] == {
        "type": "presence_change"
    }


@pytest.mark.asyncio
async def test_startup_and_offline_alarm_presence_transitions_ignored(
    hass: HomeAssistant,
) -> None:
    """Startup (None -> state) and cold-boot (unavailable -> state) transitions must not trigger revisions."""
    from homeassistant.core import Event, State

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.watch_manager import SpaceWatchConfig

    coordinator = HvacButlerCoordinator(
        hass,
        "startup_filter",
        {
            CONF_NAME: "HVAC Butler",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_SPACES: [],
        },
    )
    hass.states.async_set("binary_sensor.lr_motion", "unavailable")
    coordinator.watch_manager.configure(
        [
            SpaceWatchConfig(
                space_id="living_room",
                sensors=["binary_sensor.lr_motion"],
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        ]
    )
    coordinator.async_run_intraday_revision = AsyncMock()

    # 1. Alarm: None -> disarmed, unavailable -> disarmed, armed_home -> disarmed -> all ignored
    for old_s in (
        None,
        State("alarm_control_panel.home", "unavailable"),
        State("alarm_control_panel.home", "unknown"),
        State("alarm_control_panel.home", "armed_home"),
    ):
        ev = Event(
            "state_changed",
            {
                "entity_id": "alarm_control_panel.home",
                "old_state": old_s,
                "new_state": State("alarm_control_panel.home", "disarmed"),
            },
        )
        coordinator._handle_alarm_change(ev)

    await hass.async_block_till_done()
    coordinator.async_run_intraday_revision.assert_not_called()

    # 2. Presence: cold-boot unavailable -> on and newly-registered None -> on -> no immediate wake/coalesce
    ev_unavail = Event(
        "state_changed",
        {
            "entity_id": "binary_sensor.lr_motion",
            "old_state": State("binary_sensor.lr_motion", "unavailable"),
            "new_state": State("binary_sensor.lr_motion", "on"),
        },
    )
    coordinator.watch_manager._handle_state_change(ev_unavail)
    assert coordinator.watch_manager._spaces["living_room"].coalesce_cancel is None

    # Reset hygiene to test fresh None -> on registration independently
    coordinator.watch_manager._hygiene.pop("binary_sensor.lr_motion", None)
    ev_none = Event(
        "state_changed",
        {
            "entity_id": "binary_sensor.lr_motion",
            "old_state": None,
            "new_state": State("binary_sensor.lr_motion", "on"),
        },
    )
    coordinator.watch_manager._handle_state_change(ev_none)
    assert coordinator.watch_manager._spaces["living_room"].coalesce_cancel is None

    # 3. Genuine armed_away -> disarmed DOES trigger intraday revision
    real_ev = Event(
        "state_changed",
        {
            "entity_id": "alarm_control_panel.home",
            "old_state": State("alarm_control_panel.home", "armed_away"),
            "new_state": State("alarm_control_panel.home", "disarmed"),
        },
    )
    coordinator._handle_alarm_change(real_ev)
    await hass.async_block_till_done()
    coordinator.async_run_intraday_revision.assert_called_once()
    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_multisensor_watch_aggregation_and_arrival_cooldown_bypass(
    hass: HomeAssistant,
) -> None:
    """Multi-sensor default watch requires ALL sensors off for vacancy; arrival wakes bypass cooldown."""
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    from homeassistant.core import Event, State
    from homeassistant.util import dt as dt_util

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.watch_manager import SpaceWatchConfig

    coordinator = HvacButlerCoordinator(
        hass,
        "multi_presence",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                    CONF_PRESENCE_SENSORS: [
                        "binary_sensor.kitchen",
                        "binary_sensor.dining",
                    ],
                }
            ],
        },
    )
    hass.states.async_set("binary_sensor.kitchen", "on", {"device_class": "motion"})
    hass.states.async_set("binary_sensor.dining", "off", {"device_class": "motion"})
    coalesce_cbs: list[Any] = []
    pit_targets: list[tuple[datetime, Any]] = []

    def _fake_call_later(_hass, _delay, action):
        coalesce_cbs.append(action)
        return lambda: None

    def _fake_pit(_hass, action, point_in_time):
        pit_targets.append((point_in_time, action))
        return lambda: None

    coordinator.async_run_intraday_revision = AsyncMock()

    with (
        patch(
            "custom_components.hvac_butler.watch_manager.async_call_later",
            side_effect=_fake_call_later,
        ),
        patch(
            "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
            side_effect=_fake_pit,
        ),
    ):
        coordinator.watch_manager.configure(
            [
                SpaceWatchConfig(
                    space_id="first_floor",
                    sensors=["binary_sensor.kitchen", "binary_sensor.dining"],
                    default_mode=MODE_OCCUPIED,
                    has_unoccupied_schedule=True,
                )
            ]
        )
        pit_targets.clear()

        # 1. Kitchen is ON, Dining turns OFF -> still occupied, no wake
        coordinator.watch_manager._handle_state_change(
            Event(
                "state_changed",
                {
                    "entity_id": "binary_sensor.dining",
                    "old_state": State(
                        "binary_sensor.dining", "on", {"device_class": "motion"}
                    ),
                    "new_state": State(
                        "binary_sensor.dining", "off", {"device_class": "motion"}
                    ),
                },
            )
        )
        coalesce_cbs.pop(0)(datetime.now(UTC))
        await hass.async_block_till_done()
        coordinator.async_run_intraday_revision.assert_not_called()

        # 2. Kitchen also turns OFF -> schedules exact +15m point-in-time vacancy check
        pit_targets.clear()
        hass.states.async_set(
            "binary_sensor.kitchen", "off", {"device_class": "motion"}
        )
        coordinator.watch_manager._handle_state_change(
            Event(
                "state_changed",
                {
                    "entity_id": "binary_sensor.kitchen",
                    "old_state": State(
                        "binary_sensor.kitchen", "on", {"device_class": "motion"}
                    ),
                    "new_state": State(
                        "binary_sensor.kitchen", "off", {"device_class": "motion"}
                    ),
                },
            )
        )
        coalesce_cbs.pop(0)(datetime.now(UTC))
        assert len(pit_targets) == 1
        scheduled_at = pit_targets[-1][0]
        assert 14 * 60 <= (scheduled_at - datetime.now(UTC)).total_seconds() <= 16 * 60

        # 3. Install arrival watch while within cooldown -> Dining ON bypasses cooldown!
        coordinator._last_intraday_by_space["first_floor"] = dt_util.now()
        coordinator.watch_manager.install_watch(
            "first_floor",
            {
                "triggers": [
                    {"entity": "binary_sensor.dining", "state": "on", "for_minutes": 0}
                ],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Waiting for dining arrival",
            },
        )
        hass.states.async_set("binary_sensor.dining", "on", {"device_class": "motion"})
        coordinator.watch_manager._handle_state_change(
            Event(
                "state_changed",
                {
                    "entity_id": "binary_sensor.dining",
                    "old_state": State(
                        "binary_sensor.dining", "off", {"device_class": "motion"}
                    ),
                    "new_state": State(
                        "binary_sensor.dining", "on", {"device_class": "motion"}
                    ),
                },
            )
        )
        coalesce_cbs.pop(0)(datetime.now(UTC))
        await hass.async_block_till_done()

        coordinator.async_run_intraday_revision.assert_awaited_once()
        kwargs = coordinator.async_run_intraday_revision.call_args.kwargs
        assert kwargs["bypass_cooldown"] is True
        assert kwargs["trigger_event"]["type"] == "watch_triggered"
        assert kwargs["target_space_ids"] == ["first_floor"]

    # 4. Manual intraday check bypasses cooldown and includes live sensor metadata
    coordinator.async_run_intraday_revision.reset_mock()
    await coordinator.async_run_manual_intraday(space_id="first_floor")
    coordinator.async_run_intraday_revision.assert_awaited_once()
    m_kwargs = coordinator.async_run_intraday_revision.call_args.kwargs
    assert m_kwargs["bypass_cooldown"] is True
    assert m_kwargs["trigger_event"]["type"] == "manual_intraday"
    assert m_kwargs["target_space_ids"] == ["first_floor"]
    sensor_states = coordinator.watch_manager.get_space_sensor_states("first_floor")
    assert sensor_states["binary_sensor.kitchen"]["state"] == "off"
    assert sensor_states["binary_sensor.dining"]["state"] == "on"
    assert "for_minutes" in sensor_states["binary_sensor.dining"]
    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_nightly_plan_at_2100_preserves_earlier_today_and_clears_yesterday(
    hass: HomeAssistant,
) -> None:
    """At 21:00, nightly plan preserves 00:00-21:00 of today while clearing yesterday."""
    from datetime import datetime
    from unittest.mock import patch

    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "space_id": "living_room",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )

    occ_week = _baseline_week(68.0, 74.0)
    # Existing butler schedule has yesterday (monday) and full today (tuesday) populated
    existing_butler = {day: [] for day in DAYS_OF_WEEK}
    existing_butler["monday"] = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 68.0, "cool_to": 74.0},
        }
    ]
    existing_butler["tuesday"] = [
        {
            "from": "00:00:00",
            "to": "07:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 64.0, "cool_to": 74.0},
        },
        {
            "from": "07:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 69.0, "cool_to": 74.0},
        },
    ]

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.lr_occupied":
            return {eid: occ_week}
        if eid == "schedule.living_room_butler":
            return {eid: existing_butler}
        return {eid: {day: [] for day in DAYS_OF_WEEK}}

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        payload = {
            "spaces": {
                "living_room": {
                    "tonight_remaining": [
                        {
                            "from": "21:00:00",
                            "to": "24:00:00",
                            "data": {
                                "hvac_mode": "heat_cool",
                                "heat_to": 66.0,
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
                    "daily_plan_summary": "Baseline maintained.",
                    "watch": {
                        "triggers": [],
                        "recheck_at": (
                            datetime.now(UTC) + timedelta(hours=4)
                        ).isoformat(),
                        "watching_summary": "Quiet hold.",
                    },
                }
            }
        }
        return {"data": json.dumps(payload)}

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
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occupied",
                    CONF_UNOCCUPIED_SCHEDULE: "",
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

    # Tuesday 2026-11-24 21:00 local time
    fake_now = datetime(2026, 11, 24, 21, 0, 0, tzinfo=UTC)
    with patch(
        "custom_components.hvac_butler.coordinator.dt_util.now", return_value=fake_now
    ):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_run_nightly_plan()

    stored = collection.data["living_room_butler"]
    # Yesterday (monday) is cleared
    assert stored["monday"] == []
    # Today (tuesday) preserves 00:00-07:00 and 07:00-21:00, plus new 21:00-24:00
    assert stored["tuesday"] == [
        {
            "from": "00:00:00",
            "to": "07:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 64.0, "cool_to": 74.0},
        },
        {
            "from": "07:00:00",
            "to": "21:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 69.0, "cool_to": 74.0},
        },
        {
            "from": "21:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 66.0, "cool_to": 74.0},
        },
    ]
    # Tomorrow (wednesday) is populated
    assert len(stored["wednesday"]) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_ai_outage_repair_issue_lifecycle_and_stale_plan_guard(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """Continuous AI failures >= 6h raise an HA Repair Issue and any AI success clears it; >30h plans are ignored."""
    from datetime import UTC, datetime, timedelta

    from homeassistant.helpers import issue_registry as ir

    from custom_components.hvac_butler.const import AI_OUTAGE_ISSUE_ID
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={CONF_AI_TASK_ENTITY: "ai_task.test", CONF_SPACES: []},
    )
    entry.add_to_hass(hass)
    coord = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))
    await coord.journal.async_load()

    t0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
    issue_reg = ir.async_get(hass)

    # 1. First failure starts outage timer, no issue yet
    freezer.move_to(t0)
    coord._record_ai_failure(RuntimeError("503 Service Unavailable"))
    assert coord.get_ai_outage_status()["active"] is True
    assert coord.get_ai_outage_status()["repair_issue_raised"] is False
    assert issue_reg.async_get_issue(DOMAIN, AI_OUTAGE_ISSUE_ID) is None

    # 2. Failure at +5h59m still below 6h threshold -> no issue
    freezer.move_to(t0 + timedelta(hours=5, minutes=59))
    coord._record_ai_failure(RuntimeError("401 Unauthorized"))
    assert issue_reg.async_get_issue(DOMAIN, AI_OUTAGE_ISSUE_ID) is None

    # 3. Failure at +6h05m crosses threshold -> Repair Issue raised
    freezer.move_to(t0 + timedelta(hours=6, minutes=5))
    coord._record_ai_failure(RuntimeError("401 Unauthorized\ndetails"))
    issue = issue_reg.async_get_issue(DOMAIN, AI_OUTAGE_ISSUE_ID)
    assert issue is not None
    assert issue.translation_key == "ai_outage"
    assert issue.translation_placeholders == {
        "hours": "6",
        "error": "401 Unauthorized",
    }
    assert coord.get_ai_outage_status()["repair_issue_raised"] is True

    # 4. Subsequent AI success clears the Repair Issue and resets outage tracking
    coord._record_ai_success()
    assert issue_reg.async_get_issue(DOMAIN, AI_OUTAGE_ISSUE_ID) is None
    assert coord.get_ai_outage_status() == {
        "active": False,
        "started_at_utc": None,
        "repair_issue_raised": False,
    }

    # 4b. Pre-existing persistent issue from before restart is surfaced in diagnostics and cleared on first AI success
    ir.async_create_issue(
        hass,
        DOMAIN,
        AI_OUTAGE_ISSUE_ID,
        config_entry_id=entry.entry_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="ai_outage",
        translation_placeholders={"hours": "8", "error": "timeout"},
    )
    coord_restarted = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))
    assert coord_restarted.get_ai_outage_status()["repair_issue_raised"] is True
    coord_restarted._record_ai_success()
    assert issue_reg.async_get_issue(DOMAIN, AI_OUTAGE_ISSUE_ID) is None
    assert coord_restarted.get_ai_outage_status()["repair_issue_raised"] is False

    # 5. Stale or unparseable cached nightly plans are rejected by _get_valid_latest_plan_spaces
    now_utc = datetime.now(UTC)
    await coord.journal.async_append(
        {
            "timestamp": "not-a-timestamp",
            "kind": "plan",
            "status": "ok",
            "spaces": {"living_room": {"after_blocks": {"wednesday": []}}},
        }
    )
    assert coord._get_valid_latest_plan_spaces(now_utc) == {}

    await coord.journal.async_append(
        {
            "timestamp": (now_utc - timedelta(hours=31)).isoformat(),
            "kind": "plan",
            "status": "ok",
            "spaces": {"living_room": {"after_blocks": {"wednesday": []}}},
        }
    )
    assert coord._get_valid_latest_plan_spaces(now_utc) == {}

    # Fresh plan (<=30h) is accepted
    await coord.journal.async_append(
        {
            "timestamp": (now_utc - timedelta(hours=12)).isoformat(),
            "kind": "plan",
            "status": "ok",
            "spaces": {"living_room": {"after_blocks": {"wednesday": []}}},
        }
    )
    assert "living_room" in coord._get_valid_latest_plan_spaces(now_utc)


@pytest.mark.asyncio
async def test_simultaneous_calendar_boundaries_and_unload_task_cleanup(
    hass: HomeAssistant,
) -> None:
    """Simultaneous calendar boundaries dispatch all events together, and async_unload cancels background tasks."""
    import asyncio
    from unittest.mock import patch

    from homeassistant.util import dt as dt_util

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    entry = MockConfigEntry(domain=DOMAIN, title="HVAC Butler", data={CONF_SPACES: []})
    entry.add_to_hass(hass)
    coord = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))
    await coord.calendar_store.async_load()

    now_local = dt_util.now()
    start_dt = (now_local + timedelta(hours=2)).replace(second=0, microsecond=0)
    await coord.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Loft Movie",
                "description": "Watch movie",
                "start": start_dt.isoformat(),
                "end": (start_dt + timedelta(hours=2)).isoformat(),
                "all_day": False,
                "spaces": ["loft"],
            },
            {
                "action": "add",
                "summary": "Office Call",
                "description": "Late call",
                "start": start_dt.isoformat(),
                "end": (start_dt + timedelta(hours=1)).isoformat(),
                "all_day": False,
                "spaces": ["office"],
            },
        ],
        now=now_local,
    )

    captured_cb: dict[str, Any] = {}

    def _fake_track_point(_hass: Any, action: Any, point: datetime) -> Any:
        captured_cb["action"] = action
        captured_cb["point"] = point
        return lambda: None

    intraday_calls: list[tuple[dict[str, Any], list[str] | None]] = []

    async def _fake_intraday(
        *,
        trigger_event: dict[str, Any],
        target_space_ids: list[str] | None = None,
        bypass_cooldown: bool = False,
    ) -> bool:
        intraday_calls.append((trigger_event, target_space_ids))
        return True

    with (
        patch(
            "custom_components.hvac_butler.coordinator.async_track_point_in_time",
            side_effect=_fake_track_point,
        ),
        patch.object(coord, "async_run_intraday_revision", side_effect=_fake_intraday),
    ):
        coord.reschedule_calendar_boundary(after=dt_util.as_utc(now_local))
        assert captured_cb["point"] == dt_util.as_utc(start_dt)
        # Fire the simultaneous boundary callback
        captured_cb["action"](captured_cb["point"])
        await hass.async_block_till_done()

    assert len(intraday_calls) == 1
    trig, target_spaces = intraday_calls[0]
    assert trig["phase"] == "multiple"
    assert len(trig["events"]) == 2
    assert target_spaces == ["loft", "office"]

    # Background task cancellation on async_unload
    cancelled_flag = False

    async def _long_running() -> None:
        nonlocal cancelled_flag
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_flag = True
            raise

    task = coord._spawn_task(_long_running())
    assert task is not None
    await asyncio.sleep(0)
    await coord.async_unload()
    assert cancelled_flag is True
    assert not coord._background_tasks
    # Spawning after unload returns None and cleanly closes coroutine
    assert coord._spawn_task(_long_running()) is None
    # Rescheduling calendar boundary after unload does NOT register a new listener
    coord.reschedule_calendar_boundary()
    assert coord._calendar_boundary_cancel is None


@pytest.mark.asyncio
async def test_nightly_write_failure_does_not_record_unwritten_blocks(
    hass: HomeAssistant,
) -> None:
    """When async_write_butler_schedule returns False, nightly plan sets status='error' and records baseline blocks."""
    from unittest.mock import AsyncMock, patch

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.schedule_utils import ScheduleBlock

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "",
                    CONF_DEFAULT_MODE: "occupied",
                }
            ],
        },
    )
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
    coord.butler_schedules["living_room"] = "schedule.living_room_butler"

    base_blk = ScheduleBlock(0, 1440, "heat_cool", 68.0, 74.0)
    full_week = {d: [base_blk] for d in DAYS_OF_WEEK}
    ai_blocks = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 70.0, "cool_to": 76.0},
        }
    ]
    ai_resp = {
        "spaces": {
            "living_room": {
                "tonight_remaining": ai_blocks,
                "tomorrow": ai_blocks,
                "daily_plan_summary": "Warmed up 2 degrees.",
            }
        }
    }

    with (
        patch(
            "custom_components.hvac_butler.coordinator.async_read_schedule",
            new=AsyncMock(return_value=full_week),
        ),
        patch(
            "custom_components.hvac_butler.coordinator.async_write_butler_schedule",
            new=AsyncMock(return_value=False),
        ),
        patch.object(coord, "_async_call_ai_task", new=AsyncMock(return_value=ai_resp)),
    ):
        await coord.async_run_nightly_plan(manual=True)

    assert coord.status == "error"
    latest = coord.journal.get_latest_plan()
    assert latest is not None
    sp = latest["spaces"]["living_room"]
    assert sp["changed"] is False
    assert "Schedule write failed" in sp["summary"]
    assert any("Schedule write failed" in n for n in sp["guardrail_notes"])
    # Recorded after_blocks must match baseline (68.0), NOT the unwritten AI blocks (70.0)
    for day_blocks in sp["after_blocks"].values():
        assert day_blocks[0]["data"]["heat_to"] == 68.0


@pytest.mark.asyncio
async def test_ai_task_escalates_json_format_reminder_on_parse_retries(
    hass: HomeAssistant,
) -> None:
    """Malformed JSON retries append an escalating JSON-format reminder, while transport errors do not."""
    from unittest.mock import patch

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={CONF_AI_TASK_ENTITY: "ai_task.test", CONF_SPACES: []},
    )
    entry.add_to_hass(hass)
    coord = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))

    prompts_seen: list[str] = []
    responses = [
        {"data": "not valid json"},
        {"data": "{broken: json"},
        {"data": '{"ok": true}'},
    ]

    async def _fake_ai_service(call: Any) -> dict[str, Any]:
        prompts_seen.append(str(call.data["instructions"]))
        return responses[len(prompts_seen) - 1]

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai_service,
        supports_response=SupportsResponse.ONLY,
    )

    with patch(
        "custom_components.hvac_butler.coordinator.AI_RETRY_DELAYS_SECONDS",
        (0.0, 0.0),
    ):
        res = await coord._async_call_ai_task("test_task", "Base prompt")

    assert res == {"ok": True}
    assert len(prompts_seen) == 3
    assert prompts_seen[0] == "Base prompt"
    assert "IMPORTANT:" in prompts_seen[1]
    assert "CRITICAL:" in prompts_seen[2]

    # Transport errors retry with the unchanged prompt (no JSON-format reminder added)
    transport_prompts: list[str] = []

    async def _fake_transport_flaky(call: Any) -> dict[str, Any]:
        transport_prompts.append(str(call.data["instructions"]))
        if len(transport_prompts) == 1:
            raise RuntimeError("503 Service Unavailable")
        return {"data": '{"recovered": true}'}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_transport_flaky,
        supports_response=SupportsResponse.ONLY,
    )
    with patch(
        "custom_components.hvac_butler.coordinator.AI_RETRY_DELAYS_SECONDS",
        (0.0, 0.0),
    ):
        res2 = await coord._async_call_ai_task("test_task", "Base prompt")

    assert res2 == {"recovered": True}
    assert transport_prompts == ["Base prompt", "Base prompt"]


@pytest.mark.asyncio
async def test_strings_and_en_translation_parity() -> None:
    """strings.json and translations/en.json must remain 100% identical."""
    from pathlib import Path

    base = Path("custom_components/hvac_butler")
    assert (base / "strings.json").read_text(encoding="utf-8") == (
        base / "translations/en.json"
    ).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_spaces_summary_butler_preset_and_status_restore_validation(
    hass: HomeAssistant,
) -> None:
    """Verify supports_butler_preset detection and ButlerStatus validation on sensor restore."""
    from homeassistant.core import State

    from custom_components.hvac_butler.const import ButlerStatus
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.sensor import HvacButlerStatusSensor

    hass.states.async_set(
        "climate.fusion_room",
        "heat_cool",
        {
            "friendly_name": "Fusion Room",
            "preset_mode": "Home",
            "preset_modes": ["Home", "Butler"],
        },
    )
    hass.states.async_set(
        "climate.ecobee_room",
        "heat_cool",
        {
            "friendly_name": "Ecobee Room",
            "preset_mode": "Home",
            "preset_modes": ["Home", "Away"],
        },
    )

    coord = HvacButlerCoordinator(
        hass,
        "preset_and_restore_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {CONF_CLIMATE_ENTITY: "climate.fusion_room"},
                {CONF_CLIMATE_ENTITY: "climate.ecobee_room"},
            ],
        },
    )
    summary = {s["space_id"]: s for s in coord.get_spaces_summary()}
    assert summary["fusion_room"]["supports_butler_preset"] is True
    assert summary["ecobee_room"]["supports_butler_preset"] is False

    sensor = HvacButlerStatusSensor(coord)
    # Invalid / corrupt restored state must not overwrite IDLE
    sensor._restore_from_last_state(State("sensor.hvac_butler_status", "corrupt_state"))
    assert coord.status == ButlerStatus.IDLE
    # Transient in-progress state must not be restored
    sensor._restore_from_last_state(State("sensor.hvac_butler_status", "planning"))
    assert coord.status == ButlerStatus.IDLE
    # Valid terminal status restores cleanly as ButlerStatus
    sensor._restore_from_last_state(State("sensor.hvac_butler_status", "ok"))
    assert coord.status == ButlerStatus.OK


@pytest.mark.asyncio
async def test_intraday_calendar_trigger_while_armed_away_falls_back_to_unoccupied(
    hass: HomeAssistant,
) -> None:
    """When armed_away and a calendar trigger gets malformed AI blocks, structural fallback uses unoccupied baseline."""
    from custom_components.hvac_butler.const import TriggerType
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    occ_blocks = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 70.0, "cool_to": 74.0},
        }
    ]
    unocc_blocks = [
        {
            "from": "00:00:00",
            "to": "24:00:00",
            "data": {"hvac_mode": "heat_cool", "heat_to": 58.0, "cool_to": 82.0},
        }
    ]
    for slug, blks in (
        ("lr_occ", occ_blocks),
        ("lr_unocc", unocc_blocks),
        ("living_room_butler", occ_blocks),
    ):
        collection.data[slug] = {
            "id": slug,
            "name": slug,
            **{d: list(blks) for d in DAYS_OF_WEEK},
        }

    async def _fake_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = str(call.data["entity_id"])
        slug = eid.removeprefix("schedule.")
        item = collection.data.get(slug, {})
        return {eid: {d: item.get(d, []) for d in DAYS_OF_WEEK}}

    hass.services.async_register(
        "schedule",
        "get_schedule",
        _fake_get_schedule,
        supports_response=SupportsResponse.ONLY,
    )

    hass.states.async_set("alarm_control_panel.home", "armed_away")
    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {"current_temperature": 66.0, "preset_mode": "Butler"},
    )

    async def _bad_blocks_ai(call: ServiceCall) -> dict[str, Any]:
        return {
            "data": json.dumps(
                {
                    "spaces": {
                        "living_room": {
                            "schedule_updates": [{"from": "bad", "to": "bad"}],
                            "comfort_boost": None,
                            "intraday_explanation": "Broken proposal.",
                            "watch": {
                                "triggers": [],
                                "recheck_at": (
                                    datetime.now(UTC) + timedelta(hours=2)
                                ).isoformat(),
                                "watching_summary": "Recheck later.",
                            },
                        }
                    }
                }
            )
        }

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _bad_blocks_ai,
        supports_response=SupportsResponse.ONLY,
    )

    coord = HvacButlerCoordinator(
        hass,
        "armed_away_cal_fallback",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.lr_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                    CONF_PRESENCE_SENSORS: [],
                }
            ],
        },
    )
    coord.butler_schedules["living_room"] = "schedule.living_room_butler"
    await coord.journal.async_load()
    await coord.calendar_store.async_load()
    await coord.notebook_store.async_load()

    await coord.async_run_intraday_revision(
        trigger_event={
            "type": TriggerType.CALENDAR_EVENT.value,
            "phase": "start",
            "summary": "Appointment",
        },
        bypass_cooldown=True,
    )
    entry = coord.journal.get_entries(limit=1)[0]
    lr_rec = entry["spaces"]["living_room"]
    assert lr_rec["fallback"] is True
    after_day = next(iter(lr_rec["after_blocks"].values()))
    assert after_day[-1]["data"]["heat_to"] == 58.0
    await coord.async_unload()


@pytest.mark.asyncio
async def test_briefing_emission_time_validation_kicks_back_invalid_values(
    hass: HomeAssistant,
) -> None:
    """Invalid deterministic closed-set fields (e.g., weather slug, scope) are kicked back to the AI for correction."""
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {"friendly_name": "Loft", "preset_mode": "Butler"},
    )

    prompts_seen: list[str] = []
    responses = [
        {
            "reply": "Saved Snowstorm playbook.",
            "ready_to_commit": True,
            "calendar_actions": [],
            "note_actions": [
                {
                    "action": "add",
                    "scope": "playbook",
                    "name": "Snowstorm",
                    "triggers": {"conditions": ["blizzard"]},
                    "text": "Pre-heat ahead of storm.",
                }
            ],
            "question_resolutions": [],
        },
        {
            "reply": "Saved Snowstorm playbook.",
            "ready_to_commit": True,
            "calendar_actions": [],
            "note_actions": [
                {
                    "action": "add",
                    "scope": "playbook",
                    "name": "Snowstorm",
                    "triggers": {"conditions": ["snowy", "snowy-rainy"]},
                    "text": "Pre-heat ahead of storm.",
                }
            ],
            "question_resolutions": [],
        },
    ]

    async def _fake_ai(call: ServiceCall) -> dict[str, Any]:
        prompts_seen.append(str(call.data["instructions"]))
        return {"data": json.dumps(responses.pop(0))}

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_ai,
        supports_response=SupportsResponse.ONLY,
    )

    coord = HvacButlerCoordinator(
        hass,
        "emission_validation_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.loft_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.loft_occ",
                }
            ],
        },
    )
    await coord.calendar_store.async_load()
    await coord.notebook_store.async_load()
    await coord.external_calendars.async_load()

    res = await coord.async_brief_butler(
        [{"role": "user", "content": "Add a Snowstorm playbook for blizzards."}]
    )
    assert len(prompts_seen) == 2
    assert "blizzard" in prompts_seen[1]
    assert "invalid HA weather slug" in prompts_seen[1]
    assert res["note_actions"][0]["triggers"]["conditions"] == ["snowy", "snowy-rainy"]
    await coord.async_unload()


@pytest.mark.asyncio
async def test_timer_coalescing_batches_rechecks_and_calendar_boundary(
    hass: HomeAssistant,
) -> None:
    """Fix 1: Coincident & near-coincident recheck_at + calendar boundaries coalesce into ONE intraday call."""
    from unittest.mock import patch

    from homeassistant.util import dt as dt_util

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
    from custom_components.hvac_butler.watch_manager import SpaceWatchConfig

    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {"space_id": "first_floor", "friendly_name": "First Floor"},
    )
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {"space_id": "loft", "friendly_name": "Loft"},
    )
    hass.states.async_set(
        "climate.office_space",
        "heat_cool",
        {"space_id": "office", "friendly_name": "Office"},
    )

    coord = HvacButlerCoordinator(
        hass,
        "coalesce_timer_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                },
                {
                    CONF_CLIMATE_ENTITY: "climate.loft_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.loft_occ",
                },
                {
                    CONF_CLIMATE_ENTITY: "climate.office_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.office_occ",
                },
            ],
        },
    )
    await coord.journal.async_load()
    await coord.calendar_store.async_load()

    now_utc = datetime.now(UTC)
    now_local = dt_util.as_local(now_utc)
    # Add an uncovered calendar event starting in 10 minutes (within 5m of first_floor's 8m recheck)
    cal_start = (now_local + timedelta(minutes=10)).replace(microsecond=0)
    await coord.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Meet Barbara",
                "description": "Outing",
                "start": cal_start.isoformat(),
                "end": (cal_start + timedelta(hours=2)).isoformat(),
                "all_day": False,
                "spaces": ["office"],
            }
        ],
        now=now_local,
    )

    wm_timers: dict[str, tuple[datetime, Any]] = {}
    coord_timers: list[tuple[datetime, Any]] = []

    def _fake_wm_pit(_h: Any, action: Any, target: datetime) -> Any:
        # Capture latest armed timer by callback defaults
        wm_timers[str(target)] = (target, action)
        return lambda: None

    def _fake_coord_pit(_h: Any, action: Any, target: datetime) -> Any:
        coord_timers.append((target, action))
        return lambda: None

    intraday_calls: list[tuple[dict[str, Any], list[str] | None, bool]] = []

    async def _fake_intraday(
        *,
        trigger_event: dict[str, Any],
        target_space_ids: list[str] | None = None,
        bypass_cooldown: bool = False,
    ) -> bool:
        intraday_calls.append((trigger_event, target_space_ids, bypass_cooldown))
        return True

    with (
        patch(
            "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
            side_effect=_fake_wm_pit,
        ),
        patch(
            "custom_components.hvac_butler.coordinator.async_track_point_in_time",
            side_effect=_fake_coord_pit,
        ),
        patch.object(coord, "async_run_intraday_revision", side_effect=_fake_intraday),
    ):
        coord.watch_manager.configure(
            [
                SpaceWatchConfig("first_floor", [], has_unoccupied_schedule=True),
                SpaceWatchConfig("loft", [], has_unoccupied_schedule=True),
                SpaceWatchConfig("office", [], has_unoccupied_schedule=True),
            ]
        )
        wm_timers.clear()
        # first_floor recheck at +8m, loft recheck at +11m (within 5m window), office at +30m (outside)
        t_ff = now_utc + timedelta(minutes=8)
        t_loft = now_utc + timedelta(minutes=11)
        t_off = now_utc + timedelta(minutes=30)
        coord.watch_manager.install_watch(
            "first_floor",
            {"triggers": [], "recheck_at": t_ff.isoformat(), "watching_summary": "FF"},
            now_utc=now_utc,
        )
        ff_cb = list(wm_timers.values())[-1][1]
        coord.watch_manager.install_watch(
            "loft",
            {
                "triggers": [],
                "recheck_at": t_loft.isoformat(),
                "watching_summary": "Loft",
            },
            now_utc=now_utc,
        )
        loft_cb = list(wm_timers.values())[-1][1]
        coord.watch_manager.install_watch(
            "office",
            {
                "triggers": [],
                "recheck_at": t_off.isoformat(),
                "watching_summary": "Office",
            },
            now_utc=now_utc,
        )
        coord.reschedule_calendar_boundary(after=now_utc)
        assert len(coord_timers) == 1
        cal_cb = coord_timers[0][1]

        # Fire first_floor's recheck at +8m -> sweeps loft (+11m) AND Meet Barbara start (+10m)!
        with patch("custom_components.hvac_butler.coordinator.datetime") as mock_dt:
            mock_dt.now.return_value = t_ff
            mock_dt.fromisoformat = datetime.fromisoformat
            with patch(
                "custom_components.hvac_butler.watch_manager.datetime"
            ) as mock_wm_dt:
                mock_wm_dt.now.return_value = t_ff
                ff_cb(t_ff)
                await hass.async_block_till_done()

        assert len(intraday_calls) == 1
        trig, target_spaces, bypass = intraday_calls[0]
        assert bypass is True
        assert trig["type"] == "calendar_event"
        assert trig["summary"] == "Meet Barbara"
        assert {r["space_id"] for r in trig["coalesced_rechecks"]} == {
            "first_floor",
            "loft",
        }
        assert target_spaces == ["first_floor", "loft", "office"]

        # Swept loft & calendar callbacks must NOT fire a second intraday call
        loft_cb(t_loft)
        cal_cb(dt_util.as_utc(cal_start))
        await hass.async_block_till_done()
        assert len(intraday_calls) == 1

        # Calendar boundary was advanced past the 5m window (to Meet Barbara end)
        assert dt_util.as_local(coord_timers[-1][0]) == cal_start + timedelta(hours=2)

    await coord.async_unload()


@pytest.mark.asyncio
async def test_skip_baked_calendar_boundaries_across_restart_and_wake_on_uncovered(
    hass: HomeAssistant,
) -> None:
    """Fix 3: Calendar events already baked into a valid plan skip boundary wakes (restart-safe); uncovered/modified events still wake."""
    from unittest.mock import patch

    from homeassistant.util import dt as dt_util

    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {"space_id": "living_room", "friendly_name": "Living Room"},
    )
    coord = HvacButlerCoordinator(
        hass,
        "baked_cal_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                }
            ],
        },
    )
    await coord.journal.async_load()
    await coord.calendar_store.async_load()

    now_local = dt_util.now().replace(hour=9, minute=0, second=0, microsecond=0)
    now_utc = dt_util.as_utc(now_local)
    plan_ts = now_local - timedelta(hours=12)  # Last night's 21:00 plan
    ev_created = now_local - timedelta(days=2)
    ev_start = now_local + timedelta(hours=2)
    ev_end = now_local + timedelta(hours=5)

    _, added = await coord.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "WFH Friday",
                "description": "Baked into nightly plan",
                "start": ev_start.isoformat(),
                "end": ev_end.isoformat(),
                "all_day": False,
                "spaces": ["living_room"],
            }
        ],
        now=ev_created,
        valid_space_ids={"living_room"},
    )
    ev_uid = added[0].uid

    # 1. With valid non-heuristic Nightly Plan covering today -> NO boundary timer armed!
    await coord.journal.async_append(
        {
            "timestamp": plan_ts.isoformat(),
            "kind": "plan",
            "status": "ok",
            "heuristic": False,
            "spaces": {"living_room": {"changed": True, "fallback": False}},
        }
    )

    armed: list[datetime] = []
    with patch(
        "custom_components.hvac_butler.coordinator.async_track_point_in_time",
        side_effect=lambda _h, _cb, pt: armed.append(pt) or (lambda: None),
    ):
        with patch("custom_components.hvac_butler.coordinator.datetime") as mock_dt:
            mock_dt.now.return_value = now_utc
            mock_dt.fromisoformat = datetime.fromisoformat
            coord.reschedule_calendar_boundary(after=now_utc)
        assert armed == []

        # Restart simulation: fresh coordinator loads persisted journal + calendar_store -> still 0 boundaries!
        coord_restarted = HvacButlerCoordinator(
            hass,
            "baked_cal_test",
            {
                CONF_NAME: "HVAC Butler",
                CONF_SPACES: [
                    {
                        CONF_CLIMATE_ENTITY: "climate.living_room_space",
                        CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                    }
                ],
            },
        )
        await coord_restarted.journal.async_load()
        await coord_restarted.calendar_store.async_load()
        with patch("custom_components.hvac_butler.coordinator.datetime") as mock_dt:
            mock_dt.now.return_value = now_utc
            mock_dt.fromisoformat = datetime.fromisoformat
            coord_restarted.reschedule_calendar_boundary(after=now_utc)
        assert armed == []
        await coord_restarted.async_unload()

        # 2. Event modified AFTER last plan -> MUST arm boundary wake!
        await coord.calendar_store.async_update_event_times(
            ev_uid,
            start=(ev_start + timedelta(minutes=30)).isoformat(),
            end=ev_end.isoformat(),
            all_day=False,
            now=now_local,
        )
        with patch("custom_components.hvac_butler.coordinator.datetime") as mock_dt:
            mock_dt.now.return_value = now_utc
            mock_dt.fromisoformat = datetime.fromisoformat
            coord.reschedule_calendar_boundary(after=now_utc)
        assert armed == [dt_util.as_utc(ev_start + timedelta(minutes=30))]

        # 3. Heuristic fallback plan does NOT suppress boundary wakes!
        armed.clear()
        coord2 = HvacButlerCoordinator(
            hass,
            "heuristic_cal_test",
            {
                CONF_NAME: "HVAC Butler",
                CONF_SPACES: [
                    {
                        CONF_CLIMATE_ENTITY: "climate.living_room_space",
                        CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                    }
                ],
            },
        )
        coord2.calendar_store = coord.calendar_store
        coord2.journal._entries = [
            {
                "timestamp": (now_local - timedelta(minutes=5)).isoformat(),
                "kind": "plan",
                "status": "fallback",
                "heuristic": True,
                "spaces": {"living_room": {"changed": False, "fallback": False}},
            }
        ]
        coord2.journal._loaded = True
        with patch("custom_components.hvac_butler.coordinator.datetime") as mock_dt:
            mock_dt.now.return_value = now_utc
            mock_dt.fromisoformat = datetime.fromisoformat
            coord2.reschedule_calendar_boundary(after=now_utc)
        assert len(armed) == 1
        await coord2.async_unload()

    await coord.async_unload()


@pytest.mark.asyncio
async def test_optional_recheck_at_installs_silent_safety_ceiling_and_renews_with_zero_ai_calls(
    hass: HomeAssistant,
) -> None:
    """Fix 2: Omitting recheck_at (null) succeeds with 0 remediation retries and renews silently on unchanged lease expiry."""
    from unittest.mock import patch

    collection = FakeScheduleStorageCollection()
    _wire_fake_schedule_storage(hass, collection)

    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "space_id": "living_room",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool"],
            "schedule_editing": False,
        },
    )
    occ_week = _baseline_week(68.0, 74.0)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        return {call.data["entity_id"]: occ_week}

    ai_calls = 0

    async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
        nonlocal ai_calls
        ai_calls += 1
        import re

        m = re.search(r'"now_time": "(\d\d:\d\d:\d\d)"', call.data["instructions"])
        now_str = m.group(1) if m else "10:00:00"
        return {
            "data": json.dumps(
                {
                    "spaces": {
                        "living_room": {
                            "schedule_updates": None,
                            "comfort_boost": None,
                            "intraday_explanation": f"Steady at {now_str}.",
                            "watch": {
                                "triggers": [],
                                "recheck_at": None,
                                "watching_summary": "Relying on active schedule.",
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
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.lr_occ",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                    CONF_PRESENCE_SENSORS: [],
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coord = hass.data[DOMAIN][entry.entry_id]
    with patch(
        "custom_components.hvac_butler.coordinator.async_write_butler_schedule",
        new=AsyncMock(return_value=True),
    ):
        await coord.async_run_manual_intraday(space_id="living_room")
    await hass.async_block_till_done()

    # 1 AI call (no remediation retry!) and watch installed with is_safety_ceiling=True
    assert ai_calls == 1
    watch = coord.watch_manager.get_space_watch("living_room")
    assert watch is not None
    assert watch.is_safety_ceiling is True
    assert watch.triggers == ()

    # When safety ceiling expires with unchanged context -> 0 extra AI calls!
    from custom_components.hvac_butler.const import WatchWakeReason
    from custom_components.hvac_butler.watch_manager import WatchWakeEvent

    await coord._async_handle_lease_expired(
        WatchWakeEvent(
            space_id="living_room",
            reason=WatchWakeReason.LEASE_EXPIRED,
            matched_trigger="safety lease expired",
            watch=watch,
            certainty=coord.watch_manager.get_space_certainty("living_room"),
        )
    )
    assert ai_calls == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_noop_sensor_intraday_does_not_cover_calendar_boundary(
    hass: HomeAssistant,
) -> None:
    """A no-op sensor-triggered Intraday run must not suppress a single-space calendar boundary."""
    from homeassistant.util import dt as dt_util

    from custom_components.hvac_butler.const import (
        ButlerStatus,
        JournalKind,
        TriggerType,
    )
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    hass.states.async_set(
        "climate.office_space",
        "heat_cool",
        {"space_id": "office", "friendly_name": "Office"},
    )
    coord = HvacButlerCoordinator(
        hass,
        "cal_coverage_noop_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.office_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.office_occ",
                }
            ],
        },
    )
    await coord.journal.async_load()
    await coord.calendar_store.async_load()

    now_utc = datetime.now(UTC)
    now_local = dt_util.as_local(now_utc)
    ev_created = now_local - timedelta(hours=2)
    cal_start = (now_local + timedelta(hours=1)).replace(microsecond=0)
    await coord.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Office Call",
                "description": "Keep office comfortable",
                "start": cal_start.isoformat(),
                "end": (cal_start + timedelta(hours=1)).isoformat(),
                "all_day": False,
                "spaces": {"office": "Occupied"},
            }
        ],
        now=ev_created,
    )
    ev = coord.calendar_store.events[0]
    boundary_utc = dt_util.as_utc(cal_start)
    run_ts = (now_local - timedelta(minutes=15)).isoformat()

    # 1. No-op watch_triggered Intraday does NOT cover the event
    await coord.journal.async_append(
        {
            "kind": JournalKind.INTRADAY.value,
            "status": ButlerStatus.OK.value,
            "heuristic": False,
            "timestamp": run_ts,
            "trigger": {"type": TriggerType.WATCH_TRIGGERED.value},
            "spaces": {"office": {"changed": False, "fallback": False}},
        }
    )
    assert coord._is_calendar_boundary_covered(ev, boundary_utc, now_utc) is False

    # 2. A calendar_event Intraday (even no-op) DOES cover the event
    await coord.journal.async_append(
        {
            "kind": JournalKind.INTRADAY.value,
            "status": ButlerStatus.OK.value,
            "heuristic": False,
            "timestamp": run_ts,
            "trigger": {"type": TriggerType.CALENDAR_EVENT.value},
            "spaces": {"office": {"changed": False, "fallback": False}},
        }
    )
    assert coord._is_calendar_boundary_covered(ev, boundary_utc, now_utc) is True

    # 3. A sensor-triggered Intraday that actually changed the schedule DOES cover it
    coord.journal._entries.clear()
    await coord.journal.async_append(
        {
            "kind": JournalKind.INTRADAY.value,
            "status": ButlerStatus.OK.value,
            "heuristic": False,
            "timestamp": run_ts,
            "trigger": {"type": TriggerType.WATCH_TRIGGERED.value},
            "spaces": {"office": {"changed": True, "fallback": False}},
        }
    )
    assert coord._is_calendar_boundary_covered(ev, boundary_utc, now_utc) is True
    await coord.async_unload()
