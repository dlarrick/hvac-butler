"""Tests for WatchManager hygiene, on-demand HA Area resolution, anti-spam & baseline edits."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import (
    HassJob,
    HassJobType,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
)
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.const import (
    CONF_AI_TASK_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    DAYS_OF_WEEK,
    MODE_OCCUPIED,
    ButlerStatus,
    TriggerType,
    WatchWakeReason,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.guardrails import GuardrailConfig
from custom_components.hvac_butler.heuristics import build_heuristic_intraday_revision
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    SpaceIntradayContext,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock
from custom_components.hvac_butler.watch_manager import (
    SpaceWatchConfig,
    WatchManager,
    WatchWakeEvent,
)


@pytest.mark.asyncio
async def test_watch_manager_on_demand_area_resolution_and_registry_lifecycle(
    hass: HomeAssistant,
) -> None:
    """HA Area members and registry listeners are attached only while an AreaTrigger is active."""
    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    lr_area = area_reg.async_create("Living Room")
    entry_cfg = MockConfigEntry(domain="test_dev", data={})
    entry_cfg.add_to_hass(hass)
    tv_device = dev_reg.async_get_or_create(
        config_entry_id=entry_cfg.entry_id,
        identifiers={("test_dev", "apple_tv_1")},
        name="Living Room Apple TV",
    )
    dev_reg.async_update_device(tv_device.id, area_id=lr_area.id)

    lamp_ent = ent_reg.async_get_or_create(
        Platform.LIGHT, "test_dev", "lr_lamp", suggested_object_id="lr_reading_lamp"
    )
    ent_reg.async_update_entity(lamp_ent.entity_id, area_id=lr_area.id)

    tv_ent = ent_reg.async_get_or_create(
        Platform.MEDIA_PLAYER,
        "test_dev",
        "lr_tv",
        suggested_object_id="lr_apple_tv",
        device_id=tv_device.id,
    )
    disabled_ent = ent_reg.async_get_or_create(
        Platform.LIGHT, "test_dev", "lr_disabled", suggested_object_id="lr_old_bulb"
    )
    ent_reg.async_update_entity(
        disabled_ent.entity_id,
        area_id=lr_area.id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    hass.states.async_set(
        "binary_sensor.ecobee_ff",
        "off",
        {"device_class": BinarySensorDeviceClass.OCCUPANCY},
    )
    hass.states.async_set(lamp_ent.entity_id, "off", {"friendly_name": "Reading Lamp"})
    hass.states.async_set(tv_ent.entity_id, "idle", {"friendly_name": "Apple TV"})
    hass.states.async_set(disabled_ent.entity_id, "on")
    hass.states.async_set("lock.front_door", "locked")
    hass.states.async_set("group.loft_lamps", "off")

    with patch(
        "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
        return_value=lambda: None,
    ):
        mgr = WatchManager(hass, lambda _w: None, get_alarm_state=lambda: "disarmed")
        watched = mgr.configure(
            [
                SpaceWatchConfig(
                    space_id="first_floor",
                    sensors=["binary_sensor.ecobee_ff"],
                    has_unoccupied_schedule=True,
                )
            ]
        )
        # Default watch without AreaTrigger: only configured sensor watched, zero registry listeners
        assert watched == frozenset({"binary_sensor.ecobee_ff"})
        assert mgr._registry_unsubs == []

        # Arbitrary HA entities (lock.*, group.*) and HA Areas can be watched on demand
        res = mgr.install_watch(
            "first_floor",
            {
                "triggers": [
                    {"area": lr_area.id, "domain": "light", "condition": "any_on"},
                    {
                        "area": lr_area.id,
                        "domain": "media_player",
                        "condition": "any_on",
                    },
                    {"entity": "lock.front_door", "state": "unlocked"},
                    {"entity": "group.loft_lamps", "state": "on"},
                ],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Watch LR area lights/TV, front lock, and loft group",
            },
        )
        assert res is not None
        assert res.warnings == ()
        assert len(mgr._registry_unsubs) == 3
        assert lamp_ent.entity_id in mgr._watched_entities
        assert tv_ent.entity_id in mgr._watched_entities
        assert "lock.front_door" in mgr._watched_entities
        assert "group.loft_lamps" in mgr._watched_entities
        assert disabled_ent.entity_id not in mgr._watched_entities

        # Live wake context includes active AreaTrigger entities
        sensor_states = mgr.get_space_sensor_states("first_floor")
        assert lamp_ent.entity_id in sensor_states
        assert tv_ent.entity_id in sensor_states

        # Adding an already-subscribed entity into the watched area triggers re-evaluation
        extra_lamp = ent_reg.async_get_or_create(
            Platform.LIGHT, "test_dev", "hall_lamp", suggested_object_id="hall_lamp"
        )
        hass.states.async_set(extra_lamp.entity_id, "on")
        mgr.install_watch(
            "first_floor",
            {
                "triggers": [
                    {"area": lr_area.id, "domain": "light", "condition": "any_on"},
                    {"entity": extra_lamp.entity_id, "state": "off"},
                ],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Watch LR lights + hall lamp",
            },
        )
        ent_reg.async_update_entity(extra_lamp.entity_id, area_id=lr_area.id)
        scheduled: list[str] = []
        with patch.object(
            mgr, "_schedule_coalesced_eval", side_effect=scheduled.append
        ):
            mgr.refresh_area_watches()
        assert scheduled == ["first_floor"]

        # Replacing watch with entity-only watch detaches registry listeners cleanly
        mgr.install_watch(
            "first_floor",
            {
                "triggers": [{"entity": "group.loft_lamps", "state": "on"}],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Watch loft group only",
            },
        )
        assert mgr._registry_unsubs == []
        assert lamp_ent.entity_id not in mgr._watched_entities
        assert "group.loft_lamps" in mgr._watched_entities
        mgr.clear()


@pytest.mark.asyncio
async def test_watch_manager_burst_coalescing_unavailable_grace_and_recovery(
    hass: HomeAssistant,
) -> None:
    """5s burst coalescing merges multi-bulb changes; 1h unavailable grace holds last state & evals recovery."""
    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)
    lr = area_reg.async_create("Living Room")
    l1 = ent_reg.async_get_or_create(
        Platform.LIGHT, "t", "l1", suggested_object_id="lr_1"
    )
    l2 = ent_reg.async_get_or_create(
        Platform.LIGHT, "t", "l2", suggested_object_id="lr_2"
    )
    ent_reg.async_update_entity(l1.entity_id, area_id=lr.id)
    ent_reg.async_update_entity(l2.entity_id, area_id=lr.id)

    hass.states.async_set(l1.entity_id, "off")
    hass.states.async_set(l2.entity_id, "off")
    hass.states.async_set(
        "binary_sensor.ecobee_ff", "on", {"device_class": "occupancy"}
    )

    wakes: list[WatchWakeEvent] = []
    scheduled_timers: list[tuple[float, Any]] = []

    def _fake_call_later(_h, delay, action):
        scheduled_timers.append((delay, action))
        return lambda: None

    with (
        patch(
            "custom_components.hvac_butler.watch_manager.async_call_later",
            side_effect=_fake_call_later,
        ),
        patch(
            "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
            return_value=lambda: None,
        ),
    ):
        mgr = WatchManager(
            hass,
            wakes.append,
            get_alarm_state=lambda: "disarmed",
        )
        mgr.configure(
            [
                SpaceWatchConfig(
                    space_id="first_floor",
                    sensors=["binary_sensor.ecobee_ff"],
                    has_unoccupied_schedule=True,
                )
            ]
        )
        mgr.install_watch(
            "first_floor",
            {
                "triggers": [
                    {"area": lr.id, "domain": "light", "condition": "any_on"},
                    {"entity": "binary_sensor.ecobee_ff", "state": "off"},
                ],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Watch LR lights and Ecobee",
            },
        )

        # 1. Burst: both lights turn ON via real HA state machine -> only ONE 5s coalesce timer!
        scheduled_timers.clear()
        hass.states.async_set(l1.entity_id, "on")
        hass.states.async_set(l2.entity_id, "on")
        await hass.async_block_till_done()
        assert len(scheduled_timers) == 1
        assert scheduled_timers[0][0] == 5.0

        # Fire the 5s coalesce callback -> wakes ONCE!
        scheduled_timers.pop(0)[1](datetime.now(UTC))
        assert len(wakes) == 1
        assert wakes[0].reason == WatchWakeReason.TRIGGER

        # 2. Turn lights off and drain coalesce, then drop Ecobee to unavailable -> 1h grace holds "on"
        wakes.clear()
        hass.states.async_set(l1.entity_id, "off")
        hass.states.async_set(l2.entity_id, "off")
        await hass.async_block_till_done()
        scheduled_timers.pop(0)[1](datetime.now(UTC))
        scheduled_timers.clear()

        hass.states.async_set(
            "binary_sensor.ecobee_ff", "unavailable", {"device_class": "occupancy"}
        )
        await hass.async_block_till_done()
        assert len(scheduled_timers) == 1
        assert scheduled_timers[0][0] == 3600.0
        # During grace window, snapshot STILL holds "on" (no false vacancy!)
        states_during = mgr.get_space_sensor_states("first_floor")
        assert states_during["binary_sensor.ecobee_ff"]["state"] == "on"
        assert states_during["binary_sensor.ecobee_ff"]["unavailable_grace"] is True

        # 3. Grace timer expires -> effective state flips to unavailable & unavailable_grace clears
        grace_cb = scheduled_timers.pop(0)[1]
        grace_cb(datetime.now(UTC))
        states_after = mgr.get_space_sensor_states("first_floor")
        assert states_after["binary_sensor.ecobee_ff"]["state"] == "unavailable"
        assert "unavailable_grace" not in states_after["binary_sensor.ecobee_ff"]
        scheduled_timers.pop(0)[1](datetime.now(UTC))
        scheduled_timers.clear()

        # 4. Sensor recovers unavailable -> off: ALWAYS schedules evaluation & fires trigger!
        hass.states.async_set(
            "binary_sensor.ecobee_ff", "off", {"device_class": "occupancy"}
        )
        await hass.async_block_till_done()
        assert len(scheduled_timers) == 1
        scheduled_timers.pop(0)[1](datetime.now(UTC))
        assert len(wakes) == 1
        assert len(mgr._hygiene["binary_sensor.ecobee_ff"].transitions) >= 1
        assert (
            mgr.get_space_sensor_states("first_floor")["binary_sensor.ecobee_ff"][
                "for_minutes"
            ]
            == 0
        )
        mgr.clear()


@pytest.mark.asyncio
async def test_already_satisfied_watch_suppressed_with_warning(
    hass: HomeAssistant,
) -> None:
    """Installing a watch with an already-true trigger suppresses it and records a back-channel warning."""
    hass.states.async_set("person.alissa", "home")
    hass.states.async_set("light.lr_lamp", "off")
    wakes: list[WatchWakeEvent] = []

    with patch(
        "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
        return_value=lambda: None,
    ):
        mgr = WatchManager(
            hass,
            wakes.append,
            get_alarm_state=lambda: "disarmed",
        )
        mgr.configure(
            [
                SpaceWatchConfig(
                    space_id="first_floor",
                    sensors=[],
                    has_unoccupied_schedule=True,
                )
            ]
        )
        res = mgr.install_watch(
            "first_floor",
            {
                "triggers": [
                    {"entity": "person.alissa", "state": "home"},  # ALREADY TRUE!
                    {"entity": "light.lr_lamp", "state": "on"},  # Not true yet
                ],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Check arrival",
            },
        )
        assert res is not None
        assert len(res.watch.triggers) == 1
        assert any("already satisfied" in w for w in res.warnings)
        assert mgr.get_previous_watch_warnings("first_floor") == res.warnings
        assert wakes == []
        mgr.clear()


@pytest.mark.asyncio
async def test_anti_spam_lease_renewal_and_ai_failure_retry(
    hass: HomeAssistant,
) -> None:
    """Unchanged safety-lease expiry renews silently (0 AI calls); indoor temp drift >= 2F wakes AI."""
    week_payload = {
        day: [
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {"hvac_mode": "heat_cool", "heat_to": 68.0, "cool_to": 74.0},
            }
        ]
        for day in DAYS_OF_WEEK
    }

    async def _get_sched(call: ServiceCall) -> dict[str, Any]:
        return {call.data["entity_id"]: week_payload}

    hass.services.async_register(
        "schedule", "get_schedule", _get_sched, supports_response=SupportsResponse.ONLY
    )
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "space_id": "first_floor",
            "friendly_name": "First Floor Space",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool"],
        },
    )
    hass.states.async_set(
        "weather.home", "cloudy", {"temperature": 40.0, "wind_speed": 5.0}
    )
    hass.states.async_set(
        "binary_sensor.ecobee_ff", "off", {"device_class": "occupancy"}
    )

    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {"space_id": "first_floor", "friendly_name": "First Floor Space"},
    )
    coordinator = HvacButlerCoordinator(
        hass,
        "anti_spam_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                    CONF_PRESENCE_SENSORS: ["binary_sensor.ecobee_ff"],
                }
            ],
        },
    )
    coordinator.butler_schedules["first_floor"] = "schedule.first_floor_butler"
    coordinator.watch_manager.configure(
        [
            SpaceWatchConfig(
                space_id="first_floor",
                sensors=["binary_sensor.ecobee_ff"],
                has_unoccupied_schedule=True,
            )
        ]
    )

    # Seed an initial successful AI fingerprint via Nightly Plan
    ai_calls = 0

    async def _fake_ai(_name: str, _prompt: str, **_kw: Any) -> dict[str, Any]:
        nonlocal ai_calls
        ai_calls += 1
        return {
            "spaces": {
                "first_floor": {
                    "tonight_remaining": week_payload["monday"],
                    "tomorrow": week_payload["monday"],
                    "daily_plan_summary": "Baseline.",
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "No change.",
                }
            }
        }

    coordinator._async_call_ai_task = _fake_ai  # type: ignore[method-assign]
    with patch(
        "custom_components.hvac_butler.coordinator.async_write_butler_schedule",
        new=AsyncMock(return_value=True),
    ):
        await coordinator.async_run_nightly_plan(manual=True)
    assert ai_calls == 1
    assert "first_floor" in coordinator._last_ai_fingerprint_by_space

    # 1. Safety lease expires with only 0.5F temp wobble -> 0 AI calls, silently renewed!
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "space_id": "first_floor",
            "friendly_name": "First Floor Space",
            "current_temperature": 68.5,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool"],
        },
    )
    watch = coordinator.watch_manager.get_space_watch("first_floor")
    assert watch is not None
    wake_ev = WatchWakeEvent(
        space_id="first_floor",
        reason=WatchWakeReason.LEASE_EXPIRED,
        matched_trigger="safety lease expired",
        watch=watch,
        certainty=coordinator.watch_manager.get_space_certainty("first_floor"),
    )
    await coordinator._async_handle_lease_expired(wake_ev)
    assert ai_calls == 1  # ZERO extra AI calls!

    # 2. Indoor temp drifts by 2.5F (>= 2.0F threshold) -> MUST wake AI!
    hass.states.async_set(
        "climate.first_floor_space",
        "heat_cool",
        {
            "space_id": "first_floor",
            "friendly_name": "First Floor Space",
            "current_temperature": 65.5,
            "preset_mode": "Butler",
            "hvac_modes": ["heat_cool"],
        },
    )
    watch2 = coordinator.watch_manager.get_space_watch("first_floor")
    assert watch2 is not None
    wake_ev2 = WatchWakeEvent(
        space_id="first_floor",
        reason=WatchWakeReason.LEASE_EXPIRED,
        matched_trigger="safety lease expired",
        watch=watch2,
        certainty=coordinator.watch_manager.get_space_certainty("first_floor"),
    )
    await coordinator._async_handle_lease_expired(wake_ev2)
    assert ai_calls == 2
    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_debounced_baseline_schedule_edit_detection(
    hass: HomeAssistant,
) -> None:
    """Edits to occupied/unoccupied schedules debounce across quiet cycle & respect edit lock."""
    occ_temp = {"ff": 68.0, "loft": 67.0}

    def _make_week(temp: float) -> dict[str, Any]:
        return {
            day: [
                {
                    "from": "00:00:00",
                    "to": "24:00:00",
                    "data": {
                        "hvac_mode": "heat_cool",
                        "heat_to": temp,
                        "cool_to": 75.0,
                    },
                }
            ]
            for day in DAYS_OF_WEEK
        }

    async def _get_sched(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if eid == "schedule.ff_occ":
            return {eid: _make_week(occ_temp["ff"])}
        if eid == "schedule.loft_occ":
            return {eid: _make_week(occ_temp["loft"])}
        return {eid: _make_week(60.0)}

    hass.services.async_register(
        "schedule", "get_schedule", _get_sched, supports_response=SupportsResponse.ONLY
    )
    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {
            "space_id": "first_floor",
            "friendly_name": "First Floor",
            "schedule_editing": False,
        },
    )
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {"space_id": "loft", "friendly_name": "Loft", "schedule_editing": False},
    )

    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {"space_id": "first_floor", "friendly_name": "First Floor Space"},
    )
    coordinator = HvacButlerCoordinator(
        hass,
        "baseline_edit_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.ff_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                },
                {
                    CONF_CLIMATE_ENTITY: "climate.loft_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.loft_occ",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                },
            ],
        },
    )
    coordinator.async_replan_and_reconcile = AsyncMock()
    await coordinator._async_seed_baseline_fingerprints()

    # Poll 1: No changes -> no re-plan
    assert await coordinator.async_check_baseline_schedule_edits() == []
    coordinator.async_replan_and_reconcile.assert_not_awaited()

    # User edits First Floor occupied schedule (68 -> 70) -> marked dirty, waits 1 quiet cycle
    occ_temp["ff"] = 70.0
    assert await coordinator.async_check_baseline_schedule_edits() == []
    coordinator.async_replan_and_reconcile.assert_not_awaited()

    # Before quiet cycle settles, user also edits Loft (67 -> 69) -> still changing, waits!
    occ_temp["loft"] = 69.0
    assert await coordinator.async_check_baseline_schedule_edits() == []
    coordinator.async_replan_and_reconcile.assert_not_awaited()

    # While schedule_editing lock is active on Loft -> defers!
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {"space_id": "loft", "friendly_name": "Loft", "schedule_editing": True},
    )
    assert await coordinator.async_check_baseline_schedule_edits() == []
    coordinator.async_replan_and_reconcile.assert_not_awaited()

    # Lock clears and both edits are quiet -> triggers ONE combined replan + reconcile!
    hass.states.async_set(
        "climate.loft_space",
        "heat_cool",
        {"space_id": "loft", "friendly_name": "Loft", "schedule_editing": False},
    )
    changed = await coordinator.async_check_baseline_schedule_edits()
    assert changed == ["first_floor", "loft"]
    coordinator.async_replan_and_reconcile.assert_awaited_once()
    trig = coordinator.async_replan_and_reconcile.call_args.kwargs["trigger_event"]
    assert trig["type"] == TriggerType.BASELINE_SCHEDULE_CHANGED.value
    assert trig["spaces"] == ["first_floor", "loft"]

    # Subsequent quiet poll -> 0 re-plans
    assert await coordinator.async_check_baseline_schedule_edits() == []
    assert coordinator.async_replan_and_reconcile.await_count == 1
    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_real_event_loop_callback_execution_on_watch_manager(
    hass: HomeAssistant,
) -> None:
    """Regression test: WatchManager timers MUST be @callback so HA runs them on the event loop."""
    hass.states.async_set(
        "binary_sensor.kitchen_occ", "off", {"device_class": "occupancy"}
    )
    wakes: list[WatchWakeEvent] = []
    mgr = WatchManager(
        hass,
        wakes.append,
        get_alarm_state=lambda: "disarmed",
    )
    mgr.configure(
        [
            SpaceWatchConfig(
                space_id="first_floor",
                sensors=["binary_sensor.kitchen_occ"],
                has_unoccupied_schedule=True,
            )
        ]
    )
    mgr.install_watch(
        "first_floor",
        {
            "triggers": [{"entity": "binary_sensor.kitchen_occ", "state": "on"}],
            "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            "watching_summary": "Watch kitchen",
        },
    )
    with patch(
        "custom_components.hvac_butler.watch_manager.STATE_CHANGE_COALESCE_PERIOD",
        timedelta(seconds=0.01),
    ):
        hass.states.async_set(
            "binary_sensor.kitchen_occ", "on", {"device_class": "occupancy"}
        )
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

    assert len(wakes) == 1
    assert wakes[0].reason == WatchWakeReason.TRIGGER
    assert HassJob(mgr.evaluate_space).job_type == HassJobType.Callback
    mgr.clear()


@pytest.mark.asyncio
async def test_all_satisfied_triggers_fail_open_and_wattage_wobble_ignored(
    hass: HomeAssistant,
) -> None:
    """All-satisfied triggers revert to default watch; wattage jitter stays silent and preserves anti-spam."""
    hass.states.async_set("person.alissa", "home")
    hass.states.async_set(
        "binary_sensor.ecobee_ff", "off", {"device_class": "occupancy"}
    )
    hass.states.async_set(
        "sensor.tv_power", "84.0", {"device_class": SensorDeviceClass.POWER}
    )

    scheduled: list[tuple[float, Any]] = []
    with (
        patch(
            "custom_components.hvac_butler.watch_manager.async_call_later",
            side_effect=lambda _h, d, a: scheduled.append((d, a)) or (lambda: None),
        ),
        patch(
            "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
            return_value=lambda: None,
        ),
    ):
        mgr = WatchManager(
            hass,
            lambda _w: None,
            get_alarm_state=lambda: "disarmed",
        )
        mgr.configure(
            [
                SpaceWatchConfig(
                    space_id="first_floor",
                    sensors=["binary_sensor.ecobee_ff"],
                    has_unoccupied_schedule=True,
                )
            ]
        )

        # 1. All AI triggers already satisfied -> fails open to default watch (never triggers=())
        res_all_sat = mgr.install_watch(
            "first_floor",
            {
                "triggers": [{"entity": "person.alissa", "state": "home"}],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=8)).isoformat(),
                "watching_summary": "Bad already-true watch",
            },
        )
        assert res_all_sat is not None
        assert res_all_sat.used_fallback is True
        assert res_all_sat.watch.is_default is True
        assert len(res_all_sat.watch.triggers) == 1
        assert any("reverted to default" in w for w in res_all_sat.warnings)

        # 2. Numeric-only wattage wobble (84.0 -> 84.4 -> 83.7W, all >40W) causes 0 evals & 0 signature drift
        mgr.install_watch(
            "first_floor",
            {
                "triggers": [
                    {"entity": "sensor.tv_power", "below": 15.0, "for_minutes": 5}
                ],
                "recheck_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                "watching_summary": "Hold while TV stays on",
            },
        )
        sig_before = mgr.get_watched_state_signature("first_floor")
        scheduled.clear()
        hass.states.async_set(
            "sensor.tv_power", "84.4", {"device_class": SensorDeviceClass.POWER}
        )
        hass.states.async_set(
            "sensor.tv_power", "83.7", {"device_class": SensorDeviceClass.POWER}
        )
        await hass.async_block_till_done()
        assert scheduled == []  # ZERO spurious 5s evals on wattage wobble!
        assert mgr.get_watched_state_signature("first_floor") == sig_before
        assert (
            "recent_transitions"
            not in mgr.get_space_sensor_states("first_floor")["sensor.tv_power"]
        )
        mgr.clear()


@pytest.mark.asyncio
async def test_midnight_rollover_anti_spam_and_cooldown_never_unwatches_space(
    hass: HomeAssistant,
) -> None:
    """Midnight rollover into Nightly-planned tomorrow stays silent; cooldown defers without unarming."""
    mon_blocks = [
        ScheduleBlock(0, 1320, "heat_cool", 68.0, 74.0),
        ScheduleBlock(1320, 1440, "heat_cool", 60.0, 76.0),
    ]
    tue_blocks = [
        ScheduleBlock(0, 390, "heat_cool", 60.0, 76.0),
        ScheduleBlock(390, 1440, "heat_cool", 68.0, 74.0),
    ]
    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {"space_id": "first_floor", "friendly_name": "First Floor Space"},
    )
    coordinator = HvacButlerCoordinator(
        hass,
        "midnight_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.ff_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                }
            ],
        },
    )
    coordinator.watch_manager.configure(
        [
            SpaceWatchConfig(
                space_id="first_floor", sensors=[], has_unoccupied_schedule=True
            )
        ]
    )
    now_utc = datetime.now(UTC)
    mon_night_utc = datetime(
        2026, 12, 15, 6, 30, tzinfo=UTC
    )  # 22:30 PST Mon (in 60F block)
    tue_early_utc = datetime(
        2026, 12, 15, 8, 5, tzinfo=UTC
    )  # 00:05 PST Tue (in 60F block)

    # 1. Nightly Plan recorded Monday + Tuesday planned schedules -> Tuesday 00:05 matches cleanly!
    prev_fp = coordinator._build_space_fingerprint(
        space_id="first_floor",
        current_day="monday",
        unsliced_today_blocks=mon_blocks,
        alarm_state="disarmed",
        calendar_events=[],
        indoor_temp=65.0,
        outdoor_temp=35.0,
        now_utc=mon_night_utc,
        planned_tomorrow=("tuesday", tue_blocks),
    )
    curr_fp_tue = coordinator._build_space_fingerprint(
        space_id="first_floor",
        current_day="tuesday",
        unsliced_today_blocks=tue_blocks,
        alarm_state="disarmed",
        calendar_events=[],
        indoor_temp=65.2,
        outdoor_temp=34.0,
        now_utc=tue_early_utc,
    )
    assert (
        coordinator._is_fingerprint_materially_unchanged(prev_fp, curr_fp_tue) is True
    )

    # Seamless 22:00-24:00 (60F) -> 00:00-06:30 (60F) skips 00:00 seam and targets 06:30 tomorrow!
    mon_2230 = datetime(2026, 12, 14, 22, 30, tzinfo=UTC)
    next_bnd = coordinator._next_schedule_boundary_utc(
        mon_blocks, mon_2230, tomorrow_blocks=tue_blocks
    )
    assert next_bnd == datetime(2026, 12, 15, 6, 30, tzinfo=UTC)

    # DST fall-back night: 2026-10-31 22:30 EDT (UTC-4) -> 2026-11-01 06:30 EST (UTC-5 = 11:30Z)
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    dst_eve = datetime(2026, 10, 31, 22, 30, tzinfo=ny)
    dst_next = coordinator._next_schedule_boundary_utc(
        mon_blocks, dst_eve, tomorrow_blocks=tue_blocks
    )
    assert dst_next == datetime(2026, 11, 1, 11, 30, tzinfo=UTC)

    # DST repeated hour (fold=1): 01:15 EST -> 01:30 block boundary must resolve to 06:30Z (not 05:30Z past)
    fallback_blocks = [
        ScheduleBlock(0, 90, "heat_cool", 60.0, 76.0),
        ScheduleBlock(90, 1440, "heat_cool", 68.0, 74.0),
    ]
    dst_fold1 = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)
    dst_repeated = coordinator._next_schedule_boundary_utc(fallback_blocks, dst_fold1)
    assert dst_repeated == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)

    # 2. LEASE_EXPIRED while in intraday cooldown -> defers cleanly rather than unarming!
    coordinator._last_intraday_by_space["first_floor"] = now_utc
    watch = coordinator.watch_manager.get_space_watch("first_floor")
    assert watch is not None
    rt = coordinator.watch_manager._spaces["first_floor"]
    if rt.timer_cancel is not None:
        rt.timer_cancel()
        rt.timer_cancel = None
    wake_ev = WatchWakeEvent(
        space_id="first_floor",
        reason=WatchWakeReason.LEASE_EXPIRED,
        matched_trigger="safety lease expired",
        watch=watch,
        certainty=coordinator.watch_manager.get_space_certainty("first_floor"),
    )
    await coordinator._async_handle_lease_expired(wake_ev)
    assert "first_floor" in coordinator._deferred_cancels
    await coordinator.async_unload()


@pytest.mark.asyncio
async def test_baseline_edit_transient_read_error_and_replan_error_retry(
    hass: HomeAssistant,
) -> None:
    """Transient read failure never commits a dirty baseline; failed replan retries on next poll."""
    state_cfg = {"temp": 68.0, "fail_read": False}

    async def _get_sched(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        if state_cfg["fail_read"]:
            return {eid: {day: [] for day in DAYS_OF_WEEK}}
        return {
            eid: {
                day: [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "data": {
                            "hvac_mode": "heat_cool",
                            "heat_to": state_cfg["temp"],
                            "cool_to": 75.0,
                        },
                    }
                ]
                for day in DAYS_OF_WEEK
            }
        }

    hass.services.async_register(
        "schedule", "get_schedule", _get_sched, supports_response=SupportsResponse.ONLY
    )
    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {"space_id": "first_floor", "schedule_editing": False},
    )
    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {"space_id": "first_floor", "friendly_name": "First Floor Space"},
    )
    coordinator = HvacButlerCoordinator(
        hass,
        "baseline_err_test",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.ff_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                }
            ],
        },
    )
    await coordinator._async_seed_baseline_fingerprints()

    # Edit baseline (68 -> 70) -> Poll 1 marks dirty
    state_cfg["temp"] = 70.0
    assert await coordinator.async_check_baseline_schedule_edits() == []

    # Poll 2 has transient read failure -> MUST NOT prematurely fire replan!
    coordinator.async_replan_and_reconcile = AsyncMock()
    state_cfg["fail_read"] = True
    assert await coordinator.async_check_baseline_schedule_edits() == []
    coordinator.async_replan_and_reconcile.assert_not_awaited()

    # Poll 3 succeeds reading, replan fails with ERROR -> dirty state preserved for retry!
    state_cfg["fail_read"] = False

    async def _err_replan(**_kw: Any) -> None:
        coordinator.status = ButlerStatus.ERROR

    coordinator.async_replan_and_reconcile = AsyncMock(side_effect=_err_replan)
    assert await coordinator.async_check_baseline_schedule_edits() == []
    assert "first_floor" in coordinator._dirty_baseline_spaces

    # Poll 4 succeeds -> commits and clears dirty!
    async def _ok_replan(**_kw: Any) -> None:
        coordinator.status = ButlerStatus.OK

    coordinator.async_replan_and_reconcile = AsyncMock(side_effect=_ok_replan)
    assert await coordinator.async_check_baseline_schedule_edits() == ["first_floor"]
    assert "first_floor" not in coordinator._dirty_baseline_spaces
    await coordinator.async_unload()


def test_heuristics_unavailable_sensor_never_triggers_false_setback() -> None:
    """Under AI outage, an unavailable vacancy sensor must never shift a space to unoccupied."""
    occ = [ScheduleBlock(600, 1440, "heat_cool", 68.0, 74.0)]
    unocc = [ScheduleBlock(600, 1440, "heat_cool", 58.0, 82.0)]
    ctx = IntradayPlanContext(
        timestamp_iso="2026-12-14T12:00:00-05:00",
        current_day="monday",
        now_time="12:00:00",
        trigger_event={"type": "manual_intraday"},
        current_weather={"temperature": 35.0},
        current_alarm_state="disarmed",
        spaces=[
            SpaceIntradayContext(
                space_id="first_floor",
                name="First Floor",
                default_mode="occupied",
                current_temp=68.0,
                active_preset="Butler",
                occupied_remaining=occ,
                unoccupied_remaining=unocc,
                current_butler_remaining=occ,
                presence_sensors={
                    "binary_sensor.ecobee_ff": {
                        "state": "unavailable",
                        "profile": "occupancy_slow",
                    }
                },
            )
        ],
    )
    res = build_heuristic_intraday_revision(ctx, GuardrailConfig())
    assert res["spaces"]["first_floor"]["schedule_updates"] is None


@pytest.mark.asyncio
async def test_sweep_due_rechecks_cancels_timers_skips_safety_ceilings_and_blocks_stale_callbacks(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """sweep_due_rechecks coalesces near-due explicit rechecks, ignores safety ceilings, and invalidates stale timer callbacks."""
    wakes: list[WatchWakeEvent] = []
    armed_timers: list[tuple[datetime, Any]] = []
    cancelled_count = 0

    def _fake_pit(_hass: Any, action: Any, target: datetime) -> Any:
        armed_timers.append((target, action))

        def _cancel() -> None:
            nonlocal cancelled_count
            cancelled_count += 1

        return _cancel

    now_utc = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    freezer.move_to(now_utc)

    with patch(
        "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
        side_effect=_fake_pit,
    ):
        mgr = WatchManager(hass, wakes.append, get_alarm_state=lambda: "disarmed")
        mgr.configure(
            [
                SpaceWatchConfig("s1", [], has_unoccupied_schedule=True),
                SpaceWatchConfig("s2", [], has_unoccupied_schedule=True),
                SpaceWatchConfig("s3", [], has_unoccupied_schedule=True),
                SpaceWatchConfig("s4", [], has_unoccupied_schedule=True),
            ]
        )
        armed_timers.clear()
        cancelled_count = 0

        # s1: explicit recheck in 10m; s2: explicit recheck in 12m (within 5m window of s1);
        # s3: safety ceiling (recheck_at=None) in 2m; s4: explicit recheck in 25m (outside window).
        mgr.install_watch(
            "s1",
            {
                "triggers": [],
                "recheck_at": (now_utc + timedelta(minutes=10)).isoformat(),
                "watching_summary": "s1 check",
            },
            now_utc=now_utc,
        )
        s1_cb = armed_timers[-1][1]

        mgr.install_watch(
            "s2",
            {
                "triggers": [],
                "recheck_at": (now_utc + timedelta(minutes=12)).isoformat(),
                "watching_summary": "s2 check",
            },
            now_utc=now_utc,
        )
        s2_cb = armed_timers[-1][1]

        mgr.install_watch(
            "s3",
            {
                "triggers": [],
                "recheck_at": None,
                "watching_summary": "s3 safety ceiling",
            },
            next_boundary_utc=now_utc + timedelta(minutes=2),
            now_utc=now_utc,
        )

        mgr.install_watch(
            "s4",
            {
                "triggers": [],
                "recheck_at": (now_utc + timedelta(minutes=25)).isoformat(),
                "watching_summary": "s4 far check",
            },
            now_utc=now_utc,
        )

        # Simulate s1 firing at +10m; sweep window covers up to +15m
        eval_utc = now_utc + timedelta(minutes=10)
        freezer.move_to(eval_utc)
        window_end = eval_utc + timedelta(minutes=5)
        s1_cb(eval_utc)
        assert len(wakes) == 1 and wakes[0].space_id == "s1"

        swept = mgr.sweep_due_rechecks(window_end, now_utc=eval_utc)
        assert [w.space_id for w in swept] == ["s2"]
        assert cancelled_count >= 1
        # Even if s2's same-tick callback was already queued, token guard ignores it!
        s2_cb(eval_utc)
        assert len(wakes) == 1
        assert mgr._spaces["s3"].timer_cancel is not None
        assert mgr._spaces["s4"].timer_cancel is not None
        mgr.clear()


@pytest.mark.asyncio
async def test_sweep_due_rechecks_cancels_pending_burst_coalesce_timer(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Sweeping a space's recheck also cancels any pending burst-coalesce timer."""
    wakes: list[WatchWakeEvent] = []
    coalesce_cancelled = 0

    def _fake_coalesce() -> None:
        nonlocal coalesce_cancelled
        coalesce_cancelled += 1

    now_utc = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    freezer.move_to(now_utc)

    with patch(
        "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
        side_effect=lambda _h, _a, _t: lambda: None,
    ):
        mgr = WatchManager(hass, wakes.append, get_alarm_state=lambda: "disarmed")
        mgr.configure([SpaceWatchConfig("s1", [], has_unoccupied_schedule=True)])
        mgr.install_watch(
            "s1",
            {
                "triggers": [],
                "recheck_at": (now_utc + timedelta(minutes=3)).isoformat(),
                "watching_summary": "s1 check",
            },
            now_utc=now_utc,
        )
        mgr._spaces["s1"].coalesce_cancel = _fake_coalesce

        swept = mgr.sweep_due_rechecks(now_utc + timedelta(minutes=5), now_utc=now_utc)
        assert [w.space_id for w in swept] == ["s1"]
        assert coalesce_cancelled == 1
        assert mgr._spaces["s1"].coalesce_cancel is None
        mgr.clear()


@pytest.mark.asyncio
async def test_ensure_timer_armed_renews_expired_swept_space_as_safety_ceiling(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Swept spaces left expired renew as silent safety ceilings when requested, not outage retries."""
    now_utc = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    freezer.move_to(now_utc)

    with patch(
        "custom_components.hvac_butler.watch_manager.async_track_point_in_time",
        side_effect=lambda _h, _a, _t: lambda: None,
    ):
        mgr = WatchManager(hass, lambda _w: None, get_alarm_state=lambda: "disarmed")
        mgr.configure(
            [
                SpaceWatchConfig("swept", [], has_unoccupied_schedule=True),
                SpaceWatchConfig("failed", [], has_unoccupied_schedule=True),
            ]
        )
        for sid in ("swept", "failed"):
            mgr.install_watch(
                sid,
                {
                    "triggers": [],
                    "recheck_at": (now_utc + timedelta(minutes=2)).isoformat(),
                    "watching_summary": f"Original {sid} summary",
                },
                now_utc=now_utc,
            )
            mgr._spaces[sid].timer_cancel = None

        later_utc = now_utc + timedelta(minutes=5)
        freezer.move_to(later_utc)

        # Batched swept space -> silent safety ceiling preserving original summary
        mgr.ensure_timer_armed(
            "swept", now_utc=later_utc, renew_expired_as_ceiling=True
        )
        swept_watch = mgr.get_space_watch("swept")
        assert swept_watch is not None
        assert swept_watch.is_safety_ceiling is True
        assert swept_watch.watching_summary == "Original swept summary"
        assert swept_watch.recheck_at_utc > later_utc
        assert mgr._spaces["swept"].timer_cancel is not None

        # Default behavior -> AI-outage retry lease (explicit wake, non-ceiling)
        mgr.ensure_timer_armed("failed", now_utc=later_utc)
        failed_watch = mgr.get_space_watch("failed")
        assert failed_watch is not None
        assert failed_watch.is_safety_ceiling is False
        assert "AI outage" in failed_watch.watching_summary
        assert mgr._spaces["failed"].timer_cancel is not None
        mgr.clear()


@pytest.mark.asyncio
async def test_safety_lease_silent_renewal_tolerates_certainty_decay_planned_setback_and_finished_events(
    hass: HomeAssistant,
) -> None:
    """Routine certainty decay, planned schedule transitions, diurnal swings & finished events silently renew."""
    from homeassistant.util import dt as dt_util

    tz = dt_util.get_default_time_zone()
    base_utc = datetime(2026, 12, 22, 21, 0, tzinfo=tz).astimezone(UTC)
    hass.states.async_set(
        "binary_sensor.lr_motion",
        "off",
        {"device_class": "motion"},
    )
    coordinator = HvacButlerCoordinator(
        hass,
        "test_lease_renewal",
        {
            CONF_AI_TASK_ENTITY: "ai_task.test",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.ff_unocc",
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: ["binary_sensor.lr_motion"],
                }
            ],
        },
    )
    try:
        coordinator.watch_manager.configure(
            [
                SpaceWatchConfig(
                    space_id="first_floor",
                    sensors=["binary_sensor.lr_motion"],
                    has_unoccupied_schedule=True,
                )
            ]
        )
        coordinator.watch_manager.install_watch(
            "first_floor",
            {
                "triggers": [
                    {
                        "kind": "certainty",
                        "axis": "occupied",
                        "above": 75,
                        "for_minutes": 5,
                    }
                ],
                "recheck_at": None,
                "watching_summary": "Watch for arrival.",
            },
            now_utc=base_utc,
        )

        # 1. Routine certainty time-decay (without crossing threshold) keeps watched signature stable
        sig_t0 = coordinator.watch_manager.get_watched_state_signature(
            "first_floor", now_utc=base_utc
        )
        sig_t4h = coordinator.watch_manager.get_watched_state_signature(
            "first_floor", now_utc=base_utc + timedelta(hours=4)
        )
        assert sig_t0 == sig_t4h

        # 2. Planned schedule setback (68F -> 63F at 22:00) + 8F diurnal outdoor swing + finished event -> unchanged!
        day_blocks = [
            ScheduleBlock(0, 390, "heat_cool", 63.0, 76.0),
            ScheduleBlock(390, 1320, "heat_cool", 68.0, 74.0),
            ScheduleBlock(1320, 1440, "heat_cool", 63.0, 76.0),
        ]
        morning_ev = {
            "summary": "Morning Delivery",
            "start": "2026-12-23T08:00:00+00:00",
            "end": "2026-12-23T09:00:00+00:00",
            "spaces": {},
            "people": {},
            "playbook": None,
        }
        prev_fp = coordinator._build_space_fingerprint(
            space_id="first_floor",
            current_day="tuesday",
            unsliced_today_blocks=day_blocks,
            alarm_state="disarmed",
            calendar_events=[],
            indoor_temp=68.0,
            outdoor_temp=30.0,
            now_utc=base_utc,
            planned_tomorrow=("wednesday", day_blocks),
            planned_tomorrow_calendar=("wednesday", [morning_ev]),
        )
        # Wednesday 01:00 local: room cooled to 64F (within 63-76 setback band), outdoor rose +8F, event finished
        wed_0100 = datetime(2026, 12, 23, 1, 0, tzinfo=tz).astimezone(UTC)
        curr_fp_ok = coordinator._build_space_fingerprint(
            space_id="first_floor",
            current_day="wednesday",
            unsliced_today_blocks=day_blocks,
            alarm_state="disarmed",
            calendar_events=[],  # subset of planned_tomorrow_calendar
            indoor_temp=64.0,
            outdoor_temp=38.0,
            now_utc=wed_0100,
        )
        assert (
            coordinator._is_fingerprint_materially_unchanged(prev_fp, curr_fp_ok)
            is True
        )

        # 3. Newly added calendar event for Wednesday MUST trigger a wake
        new_ev = {**morning_ev, "summary": "Unexpected Guests"}
        curr_fp_new_cal = coordinator._build_space_fingerprint(
            space_id="first_floor",
            current_day="wednesday",
            unsliced_today_blocks=day_blocks,
            alarm_state="disarmed",
            calendar_events=[new_ev],
            indoor_temp=64.0,
            outdoor_temp=38.0,
            now_utc=wed_0100,
        )
        assert (
            coordinator._is_fingerprint_materially_unchanged(prev_fp, curr_fp_new_cal)
            is False
        )

        # 4. Unexpected 2.5F drop BELOW active 63F setback floor (60.5F) MUST trigger a wake
        curr_fp_cold = coordinator._build_space_fingerprint(
            space_id="first_floor",
            current_day="wednesday",
            unsliced_today_blocks=day_blocks,
            alarm_state="disarmed",
            calendar_events=[],
            indoor_temp=60.5,
            outdoor_temp=38.0,
            now_utc=wed_0100,
        )
        assert (
            coordinator._is_fingerprint_materially_unchanged(prev_fp, curr_fp_cold)
            is False
        )
    finally:
        await coordinator.async_unload()
