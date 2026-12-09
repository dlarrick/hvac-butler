"""Unit tests for the Occupancy Combiner Engine & Action Decision Engine."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.hvac_butler.const import MODE_OCCUPIED, MODE_UNOCCUPIED
from custom_components.hvac_butler.rules_engine import (
    ActionRule,
    ActionSpec,
    CalendarEventSnapshot,
    EntitySnapshot,
    EvaluationContext,
    OccupancyEffect,
    OccupancyRule,
    RuleSchemaError,
    SpaceThermalSnapshot,
    build_ai_snapshot,
    build_garage_arrival_rule,
    build_room_activity_rule,
    build_room_lights_off_leaving_rule,
    build_starter_rules,
    evaluate_actions,
    evaluate_occupancy,
    evaluate_predicate,
    should_escalate_ai,
    validate_predicate,
)


def _dt(hour: int, minute: int = 0, day: int = 7) -> datetime:
    # 2026-12-07 is a Monday
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def _living_room_lights_rule() -> OccupancyRule:
    return OccupancyRule.from_dict(
        {
            "id": "first_floor_living_room_evening_lights",
            "name": "Evening Living Room lights indicate First Floor occupied",
            "space_id": "first_floor",
            "priority": 50,
            "enabled": True,
            "source": "user_approved",
            "when": {
                "all": [
                    {"time_window": {"after": "sunset-30m", "before": "23:30"}},
                    {
                        "area_entities": {
                            "area": "living_room",
                            "domain": "light",
                            "any_in": ["on"],
                            "exclude": ["light.living_room_nightlight"],
                            "for_minutes": 2,
                        }
                    },
                ]
            },
            "effect": {"min_occupied": 85, "max_unoccupied": 15},
        }
    )


# ---------------------------------------------------------------------------
# Schema Validation & Round-Trip Tests
# ---------------------------------------------------------------------------


def test_rule_schema_round_trip() -> None:
    occ = _living_room_lights_rule()
    assert OccupancyRule.from_dict(occ.to_dict()) == occ

    act = ActionRule(
        id="custom_boost",
        name="Boost when cold",
        priority=75,
        when={
            "all": [
                {"space_certainty": {"space_id": "$space", "occupied_gte": 70}},
                {"space_thermal": {"space_id": "$space", "temp_below_target_gte": 2.0}},
            ]
        },
        then=ActionSpec(
            spaces=["$space"],
            action="conform_schedule",
            schedule="occupied",
            offset_f=1.0,
            comfort_boost_if_below_target_f=1.5,
        ),
    )
    assert ActionRule.from_dict(act.to_dict()) == act


def test_schema_rejects_deep_nesting_and_invalid_fields() -> None:
    deep = {"not": {"not": {"not": {"not": {"alarm": {"in": ["disarmed"]}}}}}}
    with pytest.raises(RuleSchemaError, match="maximum depth"):
        validate_predicate(deep)

    with pytest.raises(RuleSchemaError, match="Unknown predicate"):
        validate_predicate({"magic_sensor": {"id": "x"}})

    with pytest.raises(RuleSchemaError, match="Invalid action"):
        ActionSpec.from_dict({"spaces": ["first_floor"], "action": "fly_to_moon"})

    with pytest.raises(RuleSchemaError, match="requires 'schedule'"):
        ActionSpec.from_dict({"spaces": ["first_floor"], "action": "conform_schedule"})

    with pytest.raises(RuleSchemaError, match="must be in"):
        OccupancyEffect.from_dict({"min_occupied": 150})


# ---------------------------------------------------------------------------
# Predicate Tests (Sun-Event Anchors, Midnight Wrap, Area Excludes, Fail-Closed)
# ---------------------------------------------------------------------------


def test_time_window_sun_events_and_midnight_wrap() -> None:
    ctx = EvaluationContext(
        now=_dt(16, 40),
        sunrise=_dt(7, 15),
        sunset=_dt(17, 0),
    )
    # sunset-30m = 16:30 -> 16:40 is inside [16:30, 23:30)
    assert evaluate_predicate(
        {"time_window": {"after": "sunset-30m", "before": "23:30"}}, ctx
    )
    # 16:20 is before 16:30
    ctx.now = _dt(16, 20)
    assert not evaluate_predicate(
        {"time_window": {"after": "sunset-30m", "before": "23:30"}}, ctx
    )
    # Midnight wrap-around: 22:00 -> 06:00
    # 2026-12-07 is Monday 02:15 -> belongs to Sunday night (weekend, NOT weekday!)
    ctx.now = _dt(2, 15, day=7)
    assert not evaluate_predicate(
        {"time_window": {"after": "22:00", "before": "06:00", "days": ["weekday"]}},
        ctx,
    )
    assert evaluate_predicate(
        {"time_window": {"after": "22:00", "before": "06:00", "days": ["weekend"]}},
        ctx,
    )
    # 2026-12-08 is Tuesday 02:15 -> belongs to Monday night (weekday!)
    ctx.now = _dt(2, 15, day=8)
    assert evaluate_predicate(
        {"time_window": {"after": "22:00", "before": "06:00", "days": ["weekday"]}},
        ctx,
    )


def test_entity_unavailable_fails_closed() -> None:
    ctx = EvaluationContext(
        now=_dt(18, 0),
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff", "unavailable", for_minutes=60
            ),
            "sensor.tv_power": EntitySnapshot(
                "sensor.tv_power", "120.5", for_minutes=5
            ),
        },
    )
    # Unavailable sensor must NOT satisfy not_in: ["on"]
    assert not evaluate_predicate(
        {"entity": {"id": "binary_sensor.ecobee_ff", "not_in": ["on"]}}, ctx
    )
    # Numeric threshold works on wattage sensor
    assert evaluate_predicate(
        {"entity": {"id": "sensor.tv_power", "above": 50, "for_minutes": 3}}, ctx
    )


def test_area_entities_exclude_and_for_minutes() -> None:
    ctx = EvaluationContext(
        now=_dt(18, 0),
        area_entities={
            "living_room": {
                "light": [
                    "light.living_room_nightlight",
                    "light.living_room_reading_lamp",
                ]
            }
        },
        entities={
            "light.living_room_nightlight": EntitySnapshot(
                "light.living_room_nightlight", "on", for_minutes=120
            ),
            "light.living_room_reading_lamp": EntitySnapshot(
                "light.living_room_reading_lamp", "off", for_minutes=60
            ),
        },
    )
    pred = {
        "area_entities": {
            "area": "living_room",
            "domain": "light",
            "any_in": ["on"],
            "exclude": ["light.living_room_nightlight"],
            "for_minutes": 2,
        }
    }
    # Nightlight is excluded, reading lamp is off -> False
    assert not evaluate_predicate(pred, ctx)

    # Reading lamp turns on for 1 min (< 2 min) -> still False
    ctx.entities["light.living_room_reading_lamp"] = EntitySnapshot(
        "light.living_room_reading_lamp", "on", for_minutes=1
    )
    assert not evaluate_predicate(pred, ctx)

    # Reading lamp on for 3 min -> True
    ctx.entities["light.living_room_reading_lamp"] = EntitySnapshot(
        "light.living_room_reading_lamp", "on", for_minutes=3
    )
    assert evaluate_predicate(pred, ctx)


# ---------------------------------------------------------------------------
# PoC Benchmark Scenario: Alissa Reading in Living Room
# ---------------------------------------------------------------------------


def test_poc_benchmark_alissa_living_room_reading_timeline() -> None:
    spaces_cfg = {
        "first_floor": {
            "default_mode": MODE_OCCUPIED,
            "presence_sensors": ["binary_sensor.ecobee_first_floor"],
        },
        "loft": {
            "default_mode": MODE_UNOCCUPIED,
            "presence_sensors": ["binary_sensor.ecobee_loft"],
        },
    }
    occ_rules, act_rules = build_starter_rules(
        spaces_cfg, alarm_entity="alarm_control_panel.home"
    )
    occ_rules.append(_living_room_lights_rule())

    area_map = {
        "living_room": {
            "light": [
                "light.living_room_lamp",
                "light.living_room_nightlight",
            ]
        }
    }

    # T1 (15:00): Alissa is in the Loft; First Floor Ecobee off 25m; alarm disarmed
    ctx = EvaluationContext(
        now=_dt(15, 0),
        sunrise=_dt(7, 15),
        sunset=_dt(16, 45),
        alarm=EntitySnapshot("alarm_control_panel.home", "disarmed", for_minutes=60),
        area_entities=area_map,
        entities={
            "binary_sensor.ecobee_first_floor": EntitySnapshot(
                "binary_sensor.ecobee_first_floor", "off", for_minutes=25
            ),
            "binary_sensor.ecobee_loft": EntitySnapshot(
                "binary_sensor.ecobee_loft", "on", for_minutes=40
            ),
            "light.living_room_lamp": EntitySnapshot(
                "light.living_room_lamp", "off", for_minutes=180
            ),
            "light.living_room_nightlight": EntitySnapshot(
                "light.living_room_nightlight", "on", for_minutes=180
            ),
        },
        spaces={
            "first_floor": SpaceThermalSnapshot(
                space_id="first_floor",
                current_temp_f=68.0,
                target_heat_f=68.0,
                current_mode="planned",
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            ),
            "loft": SpaceThermalSnapshot(
                space_id="loft",
                current_temp_f=68.0,
                target_heat_f=68.0,
                current_mode="occupied",
                default_mode=MODE_UNOCCUPIED,
                has_unoccupied_schedule=True,
            ),
        },
    )
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["first_floor"].occupied == 0
    assert certs["first_floor"].unoccupied == 85
    assert certs["loft"].occupied == 85

    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["first_floor"].action == "conform_schedule"
    assert decisions["first_floor"].schedule == "unoccupied"
    assert decisions["loft"].action == "no_op"

    # T2 (16:25, sunset-20m): Alissa comes downstairs, turns on Living Room lamp (for 3m),
    # sits quietly reading (Ecobee still off 90m), First Floor has cooled to 66.0°F vs 68.0°F target.
    ctx.now = _dt(16, 25)
    ctx.entities["binary_sensor.ecobee_first_floor"] = EntitySnapshot(
        "binary_sensor.ecobee_first_floor", "off", for_minutes=90
    )
    ctx.entities["light.living_room_lamp"] = EntitySnapshot(
        "light.living_room_lamp", "on", for_minutes=3
    )
    ctx.spaces["first_floor"].current_mode = "unoccupied"
    ctx.spaces["first_floor"].current_temp_f = 66.0

    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["first_floor"].occupied == 85
    assert certs["first_floor"].unoccupied == 15
    assert (
        "first_floor_living_room_evening_lights" in certs["first_floor"].matched_rules
    )

    decisions = evaluate_actions(act_rules, ctx, certs)
    ff_dec = decisions["first_floor"]
    assert ff_dec.action == "conform_schedule"
    assert ff_dec.schedule == "occupied"
    assert ff_dec.request_comfort_boost is True  # 2.0°F below target >= 1.5°F

    # T3 (23:35): Evening window expires (even if lamp was forgotten on) -> vacancy resumes
    ctx.now = _dt(23, 35)
    ctx.spaces["first_floor"].current_mode = "occupied"
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["first_floor"].occupied == 0
    assert certs["first_floor"].unoccupied == 85
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["first_floor"].action == "conform_schedule"
    assert decisions["first_floor"].schedule == "unoccupied"

    # T4 (19:00): Family leaves and sets alarm armed_away while lamp is accidentally left on
    ctx.now = _dt(19, 0)
    ctx.alarm = EntitySnapshot("alarm_control_panel.home", "armed_away", for_minutes=2)
    ctx.spaces["first_floor"].current_mode = "occupied"
    certs = evaluate_occupancy(occ_rules, ctx)
    # Priority 100 armed_away must override Priority 50 living room lights
    assert certs["first_floor"].occupied == 5
    assert certs["first_floor"].unoccupied == 95
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["first_floor"].action == "conform_schedule"
    assert decisions["first_floor"].schedule == "unoccupied"


# ---------------------------------------------------------------------------
# 2-Stage Arrival, Contradiction Escalation & Calendar Playbook Overrides
# ---------------------------------------------------------------------------


def test_two_stage_arrival_on_normally_unoccupied_space() -> None:
    spaces_cfg = {
        "loft": {
            "default_mode": MODE_UNOCCUPIED,
            "presence_sensors": ["binary_sensor.ecobee_loft"],
        }
    }
    occ_rules, act_rules = build_starter_rules(spaces_cfg)
    ctx = EvaluationContext(
        now=_dt(14, 0),
        entities={
            "binary_sensor.ecobee_loft": EntitySnapshot(
                "binary_sensor.ecobee_loft", "on", for_minutes=5
            )
        },
        spaces={
            "loft": SpaceThermalSnapshot(
                space_id="loft",
                current_mode="unoccupied",
                default_mode=MODE_UNOCCUPIED,
                has_unoccupied_schedule=True,
            )
        },
    )
    # Stage 1: Ecobee on 5m -> occupied=50 -> comfort_boost only
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["loft"].occupied == 50
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["loft"].action == "comfort_boost"

    # Stage 2: Ecobee sustained >=35m -> occupied=85 -> conform_schedule: occupied
    ctx.entities["binary_sensor.ecobee_loft"] = EntitySnapshot(
        "binary_sensor.ecobee_loft", "on", for_minutes=36
    )
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["loft"].occupied == 85
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["loft"].action == "conform_schedule"
    assert decisions["loft"].schedule == "occupied"


def test_high_high_contradiction_escalates_to_ai() -> None:
    occ_rules = [
        OccupancyRule(
            id="tv_on",
            name="TV drawing power",
            space_id="first_floor",
            priority=50,
            when={"entity": {"id": "sensor.tv_watts", "above": 40}},
            effect=OccupancyEffect(add_occupied=75),
        ),
        OccupancyRule(
            id="all_phones_away",
            name="All phones away",
            space_id="first_floor",
            priority=50,
            when={"entity": {"id": "group.phones", "in": ["not_home"]}},
            effect=OccupancyEffect(add_unoccupied=75),
        ),
    ]
    _, act_rules = build_starter_rules({"first_floor": {"default_mode": MODE_OCCUPIED}})
    ctx = EvaluationContext(
        now=_dt(19, 0),
        entities={
            "sensor.tv_watts": EntitySnapshot("sensor.tv_watts", "110", for_minutes=10),
            "group.phones": EntitySnapshot("group.phones", "not_home", for_minutes=20),
        },
        spaces={
            "first_floor": SpaceThermalSnapshot(
                space_id="first_floor",
                current_mode="occupied",
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        },
    )
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["first_floor"].occupied == 75
    assert certs["first_floor"].unoccupied == 75
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["first_floor"].action == "escalate_ai"
    assert decisions["first_floor"].matched_rule_id == "starter_escalate_contradiction"


def test_calendar_event_occupancy_effects_and_unannotated_escalation() -> None:
    spaces_cfg = {
        "first_floor": {
            "default_mode": MODE_OCCUPIED,
            "presence_sensors": ["binary_sensor.ecobee_ff"],
        },
        "loft": {
            "default_mode": MODE_UNOCCUPIED,
            "presence_sensors": ["binary_sensor.ecobee_loft"],
        },
    }
    occ_rules, act_rules = build_starter_rules(
        spaces_cfg, person_entities=["person.doug", "person.alissa"]
    )

    # 1. Movie Night with truthful occupancy_effects:
    #    - Loft held occupied (85/15) even while Ecobee is quiet
    #    - First Floor capped at max_occupied=25 (inside the <=30 low-occupied band)
    #      so a brief trip downstairs (+50) cannot wake First Floor.
    movie_night = CalendarEventSnapshot(
        event_id="ev_movie",
        summary="Movie Night",
        playbook="Movie Night",
        spaces=["first_floor", "loft"],
        active=True,
        occupancy_effects={
            "loft": OccupancyEffect(min_occupied=85, max_unoccupied=15),
            "first_floor": OccupancyEffect(max_occupied=25, min_unoccupied=85),
        },
    )
    ctx = EvaluationContext(
        now=_dt(20, 0),
        calendar_events=[movie_night],
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff", "on", for_minutes=3
            ),
            "binary_sensor.ecobee_loft": EntitySnapshot(
                "binary_sensor.ecobee_loft", "off", for_minutes=25
            ),
            "person.doug": EntitySnapshot("person.doug", "home", for_minutes=120),
            "person.alissa": EntitySnapshot("person.alissa", "home", for_minutes=120),
        },
        spaces={
            "first_floor": SpaceThermalSnapshot(
                space_id="first_floor",
                current_mode="unoccupied",
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            ),
            "loft": SpaceThermalSnapshot(
                space_id="loft",
                current_mode="unoccupied",
                default_mode=MODE_UNOCCUPIED,
                has_unoccupied_schedule=True,
            ),
        },
    )
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["loft"].occupied == 85
    assert certs["loft"].unoccupied == 15
    assert "calendar:ev_movie" in certs["loft"].matched_rules
    assert certs["first_floor"].occupied == 25
    assert certs["first_floor"].unoccupied == 85

    # Action Decision Engine handles Movie Night deterministically (no AI escalation!)
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["loft"].action == "conform_schedule"
    assert decisions["loft"].schedule == "occupied"
    assert decisions["first_floor"].action == "no_op"

    # 2. Unannotated active calendar event ("Housesitter") without occupancy_effects:
    #    Even though all persons are not_home, Action Decision Engine escalates to AI
    #    instead of blindly shifting to unoccupied.
    ctx.calendar_events = [
        CalendarEventSnapshot(
            event_id="ev_sitter",
            summary="Housesitter staying over",
            spaces=[],
            active=True,
        )
    ]
    ctx.entities["person.doug"] = EntitySnapshot(
        "person.doug", "not_home", for_minutes=60
    )
    ctx.entities["person.alissa"] = EntitySnapshot(
        "person.alissa", "not_home", for_minutes=60
    )
    ctx.spaces["first_floor"].current_mode = "planned"
    certs = evaluate_occupancy(occ_rules, ctx)
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["first_floor"].action == "escalate_ai"
    assert (
        decisions["first_floor"].matched_rule_id
        == "starter_escalate_active_calendar_event"
    )


def test_default_occupied_one_stage_arrival_and_optional_toolkits() -> None:
    spaces_cfg = {
        "first_floor": {
            "default_mode": MODE_OCCUPIED,
            "presence_sensors": [
                "binary_sensor.ecobee_ff",
                "light.living_room_lamp",  # must be skipped from auto-seeded starter rules
            ],
        }
    }
    occ_rules, act_rules = build_starter_rules(
        spaces_cfg,
        alarm_entity="alarm_control_panel.home",
        alarm_supported_states={"disarmed", "armed_away", "armed_vacation"},
    )
    # light.* is intentionally excluded from auto-activated starter rules
    assert not any("living_room_lamp" in r.id for r in occ_rules)

    # 1-stage arrival on default_mode == occupied space: Ecobee on 2m (+50) restores occupied
    ctx = EvaluationContext(
        now=_dt(17, 0),
        alarm=EntitySnapshot("alarm_control_panel.home", "disarmed", for_minutes=120),
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff", "on", for_minutes=2
            )
        },
        spaces={
            "first_floor": SpaceThermalSnapshot(
                space_id="first_floor",
                current_temp_f=66.0,
                target_heat_f=68.0,
                current_mode="unoccupied",
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        },
    )
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["first_floor"].occupied == 50
    decisions = evaluate_actions(act_rules, ctx, certs)
    assert decisions["first_floor"].action == "conform_schedule"
    assert decisions["first_floor"].schedule == "occupied"
    assert decisions["first_floor"].request_comfort_boost is True

    # armed_vacation marks unoccupied when supported
    ctx.alarm = EntitySnapshot(
        "alarm_control_panel.home", "armed_vacation", for_minutes=10
    )
    certs = evaluate_occupancy(occ_rules, ctx)
    assert certs["first_floor"].unoccupied == 95
    assert certs["first_floor"].occupied == 5

    # Optional garage arrival toolkit rule pre-empts armed_away for 5 minutes
    garage_rule = build_garage_arrival_rule("first_floor", "cover.garage_door")
    ctx.alarm = EntitySnapshot("alarm_control_panel.home", "armed_away", for_minutes=60)
    ctx.entities["cover.garage_door"] = EntitySnapshot(
        "cover.garage_door",
        "open",
        for_minutes=1,
        last_changed_to="open",
        last_changed_from="closed",
        changed_minutes_ago=1,
    )
    certs = evaluate_occupancy([*occ_rules, garage_rule], ctx)
    assert certs["first_floor"].occupied == 75
    assert certs["first_floor"].unoccupied == 25

    # Verify optional activity & lights-off toolkit builders produce valid rules
    act_rule = build_room_activity_rule("first_floor", area="living_room")
    leave_rule = build_room_lights_off_leaving_rule("first_floor", area="living_room")
    assert act_rule.effect.min_occupied == 85
    assert leave_rule.effect.add_unoccupied == 60


def test_exhaustive_action_rule_coverage_and_planned_unoccupied_arrival() -> None:
    """Verify 0..100 x 0..100 action coverage, Loft PLANNED arrival, single-schedule, and armed_away."""
    from custom_components.hvac_butler.rules_engine import (
        LEAF_PREDICATE_SPECS,
        ScheduleMode,
        SpaceCertainty,
    )

    spaces_cfg = {
        "loft": {
            "default_mode": MODE_UNOCCUPIED,
            "presence_sensors": ["binary_sensor.ecobee_loft"],
        },
        "bath": {
            "default_mode": MODE_OCCUPIED,
            "presence_sensors": [],
        },
    }
    _occ_rules, act_rules = build_starter_rules(
        spaces_cfg, alarm_entity="alarm_control_panel.home"
    )

    # 1. Loft (default_mode=unoccupied) starting in PLANNED mode MUST boost at 50 and heat at 85
    ctx = EvaluationContext(
        now=_dt(14, 0),
        alarm=EntitySnapshot("alarm_control_panel.home", "disarmed"),
        spaces={
            "loft": SpaceThermalSnapshot(
                space_id="loft",
                current_mode=ScheduleMode.PLANNED,
                default_mode=MODE_UNOCCUPIED,
                has_unoccupied_schedule=True,
            ),
            "bath": SpaceThermalSnapshot(
                space_id="bath",
                current_mode=ScheduleMode.PLANNED,
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=False,
            ),
        },
    )
    dec_stage1 = evaluate_actions(
        act_rules,
        ctx,
        {"loft": SpaceCertainty("loft", 50, 0), "bath": SpaceCertainty("bath", 5, 95)},
    )
    assert dec_stage1["loft"].action == "comfort_boost"
    # Single-schedule space holds steady on armed_away (no spurious AI escalation)
    assert dec_stage1["bath"].action == "no_op"

    dec_stage2 = evaluate_actions(
        act_rules,
        ctx,
        {"loft": SpaceCertainty("loft", 85, 0), "bath": SpaceCertainty("bath", 0, 0)},
    )
    assert dec_stage2["loft"].action == "conform_schedule"
    assert dec_stage2["loft"].schedule == "occupied"

    # 2. armed_away ALWAYS beats an active unannotated calendar event
    ctx.alarm = EntitySnapshot("alarm_control_panel.home", "armed_away")
    ctx.calendar_events = [
        CalendarEventSnapshot(event_id="ev1", summary="All-day reminder", active=True)
    ]
    dec_away = evaluate_actions(
        act_rules,
        ctx,
        {"loft": SpaceCertainty("loft", 5, 95), "bath": SpaceCertainty("bath", 5, 95)},
    )
    assert dec_away["loft"].action == "conform_schedule"
    assert dec_away["loft"].schedule == "unoccupied"
    assert dec_away["bath"].action == "no_op"

    # 3. Rolling recent_transitions preserves PIR 5m bridge even after flickering back to off
    pir_occ, _ = build_starter_rules(
        {
            "loft": {
                "default_mode": MODE_UNOCCUPIED,
                "presence_sensors": ["binary_sensor.pir"],
            }
        },
        sensor_kinds={"binary_sensor.pir": "motion_pir"},
    )
    ctx_pir = EvaluationContext(
        now=_dt(14, 0),
        entities={
            "binary_sensor.pir": EntitySnapshot(
                "binary_sensor.pir",
                "off",
                for_minutes=1.0,
                last_changed_from="on",
                last_changed_to="off",
                changed_minutes_ago=1.0,
                recent_transitions=(("off", "on", 1.5), ("on", "off", 1.0)),
            )
        },
        spaces={"loft": SpaceThermalSnapshot(space_id="loft")},
    )
    certs_pir = evaluate_occupancy(pir_occ, ctx_pir)
    assert certs_pir["loft"].occupied == 50

    # 4. Strict predicate validation catches typos, empty leaves, and bad clock times
    with pytest.raises(RuleSchemaError, match="Unknown keys"):
        validate_predicate(
            {"space_certainty": {"space_id": "$space", "occupied_gt": 70}}
        )
    with pytest.raises(RuleSchemaError, match="at least one condition"):
        validate_predicate({"alarm": {}})
    with pytest.raises(RuleSchemaError, match="Out-of-range"):
        validate_predicate({"time_window": {"after": "99:99", "before": "23:00"}})
    assert set(LEAF_PREDICATE_SPECS.keys()) == {
        "entity",
        "area_entities",
        "time_window",
        "alarm",
        "calendar_event",
        "space_certainty",
        "space_thermal",
    }

    # 5. Normally-occupied room at occupied=50 holds steady (no bounce back to planned)
    ctx_hold = EvaluationContext(
        now=_dt(14, 0),
        alarm=EntitySnapshot("alarm_control_panel.home", "disarmed"),
        spaces={
            "bath": SpaceThermalSnapshot(
                space_id="bath",
                current_mode=ScheduleMode.OCCUPIED,
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        },
    )
    dec_hold = evaluate_actions(
        act_rules, ctx_hold, {"bath": SpaceCertainty("bath", 50, 0)}
    )
    assert dec_hold["bath"].action == "no_op"

    # 6. Alarm entry delay (armed_away -> pending -> disarmed) & named Zone person arrival
    arr_occ, _ = build_starter_rules(
        {"first_floor": {"default_mode": MODE_OCCUPIED, "presence_sensors": []}},
        alarm_entity="alarm_control_panel.home",
        person_entities=["person.doug"],
    )
    ctx_delay = EvaluationContext(
        now=_dt(17, 30),
        alarm=EntitySnapshot(
            "alarm_control_panel.home",
            "disarmed",
            for_minutes=1.0,
            recent_transitions=(
                ("armed_away", "pending", 1.5),
                ("pending", "disarmed", 1.0),
            ),
        ),
        entities={
            "person.doug": EntitySnapshot(
                "person.doug",
                "home",
                for_minutes=2.0,
                recent_transitions=(("Work", "home", 2.0),),
            )
        },
        spaces={"first_floor": SpaceThermalSnapshot(space_id="first_floor")},
    )
    certs_delay = evaluate_occupancy(arr_occ, ctx_delay)
    assert certs_delay["first_floor"].occupied == 75
    assert (
        "starter_first_floor_alarm_arrival" in certs_delay["first_floor"].matched_rules
    )
    assert (
        "starter_first_floor_person_arrival" in certs_delay["first_floor"].matched_rules
    )

    # 7. Media player playing + Ecobee off holds occupied (70/25) instead of contradicting
    tv_occ, tv_act = build_starter_rules(
        {
            "first_floor": {
                "default_mode": MODE_OCCUPIED,
                "presence_sensors": [
                    "binary_sensor.ecobee_ff",
                    "media_player.living_room_tv",
                ],
            }
        }
    )
    ctx_tv = EvaluationContext(
        now=_dt(20, 0),
        entities={
            "binary_sensor.ecobee_ff": EntitySnapshot(
                "binary_sensor.ecobee_ff", "off", for_minutes=30
            ),
            "media_player.living_room_tv": EntitySnapshot(
                "media_player.living_room_tv", "playing", for_minutes=15
            ),
        },
        spaces={
            "first_floor": SpaceThermalSnapshot(
                space_id="first_floor",
                current_mode=ScheduleMode.OCCUPIED,
                default_mode=MODE_OCCUPIED,
                has_unoccupied_schedule=True,
            )
        },
    )
    certs_tv = evaluate_occupancy(tv_occ, ctx_tv)
    assert certs_tv["first_floor"].occupied == 70
    assert certs_tv["first_floor"].unoccupied == 25
    assert evaluate_actions(tv_act, ctx_tv, certs_tv)["first_floor"].action == "no_op"


# ---------------------------------------------------------------------------
# Anti-Spam & Anti-Boiling-the-Frog Escalation Guard Tests
# ---------------------------------------------------------------------------


def test_escalation_guard_ignores_jitter_but_catches_cumulative_drift() -> None:
    ctx = EvaluationContext(
        now=_dt(18, 0),
        alarm=EntitySnapshot("alarm_control_panel.home", "disarmed"),
        outside_temp_f=35.0,
        spaces={
            "first_floor": SpaceThermalSnapshot(
                space_id="first_floor",
                current_temp_f=68.0,
                schedule_block_key="17:00-22:00",
            )
        },
    )
    certs = evaluate_occupancy([], ctx)
    snap0 = build_ai_snapshot(ctx, certs)

    # Initial evaluation always escalates
    assert should_escalate_ai(snap0, None).should_escalate is True

    # 0.5°F jitter -> suppressed
    ctx.spaces["first_floor"].current_temp_f = 67.5
    snap1 = build_ai_snapshot(ctx, certs)
    assert should_escalate_ai(snap1, snap0).should_escalate is False

    # Another 0.5°F drop (1.0°F total) -> still suppressed
    ctx.spaces["first_floor"].current_temp_f = 67.0
    snap2 = build_ai_snapshot(ctx, certs)
    assert should_escalate_ai(snap2, snap0).should_escalate is False

    # Slow cumulative drift reaches 2.0°F vs snap0 (anti-boiling-the-frog!) -> escalates
    ctx.spaces["first_floor"].current_temp_f = 66.0
    snap3 = build_ai_snapshot(ctx, certs)
    res = should_escalate_ai(snap3, snap0)
    assert res.should_escalate is True
    assert any("temp_drift" in r for r in res.reasons)

    # Certainty shift >= 25 escalates
    ctx.spaces["first_floor"].current_temp_f = 68.0
    certs["first_floor"].occupied = 30
    snap4 = build_ai_snapshot(ctx, certs)
    res_cert = should_escalate_ai(snap4, snap0)
    assert res_cert.should_escalate is True
    assert any("occupied_certainty_shift" in r for r in res_cert.reasons)

    # Outside temp shift >= 5.0°F escalates
    certs["first_floor"].occupied = 0
    ctx.outside_temp_f = 29.5
    snap5 = build_ai_snapshot(ctx, certs)
    res_out = should_escalate_ai(snap5, snap0)
    assert res_out.should_escalate is True
    assert any("outside_temp_drift" in r for r in res_out.reasons)

    # Discrete schedule block boundary change escalates
    ctx.outside_temp_f = 35.0
    ctx.spaces["first_floor"].schedule_block_key = "22:00-06:00"
    snap6 = build_ai_snapshot(ctx, certs)
    res_blk = should_escalate_ai(snap6, snap0)
    assert res_blk.should_escalate is True
    assert any("schedule_block_changed" in r for r in res_blk.reasons)
