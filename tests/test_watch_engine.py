"""Unit tests for the pure-Python dual-axis certainty scorer and ephemeral watch engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerState,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)

from custom_components.hvac_butler.const import (
    DEFAULT_WATCH_TTL,
    MAX_WATCH_TTL,
    MEDIA_PLAYER_PLAYING_STATES,
    MEDIA_PLAYER_TV_ACTIVE_STATES,
    AreaCondition,
    CertaintyAxis,
    SensorProfileKind,
    WatchTriggerKind,
    WatchWakeReason,
)
from custom_components.hvac_butler.watch_engine import (
    AllOfTrigger,
    AreaSnapshot,
    AreaTrigger,
    CertaintyTrigger,
    EntitySnapshot,
    EntityTransition,
    EntityTrigger,
    NumericTrigger,
    SpaceWatch,
    ThresholdSideTracker,
    WatchEvaluationContext,
    build_default_watch,
    certainty_threshold_key,
    classify_entity_archetype,
    compute_space_certainty,
    deserialize_persisted_watch,
    estimate_certainty_entered_utc,
    estimate_numeric_entered_utc,
    evaluate_watch,
    format_watch_capabilities_prompt,
    get_watch_capabilities,
    is_entity_active,
    media_player_active_states,
    next_certainty_change_utc,
    numeric_threshold_key,
    parse_space_watch,
    validate_watch_emission,
)


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 1. Archetype Classification & Active State Semantics
# ---------------------------------------------------------------------------


def test_classify_entity_archetype_and_active_states() -> None:
    """Archetype classifier maps known occupancy/activity domains and returns None otherwise."""
    assert (
        classify_entity_archetype(
            "binary_sensor.ecobee_ff", BinarySensorDeviceClass.OCCUPANCY
        )
        == SensorProfileKind.OCCUPANCY_SLOW
    )
    assert (
        classify_entity_archetype("binary_sensor.generic_presence", None)
        == SensorProfileKind.OCCUPANCY_SLOW
    )
    assert (
        classify_entity_archetype(
            "binary_sensor.hall_pir", BinarySensorDeviceClass.MOTION
        )
        == SensorProfileKind.MOTION_PIR
    )
    assert (
        classify_entity_archetype(
            "binary_sensor.fp2",
            BinarySensorDeviceClass.OCCUPANCY,
            override=SensorProfileKind.PRESENCE_MMWAVE,
        )
        == SensorProfileKind.PRESENCE_MMWAVE
    )
    assert (
        classify_entity_archetype("light.living_room_lamp")
        == SensorProfileKind.SUPPLEMENTAL
    )
    assert (
        classify_entity_archetype("switch.office_lamp")
        == SensorProfileKind.SUPPLEMENTAL
    )
    assert (
        classify_entity_archetype("media_player.apple_tv")
        == SensorProfileKind.SUPPLEMENTAL
    )

    # Unrecognized domains and non-presence binary sensor classes must return None
    assert (
        classify_entity_archetype(
            "binary_sensor.front_door", BinarySensorDeviceClass.DOOR
        )
        is None
    )
    assert (
        classify_entity_archetype(
            "binary_sensor.bedroom_window", BinarySensorDeviceClass.WINDOW
        )
        is None
    )
    assert classify_entity_archetype("sensor.tv_power", SensorDeviceClass.POWER) is None
    assert classify_entity_archetype("person.doug") is None
    assert classify_entity_archetype("lock.front_door") is None
    assert classify_entity_archetype("climate.first_floor") is None

    # Media players only count as active when PLAYING, not idle/on
    assert is_entity_active("media_player.apple_tv", MediaPlayerState.PLAYING) is True
    assert is_entity_active("media_player.apple_tv", STATE_ON) is False
    assert is_entity_active("media_player.apple_tv", MediaPlayerState.PAUSED) is False
    assert is_entity_active("light.lamp", STATE_ON) is True
    assert is_entity_active("light.lamp", STATE_UNAVAILABLE) is False


# ---------------------------------------------------------------------------
# 2. Dual-Axis Certainty Scorer
# ---------------------------------------------------------------------------


def test_certainty_archetype_curves_and_step_prediction() -> None:
    """Ecobee, PIR, mmWave, and supplemental sensors follow distinct occupied/unoccupied curves."""
    t0 = _utc(2026, 12, 14, 18, 0)

    # Ecobee clear for 2m -> already 60 unoccupied (already held 30-40m internally); steps at 5m, 15m
    ecobee_2m = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=2),
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    c_eco2 = compute_space_certainty([ecobee_2m], t0)
    assert c_eco2.occupied == 0
    assert c_eco2.unoccupied == 60
    assert c_eco2.contradiction is False
    assert next_certainty_change_utc([ecobee_2m], t0) == t0 + timedelta(minutes=3)

    # Ecobee clear for 20m -> 90 unoccupied, no further steps
    ecobee_20m = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=20),
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    assert compute_space_certainty([ecobee_20m], t0).unoccupied == 90
    assert next_certainty_change_utc([ecobee_20m], t0) is None

    # Bare-metal PIR clear for 3m -> 0 unoccupied (still too soon), rises gradually to 80 at 30m
    pir_3m = EntitySnapshot(
        "binary_sensor.pir_hall",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=3),
        device_class=BinarySensorDeviceClass.MOTION,
    )
    assert compute_space_certainty([pir_3m], t0).unoccupied == 0
    assert next_certainty_change_utc([pir_3m], t0) == t0 + timedelta(minutes=2)

    pir_32m = EntitySnapshot(
        "binary_sensor.pir_hall",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=32),
        device_class=BinarySensorDeviceClass.MOTION,
    )
    assert compute_space_certainty([pir_32m], t0).unoccupied == 80

    # mmWave clear for 10m -> 90 unoccupied rapidly
    mmwave_10m = EntitySnapshot(
        "binary_sensor.fp2",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=10),
        profile_override=SensorProfileKind.PRESENCE_MMWAVE,
    )
    assert compute_space_certainty([mmwave_10m], t0).unoccupied == 90


def test_certainty_contradictions_chandelier_cap_and_vacancy_agreement() -> None:
    """Contradictions surface cleanly, chandelier bulbs cap at 70, and vacancy requires consensus."""
    t0 = _utc(2026, 12, 14, 20, 0)

    # Living Room reading contradiction: Ecobee off 20m (unocc=90), Reading Lamp on (occ=55)
    ecobee_off = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=20),
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    lamp_on = EntitySnapshot(
        "light.reading_lamp",
        STATE_ON,
        last_changed_utc=t0 - timedelta(minutes=25),
    )
    reading = compute_space_certainty([ecobee_off, lamp_on], t0)
    assert reading.occupied == 55
    assert reading.unoccupied == 90
    assert reading.contradiction is True

    # 6 smart bulbs in one chandelier must NOT inflate occupied certainty past 70
    chandelier = [
        EntitySnapshot(f"light.chandelier_{i}", STATE_ON, last_changed_utc=t0)
        for i in range(6)
    ]
    c_chand = compute_space_certainty(chandelier, t0)
    assert c_chand.occupied == 70
    assert c_chand.unoccupied == 0  # Lights never prove vacancy

    # Duplicate snapshots are deduplicated (lamp passed twice stays 55, not noisy-OR 80)
    assert compute_space_certainty([lamp_on, lamp_on], t0).occupied == 55

    # Active PIR overrides off Ecobee on vacancy axis (weakest-link consensus)
    pir_on = EntitySnapshot(
        "binary_sensor.lr_pir",
        STATE_ON,
        last_changed_utc=t0 - timedelta(minutes=1),
        device_class=BinarySensorDeviceClass.MOTION,
    )
    c_mixed = compute_space_certainty([ecobee_off, pir_on], t0)
    assert c_mixed.occupied == 65
    assert c_mixed.unoccupied == 0
    assert c_mixed.contradiction is False

    # Alarm armed_away sets unoccupied=100 while preserving occupied contradiction
    c_away = compute_space_certainty(
        [ecobee_off, lamp_on], t0, alarm_state=AlarmControlPanelState.ARMED_AWAY
    )
    assert c_away.occupied == 55
    assert c_away.unoccupied == 100
    assert c_away.contradiction is True

    # Unavailable sensors never boost occupied or falsely prove vacancy
    unavail = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_UNAVAILABLE,
        last_changed_utc=t0 - timedelta(hours=2),
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    c_unavail = compute_space_certainty([unavail], t0)
    assert c_unavail.occupied == 0
    assert c_unavail.unoccupied == 0


# ---------------------------------------------------------------------------
# 3. Fail-Open Parser & Validator
# ---------------------------------------------------------------------------


def test_parse_space_watch_valid_and_nullable_template_keys() -> None:
    """Valid watches parse cleanly across all trigger types including nullable template keys."""
    now = _utc(2026, 12, 14, 20, 0)
    known_entities = {
        "binary_sensor.ecobee_ff",
        "light.porch",
        "sensor.tv_power",
        "person.alissa",
    }
    known_areas = {"living_room"}
    default_watch = build_default_watch(
        space_id="first_floor",
        presence_sensors=["binary_sensor.ecobee_ff"],
        has_unoccupied_schedule=True,
        now_utc=now,
    )

    raw = {
        "triggers": [
            {
                "entity": "person.alissa",
                "state": "home",
                "not_state": None,
                "above": None,
                "below": None,
            },
            {
                "area": "living_room",
                "domain": "light",
                "condition": "any_on",
                "exclude": ["light.porch"],
            },
            {
                "entity": "sensor.tv_power",
                "above": 40.0,
                "below": None,
                "for_minutes": 5,
            },
            {"certainty": "unoccupied", "above": 80, "for_minutes": 10},
            {
                "all_of": [
                    {
                        "area": "living_room",
                        "domain": "light",
                        "condition": "all_off",
                        "for_minutes": 15,
                    },
                    {"entity": "binary_sensor.ecobee_ff", "state": "off"},
                ]
            },
        ],
        "recheck_at": "2026-12-14T22:30:00-05:00",
        "watching_summary": "Holding occupied while Living Room lamps stay on.",
    }

    res = parse_space_watch(
        raw,
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert res.used_fallback is False
    assert res.warnings == ()
    assert len(res.watch.triggers) == 5
    assert res.watch.is_default is False
    assert res.watch.is_safety_ceiling is False
    assert res.watch.recheck_at_utc == _utc(2026, 12, 15, 3, 30)
    assert res.watch.referenced_entities() == {
        "person.alissa",
        "sensor.tv_power",
        "binary_sensor.ecobee_ff",
    }
    assert len(res.watch.referenced_areas()) == 2
    assert res.watch.to_dict()["trigger_count"] == 5


def test_parse_space_watch_fail_open_and_warnings() -> None:
    """Malformed triggers drop safely with warnings; all-invalid fails open to default watch."""
    now = _utc(2026, 12, 14, 20, 0)
    known_entities = {"binary_sensor.ecobee_ff", "sensor.tv_power"}
    known_areas = {"living_room"}
    default_watch = build_default_watch(
        space_id="first_floor",
        presence_sensors=["binary_sensor.ecobee_ff"],
        has_unoccupied_schedule=True,
        now_utc=now,
    )

    # Partial invalid: 1 good trigger + multiple malformed ones
    partial = parse_space_watch(
        {
            "triggers": [
                {"entity": "binary_sensor.hallucinated", "state": "on"},
                {"entity": "sensor.tv_power", "above": True},  # bool trap!
                {
                    "entity": "sensor.tv_power",
                    "above": 50,
                    "below": 20,
                },  # inverted range
                {"area": "nonexistent_room", "domain": "light", "condition": "any_on"},
                {
                    "all_of": [
                        {"entity": "binary_sensor.ecobee_ff", "state": "off"},
                        {"entity": "binary_sensor.fake", "state": "off"},
                    ]
                },  # partial invalid all_of drops entire all_of
                {
                    "all_of": [
                        {"entity": "binary_sensor.ecobee_ff", "state": "off"},
                        {
                            "all_of": [
                                {"entity": "binary_sensor.ecobee_ff", "state": "off"},
                                {"entity": "sensor.tv_power", "below": 10},
                            ]
                        },
                    ]
                },  # nested all_of rejected
                {"entity": "binary_sensor.ecobee_ff", "state": "on", "for_minutes": 3},
            ],
            "recheck_at": "2026-12-14T22:00:00",  # naive timestamp -> warning + safety ceiling
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert partial.used_fallback is False
    assert len(partial.watch.triggers) == 1
    assert isinstance(partial.watch.triggers[0], EntityTrigger)
    assert partial.watch.is_safety_ceiling is True
    assert partial.watch.recheck_at_utc == now + DEFAULT_WATCH_TTL
    assert len(partial.warnings) >= 6

    # All triggers invalid -> fail-open back to default triggers
    all_bad = parse_space_watch(
        {
            "triggers": [{"entity": "binary_sensor.does_not_exist", "state": "on"}],
            "recheck_at": (now + timedelta(hours=2)).isoformat(),
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert all_bad.used_fallback is True
    assert all_bad.watch.is_default is True
    assert all_bad.watch.triggers == default_watch.triggers
    assert any("reverted to default" in w for w in all_bad.warnings)

    # Intentional quiet hold: triggers=[] + explicit valid recheck_at (e.g. overnight bedroom)
    quiet = parse_space_watch(
        {
            "triggers": [],
            "recheck_at": (now + timedelta(hours=8)).isoformat(),
            "watching_summary": "Sleep hold until morning.",
        },
        space_id="primary_bedroom",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert quiet.used_fallback is False
    assert quiet.watch.triggers == ()
    assert quiet.watch.is_safety_ceiling is False
    assert quiet.watch.recheck_at_utc == now + timedelta(hours=8)

    # Excessive TTL (> 12h) is clamped to MAX_WATCH_TTL and flagged as safety ceiling
    capped = parse_space_watch(
        {
            "triggers": [],
            "recheck_at": (now + timedelta(hours=36)).isoformat(),
        },
        space_id="primary_bedroom",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert capped.used_fallback is False
    assert capped.watch.recheck_at_utc == now + MAX_WATCH_TTL
    assert capped.watch.is_safety_ceiling is True
    assert any("capped" in w for w in capped.warnings)

    # Empty triggers with omitted/null recheck_at is a valid quiet safety-ceiling hold
    empty_no_recheck = parse_space_watch(
        {"triggers": [], "recheck_at": None},
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert empty_no_recheck.used_fallback is False
    assert empty_no_recheck.watch.is_default is False
    assert empty_no_recheck.watch.is_safety_ceiling is True
    assert empty_no_recheck.watch.triggers == ()
    assert empty_no_recheck.watch.recheck_at_utc == now + DEFAULT_WATCH_TTL
    assert empty_no_recheck.warnings == ()

    # Empty triggers paired with an INVALID non-null recheck_at fails open to default watch
    empty_bad_recheck = parse_space_watch(
        {"triggers": [], "recheck_at": "not-an-iso-timestamp"},
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert empty_bad_recheck.used_fallback is True
    assert empty_bad_recheck.watch.is_default is True

    # Valid triggers with omitted recheck_at install with is_safety_ceiling=True and zero warnings
    triggers_no_recheck = parse_space_watch(
        {"triggers": [{"entity": "binary_sensor.ecobee_ff", "state": "on"}]},
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert triggers_no_recheck.used_fallback is False
    assert triggers_no_recheck.watch.is_safety_ceiling is True
    assert triggers_no_recheck.watch.recheck_at_utc == now + DEFAULT_WATCH_TTL
    assert triggers_no_recheck.warnings == ()


# ---------------------------------------------------------------------------
# 4. Watch Evaluation — Benchmark, Area Multi-Bulb, Hysteresis, Certainty & DST
# ---------------------------------------------------------------------------


def test_living_room_poc_reading_benchmark() -> None:
    """End-to-end Living Room PoC: lamp wakes Butler, reading hold ignores Ecobee, 15m lights-off wakes."""
    area_lr = AreaSnapshot(
        area_id="living_room",
        name="Living Room",
        entities_by_domain={
            Platform.LIGHT: (
                "light.lr_reading_lamp",
                "light.lr_floor_lamp",
                "light.lr_nightlight",
            )
        },
    )

    # Step 1: First Floor is unoccupied; watch wakes if Ecobee on OR any LR light on (excl. nightlight)
    w_unocc = SpaceWatch(
        space_id="first_floor",
        triggers=(
            EntityTrigger("binary_sensor.ecobee_ff", states=(STATE_ON,)),
            AreaTrigger(
                area_id="living_room",
                domain=Platform.LIGHT,
                condition=AreaCondition.ANY_ON,
                exclude=("light.lr_nightlight",),
            ),
        ),
        recheck_at_utc=_utc(2026, 12, 14, 23, 0),
        watching_summary="Unoccupied; wake on presence or LR lights.",
    )

    t1 = _utc(2026, 12, 14, 17, 30)
    # Only excluded nightlight is on -> must stay asleep!
    ctx_nightlight = WatchEvaluationContext(
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff", STATE_OFF, t1 - timedelta(hours=1)
            ),
            "light.lr_reading_lamp": EntitySnapshot(
                "light.lr_reading_lamp", STATE_OFF, t1 - timedelta(hours=2)
            ),
            "light.lr_floor_lamp": EntitySnapshot(
                "light.lr_floor_lamp", STATE_OFF, t1 - timedelta(hours=2)
            ),
            "light.lr_nightlight": EntitySnapshot(
                "light.lr_nightlight", STATE_ON, t1 - timedelta(hours=2)
            ),
        },
        areas={"living_room": area_lr},
    )
    assert evaluate_watch(w_unocc, ctx_nightlight, t1).should_wake is False

    # Step 2: Alissa turns on reading lamp -> immediate wake!
    t2 = _utc(2026, 12, 14, 18, 0)
    ctx_lamp_on = WatchEvaluationContext(
        entities={
            **ctx_nightlight.entities,
            "light.lr_reading_lamp": EntitySnapshot(
                "light.lr_reading_lamp", STATE_ON, t2
            ),
        },
        areas={"living_room": area_lr},
    )
    dec_arrive = evaluate_watch(w_unocc, ctx_lamp_on, t2)
    assert dec_arrive.should_wake is True
    assert dec_arrive.reason == WatchWakeReason.TRIGGER

    # Step 3: Butler issues reading-hold watch: wake ONLY if (all LR lights off 15m AND Ecobee off) OR 22:30
    recheck_2230 = _utc(2026, 12, 15, 3, 30)
    w_reading = SpaceWatch(
        space_id="first_floor",
        triggers=(
            AllOfTrigger(
                leaves=(
                    AreaTrigger(
                        area_id="living_room",
                        domain=Platform.LIGHT,
                        condition=AreaCondition.ALL_OFF,
                        exclude=("light.lr_nightlight",),
                        for_minutes=15.0,
                    ),
                    EntityTrigger("binary_sensor.ecobee_ff", states=(STATE_OFF,)),
                )
            ),
        ),
        recheck_at_utc=recheck_2230,
        watching_summary="Holding occupied while Living Room lamp stays on.",
    )

    # 2 hours later: Ecobee has long been off, lamp still on -> 0 wakes, next check is 22:30
    t3 = _utc(2026, 12, 14, 20, 0)
    dec_quiet = evaluate_watch(w_reading, ctx_lamp_on, t3)
    assert dec_quiet.should_wake is False
    assert dec_quiet.next_check_utc == recheck_2230

    # Step 4: Alissa turns off reading lamp at 20:10 (floor lamp was already off since 15:30)
    t_off = _utc(2026, 12, 14, 20, 10)
    ctx_all_off = WatchEvaluationContext(
        entities={
            **ctx_lamp_on.entities,
            "light.lr_reading_lamp": EntitySnapshot(
                "light.lr_reading_lamp", STATE_OFF, t_off
            ),
        },
        areas={"living_room": area_lr},
    )
    # At 20:20 (only 10m since last bulb turned off) -> stay asleep, exact next_check at 20:25!
    dec_wait = evaluate_watch(w_reading, ctx_all_off, _utc(2026, 12, 14, 20, 20))
    assert dec_wait.should_wake is False
    assert dec_wait.next_check_utc == _utc(2026, 12, 14, 20, 25)

    # At 20:25 (15m elapsed) -> wakes!
    dec_depart = evaluate_watch(w_reading, ctx_all_off, _utc(2026, 12, 14, 20, 25))
    assert dec_depart.should_wake is True
    assert dec_depart.reason == WatchWakeReason.TRIGGER


def test_area_all_off_ignores_unavailable_only_area() -> None:
    """An area where every light is unavailable must never falsely trigger all_off."""
    now = _utc(2026, 12, 14, 20, 0)
    watch = SpaceWatch(
        space_id="first_floor",
        triggers=(AreaTrigger("living_room", Platform.LIGHT, AreaCondition.ALL_OFF),),
        recheck_at_utc=now + timedelta(hours=2),
        watching_summary="Check lights off",
    )
    ctx = WatchEvaluationContext(
        entities={
            "light.lr_lamp": EntitySnapshot("light.lr_lamp", STATE_UNAVAILABLE, now),
        },
        areas={
            "living_room": AreaSnapshot(
                "living_room", "Living Room", {Platform.LIGHT: ("light.lr_lamp",)}
            )
        },
    )
    assert evaluate_watch(watch, ctx, now).should_wake is False


def test_numeric_threshold_side_tracking_and_hysteresis() -> None:
    """Wattage jitter above threshold never resets for_minutes; hysteresis prevents boundary chatter."""
    tracker = ThresholdSideTracker()
    tkey = numeric_threshold_key(above=40.0)
    t0 = _utc(2026, 12, 14, 18, 0)

    # TV turns on at 85W -> enters matching side at t0
    entered = tracker.update(
        "sensor.tv_power", tkey, 85.0, above=40.0, now_utc=t0, hysteresis=5.0
    )
    assert entered == t0

    # At t0+2m, wattage wobbles to 92W, then 37W (within 5W hysteresis of 40W) -> STILL retains t0!
    assert (
        tracker.update(
            "sensor.tv_power",
            tkey,
            92.0,
            above=40.0,
            now_utc=t0 + timedelta(minutes=2),
            hysteresis=5.0,
        )
        == t0
    )
    assert (
        tracker.update(
            "sensor.tv_power",
            tkey,
            37.0,
            above=40.0,
            now_utc=t0 + timedelta(minutes=3),
            hysteresis=5.0,
        )
        == t0
    )

    watch = SpaceWatch(
        space_id="loft",
        triggers=(NumericTrigger("sensor.tv_power", above=40.0, for_minutes=5.0),),
        recheck_at_utc=t0 + timedelta(hours=2),
        watching_summary="Watch TV power",
    )

    # At t0+4m: last_changed_utc was updated at t0+3m, yet threshold_entered_utc keeps t0 -> next_check t0+5m
    snap_4m = EntitySnapshot(
        "sensor.tv_power",
        "78.0",
        last_changed_utc=t0 + timedelta(minutes=3),
        numeric_value=78.0,
        threshold_entered_utc=tracker.snapshot_for_subject("sensor.tv_power"),
    )
    dec_4m = evaluate_watch(
        watch,
        WatchEvaluationContext(entities={"sensor.tv_power": snap_4m}),
        t0 + timedelta(minutes=4),
    )
    assert dec_4m.should_wake is False
    assert dec_4m.next_check_utc == t0 + timedelta(minutes=5)

    # At t0+5m: fires cleanly!
    dec_5m = evaluate_watch(
        watch,
        WatchEvaluationContext(entities={"sensor.tv_power": snap_4m}),
        t0 + timedelta(minutes=5),
    )
    assert dec_5m.should_wake is True
    assert dec_5m.reason == WatchWakeReason.TRIGGER

    # Drops to 10W (below 40 - 5) -> exits matching side
    assert (
        tracker.update(
            "sensor.tv_power",
            tkey,
            10.0,
            above=40.0,
            now_utc=t0 + timedelta(minutes=6),
            hysteresis=5.0,
        )
        is None
    )


def test_certainty_trigger_step_progression_and_for_minutes() -> None:
    """CertaintyTrigger schedules exact certainty steps and honors for_minutes side-tracking."""
    t0 = _utc(2026, 12, 14, 14, 0)
    ecobee = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=t0,
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    watch = SpaceWatch(
        space_id="first_floor",
        triggers=(
            CertaintyTrigger(
                axis=CertaintyAxis.UNOCCUPIED, above=80.0, for_minutes=10.0
            ),
        ),
        recheck_at_utc=t0 + timedelta(hours=2),
        watching_summary="Wait for strong vacancy",
    )
    tracker = ThresholdSideTracker()
    tkey = certainty_threshold_key(CertaintyAxis.UNOCCUPIED, above=80.0)

    # At 14:00 (unocc=60): not >80, next certainty step is 14:05 (60->75)
    dec0 = evaluate_watch(
        watch,
        WatchEvaluationContext(
            entities={"binary_sensor.ecobee_ff": ecobee},
            certainty_sensors=[ecobee],
        ),
        t0,
    )
    assert dec0.should_wake is False
    assert dec0.next_check_utc == t0 + timedelta(minutes=5)

    # At 14:15 (unocc=90 > 80): enters threshold side -> schedules 14:25 (+10m)
    t15 = t0 + timedelta(minutes=15)
    cert15 = compute_space_certainty([ecobee], t15)
    tracker.update("first_floor", tkey, cert15.unoccupied, above=80.0, now_utc=t15)
    dec15 = evaluate_watch(
        watch,
        WatchEvaluationContext(
            entities={"binary_sensor.ecobee_ff": ecobee},
            certainty=cert15,
            certainty_sensors=[ecobee],
            certainty_entered_utc=tracker.snapshot_for_subject("first_floor"),
        ),
        t15,
    )
    assert dec15.should_wake is False
    assert dec15.next_check_utc == t0 + timedelta(minutes=25)

    # At 14:25: fires!
    t25 = t0 + timedelta(minutes=25)
    dec25 = evaluate_watch(
        watch,
        WatchEvaluationContext(
            entities={"binary_sensor.ecobee_ff": ecobee},
            certainty=compute_space_certainty([ecobee], t25),
            certainty_sensors=[ecobee],
            certainty_entered_utc=tracker.snapshot_for_subject("first_floor"),
        ),
        t25,
    )
    assert dec25.should_wake is True
    assert dec25.reason == WatchWakeReason.TRIGGER


def test_recheck_at_vs_safety_ceiling_and_dst_transition() -> None:
    """Distinguishes explicit recheck_at from safety ceiling and stays exact across DST fall-back."""
    ny = ZoneInfo("America/New_York")
    # Fall-back night: 2026-11-01 01:50 EDT (UTC-4) -> 20 minutes later is 01:10 EST (UTC-5)
    t_before_dst = datetime(2026, 11, 1, 1, 50, tzinfo=ny).astimezone(UTC)
    t_after_dst = t_before_dst + timedelta(minutes=20)
    assert t_after_dst.astimezone(ny).hour == 1
    assert t_after_dst.astimezone(ny).minute == 10

    watch_explicit = SpaceWatch(
        space_id="first_floor",
        triggers=(
            EntityTrigger(
                "binary_sensor.ecobee_ff", states=(STATE_OFF,), for_minutes=15.0
            ),
        ),
        recheck_at_utc=t_before_dst + timedelta(minutes=30),
        watching_summary="Explicit check",
        is_safety_ceiling=False,
    )
    ctx = WatchEvaluationContext(
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff", STATE_OFF, last_changed_utc=t_before_dst
            )
        }
    )
    # 14m after t_before_dst -> still waiting (next check at +15m)
    dec_14 = evaluate_watch(watch_explicit, ctx, t_before_dst + timedelta(minutes=14))
    assert dec_14.should_wake is False
    assert dec_14.next_check_utc == t_before_dst + timedelta(minutes=15)

    # 20m after (across DST fall-back!) -> fires accurately
    dec_20 = evaluate_watch(watch_explicit, ctx, t_after_dst)
    assert dec_20.should_wake is True
    assert dec_20.reason == WatchWakeReason.TRIGGER

    # Explicit recheck_at vs safety ceiling expiry reason
    quiet_explicit = SpaceWatch(
        space_id="bedroom",
        triggers=(),
        recheck_at_utc=t_before_dst + timedelta(minutes=30),
        watching_summary="Morning wake",
        is_safety_ceiling=False,
    )
    dec_exp = evaluate_watch(
        quiet_explicit,
        WatchEvaluationContext(entities={}),
        t_before_dst + timedelta(minutes=30),
    )
    assert dec_exp.should_wake is True
    assert dec_exp.reason == WatchWakeReason.RECHECK_AT

    quiet_ceiling = SpaceWatch(
        space_id="bedroom",
        triggers=(),
        recheck_at_utc=t_before_dst + timedelta(minutes=30),
        watching_summary="Safety lease",
        is_safety_ceiling=True,
    )
    dec_ceil = evaluate_watch(
        quiet_ceiling,
        WatchEvaluationContext(entities={}),
        t_before_dst + timedelta(minutes=30),
    )
    assert dec_ceil.should_wake is True
    assert dec_ceil.reason == WatchWakeReason.LEASE_EXPIRED

    # Naive datetime rejected immediately
    with pytest.raises(ValueError, match="Naive datetime"):
        evaluate_watch(
            quiet_ceiling,
            WatchEvaluationContext(entities={}),
            datetime(2026, 11, 1, 5, 0),
        )


# ---------------------------------------------------------------------------
# 5. Cold-Start Default Watch Factory
# ---------------------------------------------------------------------------


def test_build_default_watch_modes() -> None:
    """Cold-start watches match single-schedule, startup-clear, and startup-active spaces."""
    now = _utc(2026, 12, 14, 10, 0)

    # Single-schedule space -> quiet watch with no presence triggers
    w_single = build_default_watch(
        space_id="hallway",
        presence_sensors=["binary_sensor.hall_pir"],
        has_unoccupied_schedule=False,
        now_utc=now,
    )
    assert w_single.triggers == ()
    assert w_single.is_default is True
    assert w_single.is_safety_ceiling is True

    # Startup-clear space -> watches sensors turning on
    w_clear = build_default_watch(
        space_id="loft",
        presence_sensors=["binary_sensor.loft_ecobee", "media_player.loft_tv"],
        has_unoccupied_schedule=True,
        now_utc=now,
        entities={
            "binary_sensor.loft_ecobee": EntitySnapshot(
                "binary_sensor.loft_ecobee", STATE_OFF, now
            ),
            "media_player.loft_tv": EntitySnapshot(
                "media_player.loft_tv", STATE_OFF, now
            ),
        },
    )
    assert len(w_clear.triggers) == 2
    assert isinstance(w_clear.triggers[0], EntityTrigger)
    assert w_clear.triggers[0].states == (STATE_ON,)
    assert isinstance(w_clear.triggers[1], EntityTrigger)
    assert w_clear.triggers[1].states == MEDIA_PLAYER_PLAYING_STATES

    # Startup-active space with 2 vacancy sensors -> watches AllOf both turning off
    w_active = build_default_watch(
        space_id="first_floor",
        presence_sensors=["binary_sensor.ecobee_ff", "binary_sensor.lr_pir"],
        has_unoccupied_schedule=True,
        now_utc=now,
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff",
                STATE_ON,
                now,
                device_class=BinarySensorDeviceClass.OCCUPANCY,
            ),
            "binary_sensor.lr_pir": EntitySnapshot(
                "binary_sensor.lr_pir",
                STATE_OFF,
                now,
                device_class=BinarySensorDeviceClass.MOTION,
            ),
        },
    )
    assert len(w_active.triggers) == 1
    assert isinstance(w_active.triggers[0], AllOfTrigger)
    assert len(w_active.triggers[0].leaves) == 2

    # Startup-active supplemental-only space -> watches lamp turning off (never fires at t=0)
    w_supp = build_default_watch(
        space_id="office",
        presence_sensors=["light.office_desk"],
        has_unoccupied_schedule=True,
        now_utc=now,
        entities={
            "light.office_desk": EntitySnapshot("light.office_desk", STATE_ON, now)
        },
    )
    assert len(w_supp.triggers) == 1
    assert isinstance(w_supp.triggers[0], EntityTrigger)
    assert w_supp.triggers[0].states == (STATE_OFF,)
    assert "supplemental" in w_supp.watching_summary.lower()
    assert (
        evaluate_watch(
            w_supp,
            WatchEvaluationContext(
                entities={
                    "light.office_desk": EntitySnapshot(
                        "light.office_desk", STATE_ON, now
                    )
                }
            ),
            now,
        ).should_wake
        is False
    )

    # Unknown state on startup sensor behaves as inactive (watches activation)
    w_unk = build_default_watch(
        space_id="guest",
        presence_sensors=["binary_sensor.guest_ecobee"],
        has_unoccupied_schedule=True,
        now_utc=now,
        entities={
            "binary_sensor.guest_ecobee": EntitySnapshot(
                "binary_sensor.guest_ecobee", STATE_UNKNOWN, now
            )
        },
    )
    assert len(w_unk.triggers) == 1
    assert isinstance(w_unk.triggers[0], EntityTrigger)
    assert w_unk.triggers[0].states == (STATE_ON,)


# ---------------------------------------------------------------------------
# 6. Adversarial Regression Tests
# ---------------------------------------------------------------------------


def test_stale_certainty_and_non_numeric_entered_utc_do_not_false_wake() -> None:
    """Stale side-tracker timestamps must never fire wakes once live certainty or value leaves range."""
    t0 = _utc(2026, 12, 14, 15, 0)
    t_later = t0 + timedelta(minutes=20)

    # Certainty dropped to 0 (someone walked in), yet stale entered_utc exists -> MUST NOT wake
    ecobee_on = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_ON,
        last_changed_utc=t_later,
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    cert_watch = SpaceWatch(
        space_id="first_floor",
        triggers=(
            CertaintyTrigger(
                axis=CertaintyAxis.UNOCCUPIED, above=80.0, for_minutes=0.0
            ),
        ),
        recheck_at_utc=t_later + timedelta(hours=2),
        watching_summary="Check vacancy",
    )
    tkey = certainty_threshold_key(CertaintyAxis.UNOCCUPIED, above=80.0)
    dec = evaluate_watch(
        cert_watch,
        WatchEvaluationContext(
            entities={"binary_sensor.ecobee_ff": ecobee_on},
            certainty_sensors=[ecobee_on],
            certainty_entered_utc={tkey: t0},
        ),
        t_later,
    )
    assert dec.should_wake is False
    # Watching UNOCCUPIED while Ecobee is ON must not schedule Ecobee's +45m OCCUPIED step
    assert dec.next_check_utc == t_later + timedelta(hours=2)

    # NumericTrigger with non-numeric string state + stale entered_utc -> MUST NOT wake
    num_watch = SpaceWatch(
        space_id="loft",
        triggers=(NumericTrigger("sensor.tv_power", above=40.0, for_minutes=5.0),),
        recheck_at_utc=t_later + timedelta(hours=2),
        watching_summary="Watch TV power",
    )
    bad_snap = EntitySnapshot(
        "sensor.tv_power",
        "standby",
        last_changed_utc=t0,
        threshold_entered_utc={numeric_threshold_key(above=40.0): t0},
    )
    assert (
        evaluate_watch(
            num_watch,
            WatchEvaluationContext(entities={"sensor.tv_power": bad_snap}),
            t_later,
        ).should_wake
        is False
    )

    # NumericTrigger parses snap.state when numeric_value is omitted, and handles below/bands
    band_watch = SpaceWatch(
        space_id="loft",
        triggers=(NumericTrigger("sensor.tv_power", above=20.0, below=60.0),),
        recheck_at_utc=t_later + timedelta(hours=2),
        watching_summary="Watch mid power",
    )
    str_snap = EntitySnapshot("sensor.tv_power", "45.5", last_changed_utc=t_later)
    assert (
        evaluate_watch(
            band_watch,
            WatchEvaluationContext(entities={"sensor.tv_power": str_snap}),
            t_later,
        ).should_wake
        is True
    )


def test_all_of_preserves_certainty_step_and_guards_empty_leaves() -> None:
    """AllOf preserves certainty step times for for_minutes>0 and ignores empty leaves."""
    t0 = _utc(2026, 12, 14, 14, 0)
    ecobee_off = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=t0,
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    lamp_on = EntitySnapshot("light.lr_lamp", STATE_ON, last_changed_utc=t0)
    area_lr = AreaSnapshot(
        "living_room", "Living Room", {Platform.LIGHT: ("light.lr_lamp",)}
    )

    # Lamp is ON (state-blocked), but CertaintyTrigger has for_minutes=10 -> keep 14:05 step!
    watch = SpaceWatch(
        space_id="first_floor",
        triggers=(
            AllOfTrigger(leaves=()),  # Empty AllOf must NEVER vacuously match
            AllOfTrigger(
                leaves=(
                    AreaTrigger("living_room", Platform.LIGHT, AreaCondition.ALL_OFF),
                    CertaintyTrigger(
                        axis=CertaintyAxis.UNOCCUPIED, above=80.0, for_minutes=10.0
                    ),
                )
            ),
        ),
        recheck_at_utc=t0 + timedelta(hours=2),
        watching_summary="Hold until lights off and strong vacancy",
    )
    dec = evaluate_watch(
        watch,
        WatchEvaluationContext(
            entities={"binary_sensor.ecobee_ff": ecobee_off, "light.lr_lamp": lamp_on},
            areas={"living_room": area_lr},
            certainty_sensors=[ecobee_off],
        ),
        t0,
    )
    assert dec.should_wake is False
    assert dec.next_check_utc == t0 + timedelta(minutes=5)


def test_area_all_off_mixed_none_timestamp_does_not_fire_prematurely() -> None:
    """Area ALL_OFF with for_minutes must not fire if any member lacks last_changed_utc."""
    now = _utc(2026, 12, 14, 20, 0)
    watch = SpaceWatch(
        space_id="first_floor",
        triggers=(
            AreaTrigger(
                "living_room", Platform.LIGHT, AreaCondition.ALL_OFF, for_minutes=15.0
            ),
        ),
        recheck_at_utc=now + timedelta(hours=2),
        watching_summary="Wait for all lights off",
    )
    ctx = WatchEvaluationContext(
        entities={
            "light.lr_a": EntitySnapshot(
                "light.lr_a", STATE_OFF, last_changed_utc=now - timedelta(hours=2)
            ),
            "light.lr_b": EntitySnapshot(
                "light.lr_b", STATE_OFF, last_changed_utc=None
            ),
        },
        areas={
            "living_room": AreaSnapshot(
                "living_room",
                "Living Room",
                {Platform.LIGHT: ("light.lr_a", "light.lr_b")},
            )
        },
    )
    dec = evaluate_watch(watch, ctx, now)
    assert dec.should_wake is False
    assert dec.next_check_utc == now + timedelta(minutes=15)


def test_parser_rejects_dead_triggers_top_level_all_of_for_minutes_and_clamps_near_recheck() -> (
    None
):
    """Parser catches impossible certainty/entity bounds, top-level all_of for_minutes, and <1m recheck."""
    now = _utc(2026, 12, 14, 20, 0)
    known_entities = {"binary_sensor.ecobee_ff", "light.lr_lamp"}
    known_areas = {"living_room"}
    default_watch = build_default_watch(
        space_id="first_floor",
        presence_sensors=["binary_sensor.ecobee_ff"],
        has_unoccupied_schedule=True,
        now_utc=now,
    )

    res = parse_space_watch(
        {
            "triggers": [
                {"certainty": "occupied", "above": 100},  # impossible > 100
                {"certainty": "unoccupied", "below": 0},  # impossible < 0
                {
                    "certainty": "occupied",
                    "above": 50,
                    "below": 51,
                },  # empty integer band
                {"entity": "binary_sensor.ecobee_ff", "state": "on", "not_state": "on"},
                {"entity": "binary_sensor.ecobee_ff", "state": "unavailable"},
                {
                    "all_of": [
                        {"entity": "binary_sensor.ecobee_ff", "state": "off"},
                        {"entity": "light.lr_lamp", "state": "off"},
                    ],
                    "for_minutes": 15,  # invalid at all_of top level
                },
                {
                    "all_of": [
                        {"entity": "binary_sensor.bad_1", "state": "off"},
                        {"entity": "binary_sensor.bad_2", "state": "off"},
                    ]
                },
                {
                    "entity": "BINARY_SENSOR.ECOBEE_FF",
                    "state": "on",
                },  # upper-cased -> normalized
            ],
            "recheck_at": (
                now + timedelta(seconds=30)
            ).isoformat(),  # <1m ahead -> clamped to +1m
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert res.used_fallback is False
    assert len(res.watch.triggers) == 1
    assert isinstance(res.watch.triggers[0], EntityTrigger)
    assert res.watch.triggers[0].entity_id == "binary_sensor.ecobee_ff"
    assert res.watch.recheck_at_utc == now + timedelta(minutes=1)
    assert res.watch.is_safety_ceiling is False
    # Both bad_1 AND bad_2 inside all_of should be reported in a single pass
    assert any("bad_1" in w for w in res.warnings)
    assert any("bad_2" in w for w in res.warnings)
    assert any("for_minutes" in w for w in res.warnings)

    # All-invalid fallback uses safety ceiling (4h), never retaining an AI 10h lease
    bad_all = parse_space_watch(
        {
            "triggers": [{"entity": "binary_sensor.nope", "state": "on"}],
            "recheck_at": (now + timedelta(hours=10)).isoformat(),
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=known_entities,
        known_areas=known_areas,
        default_watch=default_watch,
    )
    assert bad_all.used_fallback is True
    assert bad_all.watch.is_safety_ceiling is True
    assert bad_all.watch.recheck_at_utc == now + DEFAULT_WATCH_TTL


def test_default_watch_mixed_supplemental_active_and_many_vacancy_sensors() -> None:
    """Mixed supplemental-on + vacancy-off startup must not fire at t=0; >4 sensors avoids double debounce."""
    now = _utc(2026, 12, 14, 18, 0)

    # Ecobee already OFF for 2h, Reading Lamp ON -> MUST NOT wake immediately on startup!
    mixed_entities = {
        "binary_sensor.ecobee_ff": EntitySnapshot(
            "binary_sensor.ecobee_ff",
            STATE_OFF,
            last_changed_utc=now - timedelta(hours=2),
            device_class=BinarySensorDeviceClass.OCCUPANCY,
        ),
        "light.reading_lamp": EntitySnapshot(
            "light.reading_lamp",
            STATE_ON,
            last_changed_utc=now - timedelta(minutes=20),
        ),
    }
    w_mixed = build_default_watch(
        space_id="first_floor",
        presence_sensors=["binary_sensor.ecobee_ff", "light.reading_lamp"],
        has_unoccupied_schedule=True,
        now_utc=now,
        entities=mixed_entities,
    )
    assert len(w_mixed.triggers) == 2
    assert (
        evaluate_watch(
            w_mixed, WatchEvaluationContext(entities=mixed_entities), now
        ).should_wake
        is False
    )

    # >4 vacancy sensors active -> CertaintyTrigger with for_minutes=0.0 (no double debounce)
    five_sensors = [f"binary_sensor.pir_{i}" for i in range(5)]
    five_entities = {
        eid: EntitySnapshot(
            eid,
            STATE_ON,
            last_changed_utc=now,
            device_class=BinarySensorDeviceClass.MOTION,
        )
        for eid in five_sensors
    }
    w_five = build_default_watch(
        space_id="open_plan",
        presence_sensors=five_sensors,
        has_unoccupied_schedule=True,
        now_utc=now,
        entities=five_entities,
    )
    assert len(w_five.triggers) == 1
    assert isinstance(w_five.triggers[0], CertaintyTrigger)
    assert w_five.triggers[0].for_minutes == 0.0


def test_next_certainty_change_dedup_axis_alarm_and_key_precision() -> None:
    """next_certainty_change_utc respects first-seen dedup, axis, alarm_away; keys stay distinct."""
    t0 = _utc(2026, 12, 14, 12, 0)
    dup_none = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=None,
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    dup_ts = EntitySnapshot(
        "binary_sensor.ecobee_ff",
        STATE_OFF,
        last_changed_utc=t0 - timedelta(minutes=2),
        device_class=BinarySensorDeviceClass.OCCUPANCY,
    )
    # First-seen dedup matches compute_space_certainty -> ignores second duplicate
    assert next_certainty_change_utc([dup_none, dup_ts], t0) is None
    # Alarm armed_away already pins unoccupied=100 -> no future unoccupied step needed
    assert (
        next_certainty_change_utc(
            [dup_ts],
            t0,
            axis=CertaintyAxis.UNOCCUPIED,
            alarm_state=AlarmControlPanelState.ARMED_AWAY,
        )
        is None
    )
    # Threshold key precision & -0.0 normalization
    assert numeric_threshold_key(above=1000000.0) != numeric_threshold_key(
        above=1000001.0
    )
    assert numeric_threshold_key(above=-0.0) == numeric_threshold_key(above=0.0)


def test_watch_capabilities_export_and_emission_remediation() -> None:
    """Capabilities export covers every WatchTriggerKind; emission validator allows optional recheck_at."""
    caps = get_watch_capabilities()
    expected_kinds = {k.value for k in WatchTriggerKind}
    assert set(caps["triggers"].keys()) == expected_kinds
    assert "recheck_at" in caps["optional_fields"]
    assert "recheck_at" not in caps["required_fields"]
    for kind in expected_kinds:
        entry = caps["triggers"][kind]
        assert entry["provides"]
        assert entry["required"]

    prompt_text = format_watch_capabilities_prompt()
    for kind in expected_kinds:
        assert f"`{kind}`" in prompt_text
    assert "recheck_at" in prompt_text
    assert "Optional Expiration" in prompt_text

    now = _utc(2026, 12, 16, 14, 0)

    def _known_ent(eid: str) -> bool:
        return eid in {"person.doug", "light.loft_desk"}

    def _known_area(aid: str) -> bool:
        return aid == "living_room"

    # Missing watch object
    missing_watch = validate_watch_emission(
        None,
        space_id="first_floor",
        now_utc=now,
        known_entities=_known_ent,
        known_areas=_known_area,
    )
    assert len(missing_watch) == 1
    assert "watch is required" in missing_watch[0]

    # Omitted or null recheck_at -> accepted cleanly without remediation!
    assert (
        validate_watch_emission(
            {"triggers": [{"entity": "person.doug", "state": "Train Station"}]},
            space_id="first_floor",
            now_utc=now,
            known_entities=_known_ent,
            known_areas=_known_area,
        )
        == []
    )
    assert (
        validate_watch_emission(
            {
                "triggers": [],
                "recheck_at": None,
                "watching_summary": "Quiet safety-ceiling hold.",
            },
            space_id="first_floor",
            now_utc=now,
            known_entities=_known_ent,
            known_areas=_known_area,
        )
        == []
    )

    # Empty string recheck_at -> rejected for remediation
    empty_str_recheck = validate_watch_emission(
        {"triggers": [], "recheck_at": ""},
        space_id="first_floor",
        now_utc=now,
        known_entities=_known_ent,
        known_areas=_known_area,
    )
    assert any("recheck_at" in e for e in empty_str_recheck)

    # >12h recheck_at + unknown entity -> both reported clearly
    bad_combo = validate_watch_emission(
        {
            "triggers": [{"entity": "light.hallucinated", "state": "on"}],
            "recheck_at": (now + timedelta(hours=24)).isoformat(),
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=_known_ent,
        known_areas=_known_area,
    )
    assert any("exceeds maximum" in e for e in bad_combo)
    assert any("light.hallucinated" in e for e in bad_combo)

    # Strict emission validation rejects oversized for_minutes and unknown exclude with imperative wording
    strict_bad = validate_watch_emission(
        {
            "triggers": [
                {
                    "area": "living_room",
                    "domain": "light",
                    "condition": "all_off",
                    "exclude": ["light.missing"],
                    "for_minutes": 999,
                }
            ],
            "recheck_at": (now + timedelta(hours=2)).isoformat(),
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=_known_ent,
        known_areas=_known_area,
    )
    assert any("exceeds maximum 720m" in e for e in strict_bad)
    assert not any("capped" in e for e in strict_bad)

    # Valid watch with O(1) callable predicates passes cleanly
    ok = validate_watch_emission(
        {
            "triggers": [
                {"entity": "person.doug", "state": "Train Station"},
                {"area": "living_room", "domain": "light", "condition": "any_on"},
            ],
            "recheck_at": (now + timedelta(hours=4)).isoformat(),
            "watching_summary": "Waiting for Doug at Train Station or Living Room lights.",
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=_known_ent,
        known_areas=_known_area,
    )
    assert ok == []

    # Valid quiet hold (triggers=[] + explicit recheck_at) passes cleanly
    quiet = validate_watch_emission(
        {
            "triggers": [],
            "recheck_at": (now + timedelta(hours=8)).isoformat(),
            "watching_summary": "Quiet overnight hold.",
        },
        space_id="first_floor",
        now_utc=now,
        known_entities=_known_ent,
        known_areas=_known_area,
    )
    assert quiet == []


def test_media_player_tv_projector_vs_speaker_active_states() -> None:
    """TV & projector media players treat 'on' as active; speakers require playing/buffering."""
    assert (
        media_player_active_states(MediaPlayerDeviceClass.TV)
        == MEDIA_PLAYER_TV_ACTIVE_STATES
    )
    assert (
        media_player_active_states(MediaPlayerDeviceClass.PROJECTOR)
        == MEDIA_PLAYER_TV_ACTIVE_STATES
    )
    assert (
        media_player_active_states(MediaPlayerDeviceClass.SPEAKER)
        == MEDIA_PLAYER_PLAYING_STATES
    )
    assert (
        is_entity_active(
            "media_player.shield", MediaPlayerState.ON, MediaPlayerDeviceClass.TV
        )
        is True
    )
    assert (
        is_entity_active(
            "media_player.sonos", MediaPlayerState.ON, MediaPlayerDeviceClass.SPEAKER
        )
        is False
    )
    assert (
        is_entity_active(
            "media_player.sonos",
            MediaPlayerState.BUFFERING,
            MediaPlayerDeviceClass.SPEAKER,
        )
        is True
    )

    now = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
    w_tv = build_default_watch(
        space_id="loft",
        presence_sensors=["media_player.shield"],
        has_unoccupied_schedule=True,
        now_utc=now,
        entities={
            "media_player.shield": EntitySnapshot(
                "media_player.shield",
                MediaPlayerState.OFF,
                now,
                device_class=MediaPlayerDeviceClass.TV,
            )
        },
    )
    assert isinstance(w_tv.triggers[0], EntityTrigger)
    assert w_tv.triggers[0].states == MEDIA_PLAYER_TV_ACTIVE_STATES


def test_estimate_certainty_and_numeric_entered_utc_and_persisted_watch_roundtrip() -> (
    None
):
    """Historical entry estimation back-calculates exact crossing timestamps; persistence preserves past recheck_at."""
    t0 = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
    now = t0 + timedelta(minutes=60)

    # 1. Occupied > 70: sensor A on since t0 (60m), sensor B on since t0+58m (2m) -> crossed at t0!
    snaps_occ = [
        EntitySnapshot(
            "binary_sensor.a",
            STATE_ON,
            t0,
            device_class=BinarySensorDeviceClass.OCCUPANCY,
        ),
        EntitySnapshot(
            "binary_sensor.b",
            STATE_ON,
            t0 + timedelta(minutes=58),
            device_class=BinarySensorDeviceClass.OCCUPANCY,
        ),
    ]
    assert (
        estimate_certainty_entered_utc(
            snaps_occ, now, axis=CertaintyAxis.OCCUPIED, above=70.0
        )
        == t0
    )
    # Occupied > 90 only became true when B turned on at t0+58m!
    assert estimate_certainty_entered_utc(
        snaps_occ, now, axis=CertaintyAxis.OCCUPIED, above=90.0
    ) == t0 + timedelta(minutes=58)

    # 2. Unoccupied > 70: sensor A off at t0, sensor B off at t0+10m -> B crosses 75 at t0+15m!
    snaps_unocc = [
        EntitySnapshot(
            "binary_sensor.a",
            STATE_OFF,
            t0,
            device_class=BinarySensorDeviceClass.OCCUPANCY,
        ),
        EntitySnapshot(
            "binary_sensor.b",
            STATE_OFF,
            t0 + timedelta(minutes=10),
            device_class=BinarySensorDeviceClass.OCCUPANCY,
        ),
    ]
    assert estimate_certainty_entered_utc(
        snaps_unocc,
        t0 + timedelta(minutes=25),
        axis=CertaintyAxis.UNOCCUPIED,
        above=70.0,
    ) == t0 + timedelta(minutes=15)

    # 3. Alarm armed_away pins unoccupied=100 since alarm_last_changed_utc
    alarm_at = t0 + timedelta(minutes=5)
    assert (
        estimate_certainty_entered_utc(
            snaps_occ,
            now,
            axis=CertaintyAxis.UNOCCUPIED,
            above=90.0,
            alarm_state=AlarmControlPanelState.ARMED_AWAY,
            alarm_last_changed_utc=alarm_at,
        )
        == alarm_at
    )
    # 3b. LOW-2: If sensors were ALREADY vacant longer before alarm armed away, preserve earlier timestamp
    snaps_long_vacant = [
        EntitySnapshot(
            "binary_sensor.a",
            STATE_OFF,
            t0 - timedelta(hours=2),
            device_class=BinarySensorDeviceClass.OCCUPANCY,
        )
    ]
    assert estimate_certainty_entered_utc(
        snaps_long_vacant,
        now,
        axis=CertaintyAxis.UNOCCUPIED,
        above=70.0,
        alarm_state=AlarmControlPanelState.ARMED_AWAY,
        alarm_last_changed_utc=now - timedelta(minutes=5),
    ) == (t0 - timedelta(hours=2) + timedelta(minutes=5))

    # 4. Numeric history back-calculation across wobble stays continuous back to t0
    num_snap = EntitySnapshot(
        "sensor.tv_power",
        "122.0",
        t0 + timedelta(minutes=58),
        numeric_value=122.0,
    )
    num_hist = (
        EntityTransition("5.0", t0 - timedelta(minutes=10)),
        EntityTransition("120.0", t0),
        EntityTransition("118.5", t0 + timedelta(minutes=20)),
        EntityTransition("122.0", t0 + timedelta(minutes=58)),
    )
    assert (
        estimate_numeric_entered_utc(num_snap, now, above=50.0, history=num_hist) == t0
    )

    # 5. Persisted watch round-trip preserves past recheck_at_utc verbatim
    past_watch = SpaceWatch(
        space_id="loft",
        triggers=(
            AllOfTrigger(
                leaves=(
                    EntityTrigger(
                        "media_player.shield",
                        not_states=("on", "playing"),
                        for_minutes=5.0,
                    ),
                    EntityTrigger(
                        "light.movie_light", states=("off",), for_minutes=5.0
                    ),
                )
            ),
        ),
        recheck_at_utc=t0,
        watching_summary="Movie wrap-up",
        is_default=False,
        is_safety_ceiling=False,
        created_at_utc=t0 - timedelta(hours=1),
    )
    restored = deserialize_persisted_watch(past_watch.to_dict(), space_id="loft")
    assert restored is not None
    assert restored.recheck_at_utc == t0
    assert restored.watching_summary == "Movie wrap-up"
    assert len(restored.triggers) == 1
    assert deserialize_persisted_watch({"bad": True}, space_id="loft") is None


def test_validate_spaces_watches_passes_reference_and_live_utc() -> None:
    """validate_spaces_watches forwards reference_utc (or explicit live_utc) to find_satisfied_triggers."""
    from custom_components.hvac_butler.ai_validation import validate_spaces_watches

    ref_utc = _utc(2026, 12, 26, 21, 0)
    live_override = _utc(2026, 12, 26, 21, 1)
    seen: list[datetime] = []

    def _capture(sid: str, raw_w: object, now_u: datetime) -> list[str]:
        seen.append(now_u)
        return []

    payload = {
        "spaces": {
            "loft": {
                "watch": {
                    "triggers": [{"entity": "light.movie_light", "state": "on"}],
                    "recheck_at": "2026-12-26T22:00:00+00:00",
                    "watching_summary": "Watch.",
                }
            }
        }
    }
    assert (
        validate_spaces_watches(
            payload,
            ["loft"],
            reference_utc=ref_utc,
            is_known_entity=lambda eid, sid: eid == "light.movie_light",
            is_known_area=lambda aid: False,
            find_satisfied_triggers=_capture,
        )
        == []
    )
    assert seen == [ref_utc]

    seen.clear()
    assert (
        validate_spaces_watches(
            payload,
            ["loft"],
            reference_utc=ref_utc,
            live_utc=live_override,
            is_known_entity=lambda eid, sid: eid == "light.movie_light",
            is_known_area=lambda aid: False,
            find_satisfied_triggers=_capture,
        )
        == []
    )
    assert seen == [live_override]
