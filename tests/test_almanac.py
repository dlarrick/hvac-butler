"""Tests for the co-managed House Almanac store and sensor entity."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from homeassistant.core import HomeAssistant

from custom_components.hvac_butler.almanac_store import (
    HouseAlmanacStore,
    normalize_almanac_slug,
)
from custom_components.hvac_butler.const import AlmanacAction, AlmanacActor
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.sensor import HvacButlerAlmanacSensor


def test_normalize_almanac_slug() -> None:
    """Valid slugs are lowercased; path traversal and bad chars are rejected."""
    assert normalize_almanac_slug("Layout") == "layout"
    assert normalize_almanac_slug("seasonal_guidance-2") == "seasonal_guidance-2"
    assert normalize_almanac_slug("../etc") is None
    assert normalize_almanac_slug("bad slug") is None
    assert normalize_almanac_slug("") is None
    assert normalize_almanac_slug(123) is None


async def test_almanac_store_crud_persistence_and_batch(hass: HomeAssistant) -> None:
    """HouseAlmanacStore persists named entries, compact index, batch reads, and delete."""
    store = HouseAlmanacStore(hass)
    await store.async_load()
    assert store.entries == []
    assert store.get_index() == []
    assert "No House Almanac entries yet" in store.format_markdown()

    ts = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
    entry, created = await store.async_upsert_entry(
        slug="layout",
        title="House Layout",
        summary="3-story Victorian with unconditioned sunroom off Kitchen.",
        content="Open central stairwell connects First Floor and Second Floor.",
        updated_by=AlmanacActor.MCP,
        now_utc=ts,
    )
    assert created is True
    assert entry.slug == "layout"
    assert entry.updated_by == AlmanacActor.MCP.value
    assert entry.updated_at == ts.isoformat()

    # Whole-entry replace updates existing slug
    entry2, created2 = await store.async_upsert_entry(
        slug="layout",
        title="House Layout & Sunroom",
        summary="3-story Victorian + high-solar sunroom.",
        content="Updated Markdown body.",
        updated_by=AlmanacActor.CALL_BUTLER,
        now_utc=ts,
    )
    assert created2 is False
    assert entry2.title == "House Layout & Sunroom"
    assert len(store.entries) == 1

    # Add second entry via apply_actions
    counts, affected = await store.async_apply_actions(
        [
            {
                "action": AlmanacAction.UPSERT.value,
                "slug": "sensors",
                "title": "Sensor Quirks",
                "summary": "Phone tracker reliability and sunroom probe.",
                "content": "Sunroom MultiSensor 6 is excluded from First Floor synthesis.",
            }
        ],
        updated_by=AlmanacActor.CALL_BUTLER,
    )
    assert counts == {"added": 1, "updated": 0, "deleted": 0}
    assert len(affected) == 1

    # Reload into fresh store verifies HA Store persistence
    reloaded = HouseAlmanacStore(hass)
    await reloaded.async_load()
    assert [e["slug"] for e in reloaded.get_index()] == ["layout", "sensors"]
    assert "content" not in reloaded.get_index()[0]

    found, missing = reloaded.get_entries_batch(["sensors", "nonexistent", "layout"])
    assert [f["slug"] for f in found] == ["sensors", "layout"]
    assert missing == ["nonexistent"]

    md = reloaded.format_markdown()
    assert "### House Layout & Sunroom (`layout`)" in md
    assert "### Sensor Quirks (`sensors`)" in md

    # Delete entry
    removed = await reloaded.async_delete_entry("sensors")
    assert removed is not None
    assert removed.slug == "sensors"
    assert [e.slug for e in reloaded.entries] == ["layout"]

    # Invalid slug raises ValueError
    with pytest.raises(ValueError, match="Invalid almanac slug"):
        await reloaded.async_upsert_entry(
            slug="bad/slug", title="Bad", summary="Bad", content="Bad"
        )


async def test_almanac_sensor_invariants(hass: HomeAssistant) -> None:
    """HvacButlerAlmanacSensor enforces _attr_should_poll=False and unrecorded markdown."""
    coord = HvacButlerCoordinator(hass, "entry_almanac", {"spaces": []})
    await coord.almanac_store.async_load()
    sensor = HvacButlerAlmanacSensor(coord)

    assert sensor.should_poll is False
    assert "markdown" in sensor._unrecorded_attributes
    assert sensor.native_value == 0

    await coord.almanac_store.async_upsert_entry(
        slug="household",
        title="Household Context",
        summary="Pets and plants safety rationale.",
        content="58-82F bounds exist for indoor pets and tropical plants.",
    )
    assert sensor.native_value == 1
    assert "Pets and plants" in sensor.extra_state_attributes["markdown"]
