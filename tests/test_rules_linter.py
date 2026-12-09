"""Tests for Two-Stage Rule Linter (Stage 1 deterministic + Stage 2 adversarial AI)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.const import MODE_OCCUPIED, MODE_UNOCCUPIED
from custom_components.hvac_butler.guardrails import GuardrailConfig
from custom_components.hvac_butler.rules_engine import (
    RULE_KIND_ACTION,
    RULE_KIND_OCCUPANCY,
    build_garage_arrival_rule,
    build_room_activity_rule,
    build_room_lights_off_leaving_rule,
    build_starter_rules,
)
from custom_components.hvac_butler.rules_linter import (
    async_review_rule_proposal,
    lint_rule,
)


def _setup_test_home(hass: HomeAssistant) -> str:
    """Register realistic test entities, alarm panel, and Living Room HA Area."""
    hass.states.async_set(
        "alarm_control_panel.home",
        "disarmed",
        {
            "supported_features": int(
                AlarmControlPanelEntityFeature.ARM_HOME
                | AlarmControlPanelEntityFeature.ARM_AWAY
            )
        },
    )
    hass.states.async_set("binary_sensor.ecobee_ff", "off")
    hass.states.async_set("binary_sensor.loft_pir", "off")
    hass.states.async_set("binary_sensor.office_mmwave", "off")
    hass.states.async_set("media_player.living_room_tv", "idle")
    hass.states.async_set("light.living_room_lamp", "off")
    hass.states.async_set("person.doug", "home")
    hass.states.async_set("cover.garage_door", "closed")

    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    entry = MockConfigEntry(domain="test_lights", data={})
    entry.add_to_hass(hass)

    living_area = area_reg.async_create("Living Room")
    dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test_lights", "lamp_1")},
        name="Living Room Lamp",
    )
    dev_reg.async_update_device(dev.id, area_id=living_area.id)
    ent_reg.async_get_or_create(
        "light", "test_lights", "living_room_lamp", device_id=dev.id
    )
    return living_area.id


async def test_starter_toolbox_rules_all_pass_deterministic_lint(
    hass: HomeAssistant,
) -> None:
    """Every rule emitted by the starter & optional toolbox must pass Stage 1 lint cleanly."""
    living_area_id = _setup_test_home(hass)
    spaces_cfg = {
        "first_floor": {
            "default_mode": MODE_OCCUPIED,
            "presence_sensors": [
                "binary_sensor.ecobee_ff",
                "media_player.living_room_tv",
                "light.living_room_lamp",
            ],
        },
        "loft": {
            "default_mode": MODE_UNOCCUPIED,
            "presence_sensors": [
                "binary_sensor.loft_pir",
                "binary_sensor.office_mmwave",
            ],
        },
    }
    sensor_kinds = {
        "binary_sensor.ecobee_ff": "occupancy_slow",
        "binary_sensor.loft_pir": "motion_pir",
        "binary_sensor.office_mmwave": "presence_mmwave",
        "media_player.living_room_tv": "supplemental",
    }
    occ_rules, act_rules = build_starter_rules(
        spaces_cfg,
        alarm_entity="alarm_control_panel.home",
        sensor_kinds=sensor_kinds,
        person_entities=["person.doug"],
    )
    occ_rules.extend(
        [
            build_room_activity_rule("first_floor", area=living_area_id),
            build_room_lights_off_leaving_rule("first_floor", area=living_area_id),
            build_garage_arrival_rule("first_floor", "cover.garage_door"),
        ]
    )
    configured_spaces = set(spaces_cfg.keys())

    for rule in occ_rules:
        res = lint_rule(
            hass,
            rule.to_dict(),
            RULE_KIND_OCCUPANCY,
            configured_space_ids=configured_spaces,
            alarm_entity="alarm_control_panel.home",
        )
        assert (
            res.valid
        ), f"Toolbox occupancy rule '{rule.id}' failed lint: {res.errors}"

    for rule in act_rules:
        res = lint_rule(
            hass,
            rule.to_dict(),
            RULE_KIND_ACTION,
            configured_space_ids=configured_spaces,
            alarm_entity="alarm_control_panel.home",
        )
        assert res.valid, f"Toolbox action rule '{rule.id}' failed lint: {res.errors}"


async def test_stage1_lint_catches_errors_and_warnings(hass: HomeAssistant) -> None:
    living_area_id = _setup_test_home(hass)
    spaces = {"first_floor", "loft"}

    # 1. Hallucinated 'armed_night' on panel that only supports home/away
    bad_alarm = {
        "id": "bad_alarm_rule",
        "name": "Night alarm",
        "space_id": "first_floor",
        "priority": 50,
        "when": {"alarm": {"in": ["armed_night"]}},
        "effect": {"min_unoccupied": 80},
    }
    res = lint_rule(
        hass,
        bad_alarm,
        RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert not res.valid
    assert any("armed_night" in e for e in res.errors)

    # 2. Priority >= 100 raising occupancy without guarding armed_away
    override_away = {
        "id": "override_away",
        "name": "Lamp beats armed_away",
        "space_id": "first_floor",
        "priority": 100,
        "when": {
            "all": [
                {"time_window": {"after": "18:00", "before": "23:00"}},
                {"entity": {"id": "light.living_room_lamp", "in": ["on"]}},
            ]
        },
        "effect": {"min_occupied": 90},
    }
    res = lint_rule(
        hass,
        override_away,
        RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert not res.valid
    assert any("armed_away" in e for e in res.errors)

    # 3. Nonexistent entity + nonexistent HA Area
    bad_refs = {
        "id": "bad_refs",
        "name": "Missing refs",
        "space_id": "first_floor",
        "priority": 50,
        "when": {
            "any": [
                {"entity": {"id": "light.does_not_exist", "in": ["on"]}},
                {
                    "area_entities": {
                        "area": "imaginary_parlor",
                        "domain": "light",
                        "any_in": ["on"],
                    }
                },
            ]
        },
        "effect": {"add_occupied": 50},
    }
    res = lint_rule(
        hass,
        bad_refs,
        RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert not res.valid
    assert any("does_not_exist" in e for e in res.errors)
    assert any("imaginary_parlor" in e for e in res.errors)

    # 4. ActionRule offset_f exceeding guardrail max_ai_delta_f
    bad_offset = {
        "id": "too_hot",
        "name": "Huge offset",
        "priority": 50,
        "when": {"space_certainty": {"space_id": "first_floor", "occupied_gte": 70}},
        "then": {
            "spaces": ["first_floor"],
            "action": "conform_schedule",
            "schedule": "occupied",
            "offset_f": 8.0,
        },
    }
    res = lint_rule(
        hass,
        bad_offset,
        RULE_KIND_ACTION,
        configured_space_ids=spaces,
        guardrails=GuardrailConfig(max_ai_delta_f=4.0),
    )
    assert not res.valid
    assert any("max_ai_delta_f" in e for e in res.errors)

    # 5. Unbounded light rule (valid, but emits warning)
    unbounded_light = {
        "id": "unbounded_lamp",
        "name": "Anytime living room light",
        "space_id": "first_floor",
        "priority": 50,
        "when": {
            "area_entities": {
                "area": living_area_id,
                "domain": "light",
                "any_in": ["on"],
            }
        },
        "effect": {"min_occupied": 85},
    }
    res = lint_rule(
        hass,
        unbounded_light,
        RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res.valid
    assert any("time_window" in w for w in res.warnings)

    # 6. Priority >= 100 zeroing out unoccupied (max_unoccupied=0) must be rejected
    zero_away = {
        "id": "zero_away",
        "name": "Zero away",
        "space_id": "first_floor",
        "priority": 100,
        "when": {"entity": {"id": "light.living_room_lamp", "in": ["on"]}},
        "effect": {"max_unoccupied": 0},
    }
    res_zero = lint_rule(
        hass,
        zero_away,
        RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert not res_zero.valid
    assert any("armed_away" in e for e in res_zero.errors)

    # 7. Putting time_window inside an OR (`any`) branch must NOT silence the unbounded light warning
    or_light = {
        "id": "or_light",
        "name": "OR light",
        "space_id": "first_floor",
        "priority": 50,
        "when": {
            "any": [
                {"time_window": {"after": "18:00", "before": "23:00"}},
                {"entity": {"id": "light.living_room_lamp", "in": ["on"]}},
            ]
        },
        "effect": {"min_occupied": 85},
    }
    res_or = lint_rule(
        hass,
        or_light,
        RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res_or.valid
    assert any("time_window" in w for w in res_or.warnings)

    # 8. High-priority ActionRule (>=90) overriding armed_away without guard is rejected
    bad_action_prio = {
        "id": "force_occ_high",
        "name": "Force occupied at prio 95",
        "priority": 95,
        "when": {"space_certainty": {"space_id": "first_floor", "occupied_gte": 50}},
        "then": {
            "spaces": ["first_floor"],
            "action": "conform_schedule",
            "schedule": "occupied",
        },
    }
    res_act_away = lint_rule(
        hass,
        bad_action_prio,
        RULE_KIND_ACTION,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert not res_act_away.valid
    assert any("armed_away" in e for e in res_act_away.errors)


async def test_stage2_adversarial_review_approve_revise_fallback_and_short_circuit(
    hass: HomeAssistant,
) -> None:
    living_area_id = _setup_test_home(hass)
    spaces = {"first_floor"}
    valid_rule = {
        "id": "ff_evening_lights",
        "name": "Evening Living Room lights",
        "space_id": "first_floor",
        "priority": 50,
        "when": {
            "all": [
                {"time_window": {"after": "sunset-30m", "before": "23:30"}},
                {
                    "area_entities": {
                        "area": living_area_id,
                        "domain": "light",
                        "any_in": ["on"],
                        "for_minutes": 2,
                    }
                },
            ]
        },
        "effect": {"min_occupied": 85, "max_unoccupied": 15},
    }

    calls: list[dict[str, Any]] = []
    mock_response: dict[str, Any] = {
        "data": {"verdict": "approve", "findings": [], "suggested_fix": None}
    }
    should_fail = False

    async def _fake_generate_data(call: ServiceCall) -> dict[str, Any]:
        calls.append(dict(call.data))
        if should_fail:
            raise RuntimeError("503 Service Unavailable")
        return mock_response

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _fake_generate_data,
        supports_response=SupportsResponse.ONLY,
    )

    # 1. Approve path
    res_ok = await async_review_rule_proposal(
        hass,
        ai_task_entity="ai_task.gemini",
        rule_dict=valid_rule,
        rule_kind=RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res_ok.lint.valid is True
    assert res_ok.review.verdict == "approve"
    assert len(calls) == 1

    # 2. Revise path with findings & suggested_fix
    mock_response = {
        "data": {
            "verdict": "revise",
            "findings": ["Exclude nightlight so it cannot latch occupancy."],
            "suggested_fix": valid_rule,
        }
    }
    res_rev = await async_review_rule_proposal(
        hass,
        ai_task_entity="ai_task.gemini",
        rule_dict=valid_rule,
        rule_kind=RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res_rev.review.verdict == "revise"
    assert len(res_rev.review.findings) == 1
    assert res_rev.review.suggested_fix == valid_rule

    # 3. LLM unavailable -> graceful fallback to skipped
    should_fail = True
    res_fb = await async_review_rule_proposal(
        hass,
        ai_task_entity="ai_task.gemini",
        rule_dict=valid_rule,
        rule_kind=RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res_fb.lint.valid is True
    assert res_fb.review.verdict == "skipped"
    assert any("unavailable" in f.lower() for f in res_fb.review.findings)

    # 4. Unknown verdict fails safe to "revise" (never fails open to "approve")
    should_fail = False
    mock_response = {"data": {"verdict": "reject", "findings": []}}
    res_unk = await async_review_rule_proposal(
        hass,
        ai_task_entity="ai_task.gemini",
        rule_dict=valid_rule,
        rule_kind=RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res_unk.review.verdict == "revise"

    # 5. Stage 1 hard error short-circuits Stage 2 (no AI call made)
    should_fail = False
    calls_before = len(calls)
    bad_rule = dict(valid_rule, space_id="nonexistent_space")
    res_short = await async_review_rule_proposal(
        hass,
        ai_task_entity="ai_task.gemini",
        rule_dict=bad_rule,
        rule_kind=RULE_KIND_OCCUPANCY,
        configured_space_ids=spaces,
        alarm_entity="alarm_control_panel.home",
    )
    assert res_short.lint.valid is False
    assert res_short.review.verdict == "skipped"
    assert len(calls) == calls_before
