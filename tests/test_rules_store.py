"""Tests for HA Store-backed RulesStore and dynamic HA Area resolution."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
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

from custom_components.hvac_butler.const import MODE_OCCUPIED
from custom_components.hvac_butler.rules_engine import (
    OccupancyEffect,
    OccupancyRule,
    build_starter_rules,
)
from custom_components.hvac_butler.rules_store import (
    RuleProposal,
    RulesStore,
    build_area_entity_map_and_watched_ids,
    resolve_area_entities,
)


async def test_rules_store_seeding_persistence_and_proposal_lifecycle(
    hass: HomeAssistant,
) -> None:
    store = RulesStore(hass)
    await store.async_load()
    assert store.seeded is False

    # Seed starter toolbox rules once
    starter_occ, starter_act = build_starter_rules(
        {
            "first_floor": {
                "default_mode": MODE_OCCUPIED,
                "presence_sensors": ["binary_sensor.ecobee_ff"],
            }
        }
    )
    assert await store.async_seed_starter_rules(starter_occ, starter_act) is True
    # Subsequent seed calls are idempotent no-ops
    assert await store.async_seed_starter_rules([], []) is False

    proposal = RuleProposal(
        id="prop_1",
        rule_kind="occupancy",
        operation="add",
        rule={
            "id": "ff_evening_lights",
            "name": "Living room evening lights",
            "space_id": "first_floor",
            "priority": 50,
            "when": {
                "all": [
                    {"time_window": {"after": "sunset-30m", "before": "23:30"}},
                    {
                        "area_entities": {
                            "area": "living_room",
                            "domain": "light",
                            "any_in": ["on"],
                        }
                    },
                ]
            },
            "effect": {"min_occupied": 85, "max_unoccupied": 15},
        },
        summary="Keep First Floor occupied when Living Room lights are on in the evening.",
        lint_warnings=[],
        review_verdict="approve",
    )
    await store.async_add_proposal(proposal)
    assert len(store.get_pending_proposals()) == 1

    # Approve proposal -> commits as user_approved rule and clears queue
    committed = await store.async_approve_proposal("prop_1")
    assert isinstance(committed, OccupancyRule)
    assert committed.source == "user_approved"
    assert len(store.get_pending_proposals()) == 0

    # Record telemetry and delete a seeded starter rule directly
    await store.async_record_triggers(
        {"ff_evening_lights": "First Floor -> occupied (85/15)"}
    )
    deleted_id = starter_occ[0].id
    assert await store.async_delete_rule(deleted_id) is True

    # Reload into a fresh RulesStore instance and verify persistence
    reloaded = RulesStore(hass)
    await reloaded.async_load()
    assert reloaded.seeded is True
    occ_rules = reloaded.get_occupancy_rules()
    occ_ids = {r.id for r in occ_rules}
    assert "ff_evening_lights" in occ_ids
    assert deleted_id not in occ_ids
    assert len(reloaded.get_action_rules()) == len(starter_act)

    approved_rule = next(r for r in occ_rules if r.id == "ff_evening_lights")
    assert approved_rule.last_outcome == "First Floor -> occupied (85/15)"
    assert approved_rule.last_triggered_at is not None

    # Reject proposal workflow
    await reloaded.async_add_proposal(
        RuleProposal(
            id="prop_2",
            rule_kind="action",
            operation="add",
            rule={"id": "bad_rule"},
            summary="Should be rejected",
        )
    )
    assert await reloaded.async_reject_proposal("prop_2") is True
    assert len(reloaded.get_pending_proposals()) == 0


async def test_dynamic_ha_area_resolution_and_watched_ids(
    hass: HomeAssistant,
) -> None:
    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    entry = MockConfigEntry(domain="test_lights", data={})
    entry.add_to_hass(hass)

    living_area = area_reg.async_create("Living Room")
    # Device assigned to Living Room
    lamp_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test_lights", "lamp_1")},
        name="Reading Lamp",
    )
    dev_reg.async_update_device(lamp_dev.id, area_id=living_area.id)

    # Entity inheriting area via device
    ent_lamp = ent_reg.async_get_or_create(
        "light", "test_lights", "reading_lamp", device_id=lamp_dev.id
    )
    # Entity assigned directly to area
    ent_nightlight = ent_reg.async_get_or_create("light", "test_lights", "nightlight")
    ent_reg.async_update_entity(ent_nightlight.entity_id, area_id=living_area.id)
    # Disabled entity in same area (must be excluded automatically)
    ent_disabled = ent_reg.async_get_or_create("light", "test_lights", "broken_bulb")
    ent_reg.async_update_entity(
        ent_disabled.entity_id,
        area_id=living_area.id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    # Resolve by area name (case-insensitive) and by area_id
    resolved_all = resolve_area_entities(hass, "Living Room", "light")
    assert resolved_all == sorted([ent_lamp.entity_id, ent_nightlight.entity_id])

    resolved_excl = resolve_area_entities(
        hass, living_area.id, "light", exclude=[ent_nightlight.entity_id]
    )
    assert resolved_excl == [ent_lamp.entity_id]

    # Build area map & watched entity IDs from rules
    occ_rule = OccupancyRule(
        id="lr_lights",
        name="LR Lights",
        space_id="first_floor",
        when={
            "all": [
                {
                    "area_entities": {
                        "area": living_area.id,
                        "domain": "light",
                        "any_in": ["on"],
                    }
                },
                {"entity": {"id": "binary_sensor.ecobee_ff", "in": ["off"]}},
            ]
        },
        effect=OccupancyEffect(min_occupied=85),
    )
    area_map, watched = build_area_entity_map_and_watched_ids(
        hass, [occ_rule], [], alarm_entity="alarm_control_panel.home"
    )
    assert area_map[living_area.id]["light"] == resolved_all
    assert "alarm_control_panel.home" in watched
    assert "binary_sensor.ecobee_ff" in watched
    assert ent_lamp.entity_id in watched
    assert ent_nightlight.entity_id in watched
    assert ent_disabled.entity_id not in watched
