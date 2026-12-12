"""Tests for deterministic 4-state occupancy tracking, wakeup gating, prompts, and heuristics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import Event, HomeAssistant, State
from homeassistant.util import dt as dt_util

from custom_components.hvac_butler.const import (
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    MODE_OCCUPIED,
    MODE_UNOCCUPIED,
    OccupancyState,
    SensorProfileKind,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.guardrails import GuardrailConfig
from custom_components.hvac_butler.heuristics import build_heuristic_intraday_revision
from custom_components.hvac_butler.presence import (
    OccupancyTracker,
    SpacePresenceConfig,
    classify_sensor,
)
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    SpaceIntradayContext,
    build_intraday_prompt,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock


def _ev(
    entity_id: str,
    old_val: str,
    new_val: str,
    attrs: dict[str, Any] | None = None,
) -> Event:
    return Event(
        "state_changed",
        {
            "entity_id": entity_id,
            "old_state": State(entity_id, old_val, attrs or {}),
            "new_state": State(entity_id, new_val, attrs or {}),
        },
    )


def test_sensor_auto_classification() -> None:
    """Sensors auto-classify into slow occupancy, bare-metal PIR, supplemental, or override."""
    assert (
        classify_sensor(
            "binary_sensor.ecobee_tv",
            State("binary_sensor.ecobee_tv", "off", {"device_class": "occupancy"}),
        ).kind
        == SensorProfileKind.OCCUPANCY_SLOW
    )
    assert (
        classify_sensor(
            "binary_sensor.pir_hall",
            State("binary_sensor.pir_hall", "off", {"device_class": "motion"}),
        ).kind
        == SensorProfileKind.MOTION_PIR
    )
    assert (
        classify_sensor(
            "binary_sensor.unknown_sensor",
            State("binary_sensor.unknown_sensor", "off"),
        ).kind
        == SensorProfileKind.OCCUPANCY_SLOW
    )
    supp = classify_sensor("light.tv_lamp", State("light.tv_lamp", "on"))
    assert supp.kind == SensorProfileKind.SUPPLEMENTAL
    assert supp.can_indicate_presence is True
    assert supp.can_prove_vacancy is False

    mmwave = classify_sensor(
        "binary_sensor.office_fp2",
        State("binary_sensor.office_fp2", "on", {"device_class": "occupancy"}),
        override="presence_mmwave",
    )
    assert mmwave.kind == SensorProfileKind.PRESENCE_MMWAVE
    assert mmwave.continued_occupied_min == 15


@pytest.mark.asyncio
async def test_two_stage_ecobee_walkthrough_vs_sustained_stay(
    hass: HomeAssistant,
) -> None:
    """Normally-unoccupied space with Ecobee sensor: brief walk-through skips departure; >45m escalates."""
    coordinator = HvacButlerCoordinator(
        hass,
        "ecobee_two_stage",
        {
            CONF_NAME: "HVAC Butler",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.tv_room_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.tv_occ",
                    CONF_UNOCCUPIED_SCHEDULE: "schedule.tv_unocc",
                    CONF_DEFAULT_MODE: MODE_UNOCCUPIED,
                    CONF_PRESENCE_SENSORS: ["binary_sensor.tv_ecobee"],
                }
            ],
        },
    )
    coordinator.async_run_intraday_revision = AsyncMock()
    ecobee_attrs = {"device_class": "occupancy", "friendly_name": "TV Room Ecobee"}
    hass.states.async_set("binary_sensor.tv_ecobee", "off", ecobee_attrs)

    scheduled: list[tuple[float, Any]] = []

    def _fake_call_later(_hass, delay, action):
        entry = (delay, action)
        scheduled.append(entry)
        return lambda: None

    with patch(
        "custom_components.hvac_butler.presence.async_call_later",
        side_effect=_fake_call_later,
    ):
        coordinator.occupancy_tracker.configure(
            [
                SpacePresenceConfig(
                    space_id="tv_room",
                    sensors=["binary_sensor.tv_ecobee"],
                    default_mode=MODE_UNOCCUPIED,
                    has_unoccupied_schedule=True,
                )
            ]
        )

        # --- Part A: Walk-through (clears before 45m) ---
        hass.states.async_set("binary_sensor.tv_ecobee", "on", ecobee_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.tv_ecobee", "off", "on", ecobee_attrs)
        )
        assert len(scheduled) == 1
        assert scheduled[0][0] == 3 * 60  # 3m on_debounce

        # Fire 3m debounce -> wakes AI with suspected_occupied, schedules 45m continued timer
        on_cb = scheduled.pop(0)[1]
        on_cb(dt_util.now())
        await hass.async_block_till_done()

        assert coordinator.async_run_intraday_revision.await_count == 1
        trig1 = coordinator.async_run_intraday_revision.call_args.kwargs[
            "trigger_event"
        ]
        assert trig1["occupancy_state"] == "suspected_occupied"
        assert trig1["sensor_profile"] == "occupancy_slow"
        assert len(scheduled) == 1
        assert scheduled[0][0] >= 41 * 60  # ~42m remaining to reach 45m

        # Ecobee clears at ~35m (before 45m) -> suspected_unoccupied (5m) -> unoccupied (15m)
        scheduled.clear()
        hass.states.async_set("binary_sensor.tv_ecobee", "off", ecobee_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.tv_ecobee", "on", "off", ecobee_attrs)
        )
        assert len(scheduled) == 1
        assert scheduled[0][0] == 5 * 60  # Ecobee suspected_unoccupied_min = 5m

        # Fire suspected_unoccupied and unoccupied timers -> BOTH suppressed (walk-through never promoted)
        scheduled.pop(0)[1](dt_util.now())
        assert len(scheduled) == 1
        scheduled.pop(0)[1](dt_util.now())
        await hass.async_block_till_done()

        assert coordinator.async_run_intraday_revision.await_count == 1
        assert (
            coordinator.occupancy_tracker.get_occupancy_state("tv_room")
            == OccupancyState.UNOCCUPIED
        )

        # --- Part B: Sustained stay (reaches 45m -> occupied, then departs) ---
        coordinator.async_run_intraday_revision.reset_mock()
        hass.states.async_set("binary_sensor.tv_ecobee", "on", ecobee_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.tv_ecobee", "off", "on", ecobee_attrs)
        )
        scheduled.pop(0)[1](dt_util.now())  # 3m -> suspected_occupied
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 1

        # Fire 45m continued_occupied timer -> wakes AI with occupied (bypass cooldown)
        scheduled.pop(0)[1](dt_util.now())
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 2
        trig2 = coordinator.async_run_intraday_revision.call_args.kwargs[
            "trigger_event"
        ]
        assert trig2["from"] == "suspected_occupied"
        assert trig2["to"] == "occupied"
        assert trig2["occupancy_state"] == "occupied"
        assert (
            coordinator.async_run_intraday_revision.call_args.kwargs["bypass_cooldown"]
            is True
        )

        # Now depart: wakes AI for BOTH suspected_unoccupied and unoccupied
        hass.states.async_set("binary_sensor.tv_ecobee", "off", ecobee_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.tv_ecobee", "on", "off", ecobee_attrs)
        )
        scheduled.pop(0)[1](dt_util.now())  # 5m -> suspected_unoccupied
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 3
        assert (
            coordinator.async_run_intraday_revision.call_args.kwargs["trigger_event"][
                "occupancy_state"
            ]
            == "suspected_unoccupied"
        )

        scheduled.pop(0)[1](dt_util.now())  # 15m -> unoccupied
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 4
        assert (
            coordinator.async_run_intraday_revision.call_args.kwargs["trigger_event"][
                "occupancy_state"
            ]
            == "unoccupied"
        )


@pytest.mark.asyncio
async def test_normally_occupied_one_stage_arrival_and_single_schedule_ignored(
    hass: HomeAssistant,
) -> None:
    """Normally-occupied spaces use 1-stage arrival; single-schedule spaces ignore presence wakeups."""
    coordinator = HvacButlerCoordinator(
        hass,
        "one_stage_and_single",
        {CONF_NAME: "HVAC Butler", CONF_SPACES: []},
    )
    coordinator.async_run_intraday_revision = AsyncMock()
    pir_attrs = {"device_class": "motion"}
    hass.states.async_set("binary_sensor.lr_pir", "off", pir_attrs)
    hass.states.async_set("binary_sensor.single_pir", "off", pir_attrs)

    scheduled: list[tuple[float, Any]] = []

    with patch(
        "custom_components.hvac_butler.presence.async_call_later",
        side_effect=lambda _h, d, a: scheduled.append((d, a)) or (lambda: None),
    ):
        coordinator.occupancy_tracker.configure(
            [
                SpacePresenceConfig(
                    space_id="living_room",
                    sensors=["binary_sensor.lr_pir"],
                    default_mode=MODE_OCCUPIED,
                    has_unoccupied_schedule=True,
                ),
                SpacePresenceConfig(
                    space_id="hallway",
                    sensors=["binary_sensor.single_pir"],
                    default_mode=MODE_OCCUPIED,
                    has_unoccupied_schedule=False,
                ),
            ]
        )

        # 1. Normally-occupied: wakes on suspected_occupied. If that wakeup promoted
        # the schedule, the subsequent suspected_occupied -> occupied wakeup is suppressed;
        # if it did NOT promote, occupied wakes as a safety net.
        hass.states.async_set("binary_sensor.lr_pir", "on", pir_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.lr_pir", "off", "on", pir_attrs)
        )
        scheduled.pop(0)[1](dt_util.now())  # 3m -> suspected_occupied
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 1
        assert (
            coordinator.async_run_intraday_revision.call_args.kwargs["trigger_event"][
                "occupancy_state"
            ]
            == "suspected_occupied"
        )

        # Simulate that suspected_occupied already resumed the schedule -> occupied is suppressed
        coordinator._brief_promoted_by_space["living_room"] = True
        scheduled.pop(0)[1](dt_util.now())
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 1
        assert (
            coordinator.occupancy_tracker.get_occupancy_state("living_room")
            == OccupancyState.OCCUPIED
        )

        # Now test safety net: if suspected_occupied did NOT change the schedule, occupied DOES wake!
        coordinator.occupancy_tracker._spaces[
            "living_room"
        ].state = OccupancyState.UNOCCUPIED
        hass.states.async_set("binary_sensor.lr_pir", "off", pir_attrs)
        hass.states.async_set("binary_sensor.lr_pir", "on", pir_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.lr_pir", "off", "on", pir_attrs)
        )
        scheduled.pop(0)[1](
            dt_util.now()
        )  # 3m -> suspected_occupied (does NOT promote)
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 2
        scheduled.pop(0)[1](dt_util.now())  # 15m -> occupied MUST wake as safety net!
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 3
        assert (
            coordinator.async_run_intraday_revision.call_args.kwargs["trigger_event"][
                "occupancy_state"
            ]
            == "occupied"
        )

        # 2. Single-schedule space: tracks state passively, zero AI wakeups
        hass.states.async_set("binary_sensor.single_pir", "on", pir_attrs)
        coordinator._handle_presence_change(
            _ev("binary_sensor.single_pir", "off", "on", pir_attrs)
        )
        scheduled.pop(0)[1](dt_util.now())
        await hass.async_block_till_done()
        assert coordinator.async_run_intraday_revision.await_count == 3
        assert (
            coordinator.occupancy_tracker.get_occupancy_state("hallway")
            == OccupancyState.SUSPECTED_OCCUPIED
        )


def test_supplemental_entity_indicates_presence_never_proves_vacancy(
    hass: HomeAssistant,
) -> None:
    """Supplemental activity entities (e.g. lights) trigger occupancy but never prove vacancy."""
    transitions = []
    tracker = OccupancyTracker(hass, transitions.append)
    hass.states.async_set("light.office_desk", "off")
    scheduled: list[tuple[float, Any]] = []

    with patch(
        "custom_components.hvac_butler.presence.async_call_later",
        side_effect=lambda _h, d, a: scheduled.append((d, a)) or (lambda: None),
    ):
        tracker.configure(
            [
                SpacePresenceConfig(
                    space_id="office",
                    sensors=["light.office_desk"],
                    default_mode=MODE_UNOCCUPIED,
                    has_unoccupied_schedule=True,
                )
            ]
        )

        # Light turns on -> 1m debounce -> suspected_occupied
        hass.states.async_set("light.office_desk", "on")
        tracker.handle_state_change(_ev("light.office_desk", "off", "on"))
        assert len(scheduled) == 1
        assert scheduled[0][0] == 1 * 60
        scheduled.pop(0)[1](dt_util.now())
        assert (
            tracker.get_occupancy_state("office") == OccupancyState.SUSPECTED_OCCUPIED
        )

        # Light turns off -> CANNOT prove vacancy on a supplemental-only space
        scheduled.clear()
        hass.states.async_set("light.office_desk", "off")
        tracker.handle_state_change(_ev("light.office_desk", "on", "off"))
        assert scheduled == []


def test_startup_seeding_from_sensor_last_changed(hass: HomeAssistant) -> None:
    """OccupancyTracker seeds already-occupied spaces on startup from HA last_changed."""
    now_utc = datetime.now(UTC)
    hass.states.async_set(
        "binary_sensor.guest_ecobee", "on", {"device_class": "occupancy"}
    )
    # Backdate last_changed to 50 minutes ago -> should seed directly as OCCUPIED
    st = hass.states.get("binary_sensor.guest_ecobee")
    assert st is not None
    object.__setattr__(st, "last_changed", now_utc - timedelta(minutes=50))

    tracker = OccupancyTracker(hass, lambda _tr: None)
    tracker.configure(
        [
            SpacePresenceConfig(
                space_id="guest_room",
                sensors=["binary_sensor.guest_ecobee"],
                default_mode=MODE_UNOCCUPIED,
                has_unoccupied_schedule=True,
            )
        ]
    )
    assert tracker.get_occupancy_state("guest_room") == OccupancyState.OCCUPIED


def test_heuristic_and_prompt_handle_four_state_occupancy() -> None:
    """Heuristics respect 4-state occupancy and prompt includes occupancy_state + skepticism."""
    occ = [ScheduleBlock(720, 1440, "heat_cool", 70.0, 76.0)]
    unocc = [ScheduleBlock(720, 1440, "heat_cool", 62.0, 82.0)]

    def _ctx(
        default_mode: str, curr: list[ScheduleBlock], occ_state: str
    ) -> IntradayPlanContext:
        return IntradayPlanContext(
            timestamp_iso="2026-11-28T12:00:00-05:00",
            current_day="saturday",
            now_time="12:00:00",
            trigger_event={
                "type": "presence_change",
                "space_id": "tv_room",
                "from": "unoccupied",
                "to": occ_state,
                "occupancy_state": occ_state,
                "for_minutes": 3,
            },
            current_weather={"temperature": 45.0, "condition": "cloudy"},
            spaces=[
                SpaceIntradayContext(
                    space_id="tv_room",
                    name="TV Room",
                    default_mode=default_mode,
                    current_temp=63.0,
                    active_preset="Butler",
                    occupied_remaining=occ,
                    unoccupied_remaining=unocc,
                    current_butler_remaining=curr,
                    occupancy_state=occ_state,
                )
            ],
        )

    # 1. Normally-unoccupied + suspected_occupied -> holds unoccupied (no schedule update)
    res_brief = build_heuristic_intraday_revision(
        _ctx(MODE_UNOCCUPIED, unocc, "suspected_occupied"), GuardrailConfig()
    )
    assert res_brief["spaces"]["tv_room"]["schedule_updates"] is None

    # 2. Normally-unoccupied + occupied -> switches to occupied_schedule
    res_occ = build_heuristic_intraday_revision(
        _ctx(MODE_UNOCCUPIED, unocc, "occupied"), GuardrailConfig()
    )
    assert res_occ["spaces"]["tv_room"]["schedule_updates"] is not None
    assert (
        res_occ["spaces"]["tv_room"]["schedule_updates"][0]["data"]["heat_to"] == 70.0
    )

    # 3. Normally-occupied + suspected_occupied -> 1-stage resume to occupied_schedule
    res_resume = build_heuristic_intraday_revision(
        _ctx(MODE_OCCUPIED, unocc, "suspected_occupied"), GuardrailConfig()
    )
    assert res_resume["spaces"]["tv_room"]["schedule_updates"] is not None

    # 4. suspected_unoccupied -> holds current schedule until confirmed unoccupied
    res_susp_unocc = build_heuristic_intraday_revision(
        _ctx(MODE_OCCUPIED, occ, "suspected_unoccupied"), GuardrailConfig()
    )
    assert res_susp_unocc["spaces"]["tv_room"]["schedule_updates"] is None

    # 5. Prompt includes occupancy_state and reinforced skepticism
    prompt = build_intraday_prompt(
        _ctx(MODE_UNOCCUPIED, unocc, "suspected_occupied"), GuardrailConfig()
    )
    assert '"occupancy_state": "suspected_occupied"' in prompt
    assert "suspected_unoccupied" in prompt
    assert "Occupancy is only one signal" in prompt
    assert "transition each space to its `default_mode` baseline" in prompt


@pytest.mark.asyncio
async def test_real_async_call_later_executes_on_event_loop_callback(
    hass: HomeAssistant,
) -> None:
    """Regression test: presence timers MUST be @callback so HA runs them on the event loop, not executor."""
    import asyncio

    from homeassistant.core import HassJob, HassJobType

    from custom_components.hvac_butler.presence import SENSOR_PROFILES, SensorProfile

    coordinator = HvacButlerCoordinator(
        hass,
        "real_timer_test",
        {CONF_NAME: "HVAC Butler", CONF_SPACES: []},
    )
    coordinator.async_run_intraday_revision = AsyncMock()
    hass.states.async_set(
        "binary_sensor.kitchen_occ", "off", {"device_class": "occupancy"}
    )
    coordinator.occupancy_tracker.configure(
        [
            SpacePresenceConfig(
                space_id="first_floor",
                sensors=["binary_sensor.kitchen_occ"],
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        ]
    )

    # Use a 0-minute debounce profile so the real async_call_later fires immediately on the loop
    instant_profile = SensorProfile(
        kind=SensorProfileKind.OCCUPANCY_SLOW,
        on_debounce_min=0,
        continued_occupied_min=45,
        suspected_unoccupied_min=5,
        continued_unoccupied_min=15,
    )
    with patch.dict(
        SENSOR_PROFILES, {SensorProfileKind.OCCUPANCY_SLOW: instant_profile}
    ):
        hass.states.async_set(
            "binary_sensor.kitchen_occ", "on", {"device_class": "occupancy"}
        )
        coordinator._handle_presence_change(
            _ev(
                "binary_sensor.kitchen_occ",
                "off",
                "on",
                {"device_class": "occupancy"},
            )
        )
        # Allow the real event-loop timer to fire
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

    # Verify it executed on the event loop without RuntimeError and dispatched intraday revision
    coordinator.async_run_intraday_revision.assert_awaited_once()
    assert (
        HassJob(coordinator.occupancy_tracker._on_arrival_debounced).job_type
        == HassJobType.Callback
    )
    await coordinator.async_unload()
