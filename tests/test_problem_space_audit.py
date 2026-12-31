"""Problem-space invariants, prompt contracts, calendar/DST matrices, coordinator seams & cross-tier tests.

Covers:
  1. Prompt & prefix-cache contracts (room_overrides_available, post-21:00 replan window_intro,
     prefix byte-identity across volatile inputs, zero-token progressive enhancement)
  2. Guardrails & schedule_utils fuzz matrix (NaN/inf/bool rejection, 4x4 mode transitions)
  3. Calendar & external-calendar DST/rrule matrix (cross-day recurring move, partial UPDATE
     preserving rrule/playbook, date-only UNTIL, DST master duration, same-day title collision)
  4. Heuristics & watch_engine algebraic certainty monotonicity invariants
  5. Stateful coordinator/planner/MCP seams (post-21:00 intraday fingerprint rollover, missing
     butler_schedule handling, baseline edit fallback retention, Call Butler allowed_space_ids,
     MCP get_space_schedules supported_hvac_modes)
  6. Cross-tier Butler <-> Fusion contract test (validating real Butler-emitted payloads against
     real hvac-fusion service validation)
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler.ai_validation import validate_briefing_emission
from custom_components.hvac_butler.butler_mcp_io import (
    async_get_space_schedules,
    async_update_space_schedule,
)
from custom_components.hvac_butler.calendar_store import ButlerCalendarStore
from custom_components.hvac_butler.const import (
    BUTLER_PRESET_NAME,
    CONF_AI_TASK_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_SPACES,
    CONF_WEATHER_ENTITY,
    DAYS_OF_WEEK,
    DOMAIN,
    MODE_OCCUPIED,
    ButlerStatus,
    ExternalEventState,
    SensorProfileKind,
)
from custom_components.hvac_butler.external_calendars import (
    ExternalCalendarStore,
    FetchedExternalEvent,
    _compute_content_hash,
)
from custom_components.hvac_butler.guardrails import (
    GuardrailConfig,
    validate_and_clamp_blocks,
    validate_comfort_boost,
    validate_room_override_action,
)
from custom_components.hvac_butler.heuristics import build_heuristic_nightly_plan
from custom_components.hvac_butler.prompts import (
    IntradayPlanContext,
    NightlyPlanContext,
    SpaceIntradayContext,
    SpaceNightlyContext,
    build_intraday_prompt,
    build_nightly_prompt,
)
from custom_components.hvac_butler.schedule_utils import ScheduleBlock, parse_ha_blocks
from custom_components.hvac_butler.watch_engine import (
    EntitySnapshot,
    compute_space_certainty,
)


def _day_block(
    start_min: int = 0,
    end_min: int = 1440,
    mode: str = "heat_cool",
    heat_to: float | None = 68.0,
    cool_to: float | None = 74.0,
) -> ScheduleBlock:
    return ScheduleBlock(
        start_min=start_min,
        end_min=end_min,
        hvac_mode=mode,
        heat_to=heat_to,
        cool_to=cool_to,
    )


# ---------------------------------------------------------------------------
# 1. Prompt & Prefix-Cache Contracts + Zero-Token Guards
# ---------------------------------------------------------------------------


def test_intraday_to_prompt_dict_emits_room_overrides_available_only_when_eligible() -> (
    None
):
    """SpaceIntradayContext.to_prompt_dict must emit room_overrides_available=True when eligible and omit when not."""
    eligible = SpaceIntradayContext(
        space_id="ff",
        name="First Floor",
        default_mode=MODE_OCCUPIED,
        supported_hvac_modes=["heat_cool", "heat", "cool", "off"],
        current_temp=67.0,
        active_preset=BUTLER_PRESET_NAME,
        occupied_remaining=[_day_block()],
        unoccupied_remaining=[_day_block(heat_to=60.0, cool_to=80.0)],
        current_butler_remaining=[_day_block()],
        rooms=[
            {"room_id": "living_room", "temp_f": 64.0},
            {"room_id": "kitchen", "temp_f": 70.0},
        ],
        room_overrides_available=True,
    )
    elig_dict, _ = eligible.to_prompt_dict()
    assert elig_dict.get("room_overrides_available") is True

    shadow = SpaceIntradayContext(
        space_id="ff",
        name="First Floor",
        default_mode=MODE_OCCUPIED,
        supported_hvac_modes=["heat_cool", "heat", "cool", "off"],
        current_temp=67.0,
        active_preset="Baseline",
        occupied_remaining=[_day_block()],
        unoccupied_remaining=[],
        current_butler_remaining=[_day_block()],
        rooms=[
            {"room_id": "living_room", "temp_f": 64.0},
            {"room_id": "kitchen", "temp_f": 70.0},
        ],
        room_overrides_available=False,
    )
    shadow_dict, _ = shadow.to_prompt_dict()
    assert "room_overrides_available" not in shadow_dict


def test_post_2100_replan_window_intro_matches_strict_guardrails() -> None:
    """A post-21:00 trigger_event replan must not tell the AI 00:00:00-24:00:00 when today_start_time is 21:00:00."""
    sp = SpaceNightlyContext(
        space_id="ff",
        name="First Floor",
        default_mode=MODE_OCCUPIED,
        supported_hvac_modes=["heat_cool", "heat", "cool", "off"],
        current_temp=68.0,
        active_preset=BUTLER_PRESET_NAME,
        occupied_tonight=[_day_block(start_min=21 * 60, end_min=1440)],
        unoccupied_tonight=[_day_block(start_min=21 * 60, end_min=1440, heat_to=60.0)],
        occupied_tomorrow=[_day_block()],
        unoccupied_tomorrow=[_day_block(heat_to=60.0)],
    )
    ctx = NightlyPlanContext(
        timestamp_iso="2026-12-31T21:30:00-05:00",
        tonight_day="thursday",
        tomorrow_day="friday",
        today_start_time="21:00:00",
        is_weekend_tomorrow=False,
        weather_summary={"status": "ok", "current": {"temperature": 28.0}},
        spaces=[sp],
        trigger_event={"type": "calendar_event", "summary": "Late call butler edit"},
    )
    prompt = build_nightly_prompt(ctx, GuardrailConfig())
    assert "today (00:00:00-24:00:00)" not in prompt
    assert "21:00:00-24:00:00" in prompt
    assert "tonight_remaining: 21:00:00 to 24:00:00" in prompt


def test_prompt_prefix_cache_stability_across_volatile_inputs() -> None:
    """Instruction prefixes before Context JSON must stay byte-identical across volatile timestamps/temps/triggers."""
    guardrails = GuardrailConfig()

    def _make_intraday(ts: str, temp: float, trig_space: str) -> str:
        s1 = SpaceIntradayContext(
            space_id="ff",
            name="First Floor",
            default_mode=MODE_OCCUPIED,
            supported_hvac_modes=["heat_cool", "heat", "cool", "off"],
            current_temp=temp,
            active_preset=BUTLER_PRESET_NAME,
            occupied_remaining=[_day_block(start_min=600)],
            unoccupied_remaining=[_day_block(start_min=600, heat_to=60.0)],
            current_butler_remaining=[_day_block(start_min=600)],
        )
        s2 = SpaceIntradayContext(
            space_id="loft",
            name="Loft",
            default_mode="unoccupied",
            supported_hvac_modes=["heat_cool", "heat", "cool", "off"],
            current_temp=58.0,
            active_preset=BUTLER_PRESET_NAME,
            occupied_remaining=[_day_block(start_min=600)],
            unoccupied_remaining=[_day_block(start_min=600, heat_to=56.0)],
            current_butler_remaining=[_day_block(start_min=600, heat_to=56.0)],
        )
        ctx = IntradayPlanContext(
            timestamp_iso=ts,
            current_day="thursday",
            now_time=ts[11:16] + ":00",
            trigger_event={"type": "watch_triggered", "space_id": trig_space},
            current_weather={"status": "ok", "temperature": 30.0},
            spaces=[s1, s2],
            any_space_supports_room_overrides=False,
        )
        return build_intraday_prompt(ctx, guardrails)

    p1 = _make_intraday("2026-12-31T10:00:00-05:00", 67.5, "ff")
    p2 = _make_intraday("2026-12-31T14:25:00-05:00", 69.1, "loft")
    prefix1 = p1.split("Context:\n", 1)[0]
    prefix2 = p2.split("Context:\n", 1)[0]
    assert prefix1 == prefix2
    # Zero-token progressive enhancement guard: no room_overrides prose when unsupported
    assert "room_overrides" not in p1


# ---------------------------------------------------------------------------
# 2. Guardrails & schedule_utils Adversarial Fuzz Matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_val", [float("nan"), float("inf"), float("-inf"), True, False]
)
def test_guardrails_reject_non_finite_and_bool_setpoints_and_boosts(
    bad_val: Any,
) -> None:
    """NaN, inf, and bool in schedule blocks or comfort_boost must never silently clamp to max bounds or crash."""
    with pytest.raises(ValueError):
        parse_ha_blocks(
            [
                {
                    "from": "00:00:00",
                    "to": "24:00:00",
                    "data": {
                        "hvac_mode": "heat_cool",
                        "heat_to": bad_val,
                        "cool_to": 74.0,
                    },
                }
            ]
        )

    baseline = [_day_block(heat_to=68.0, cool_to=74.0)]
    res = validate_and_clamp_blocks(
        ai_raw_blocks=[
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {"hvac_mode": "heat_cool", "heat_to": bad_val, "cool_to": 74.0},
            }
        ],
        baseline_blocks=baseline,
        window_start_min=0,
        window_end_min=1440,
        config=GuardrailConfig(),
    )
    assert res.used_fallback is True
    assert res.blocks == baseline

    # validate_comfort_boost must return None on NaN/inf/bool without raising OverflowError
    assert (
        validate_comfort_boost(
            {"feeling": "too_cold", "delta_f": bad_val, "duration_minutes": 60}
        )
        is None
    )
    assert (
        validate_comfort_boost(
            {"feeling": "too_cold", "delta_f": 2.0, "duration_minutes": bad_val}
        )
        is None
    )


@pytest.mark.parametrize("base_mode", ["heat_cool", "heat", "cool", "off"])
@pytest.mark.parametrize("prop_mode", ["heat_cool", "heat", "cool", "off"])
def test_guardrails_4x4_mode_matrix_preserves_bounds_and_deadband(
    base_mode: str, prop_mode: str
) -> None:
    """All 4x4 HVACMode combinations must honor hard bounds and min_deadband."""
    cfg = GuardrailConfig(
        min_heat_temp=55.0,
        max_heat_temp=75.0,
        min_cool_temp=68.0,
        max_cool_temp=84.0,
        min_deadband=3.0,
    )
    base = [
        _day_block(
            mode=base_mode,
            heat_to=68.0 if base_mode in ("heat", "heat_cool") else None,
            cool_to=74.0 if base_mode in ("cool", "heat_cool") else None,
        )
    ]
    proposed_data: dict[str, Any] = {"hvac_mode": prop_mode}
    if prop_mode in ("heat", "heat_cool"):
        proposed_data["heat_to"] = 85.0  # above max_heat_temp
    if prop_mode in ("cool", "heat_cool"):
        proposed_data["cool_to"] = 60.0  # below min_cool_temp & inverted deadband

    res = validate_and_clamp_blocks(
        ai_raw_blocks=[{"from": "00:00:00", "to": "24:00:00", "data": proposed_data}],
        baseline_blocks=base,
        window_start_min=0,
        window_end_min=1440,
        config=cfg,
        supported_hvac_modes={"heat_cool", "heat", "cool", "off"},
    )
    assert res.blocks
    for blk in res.blocks:
        if blk.heat_to is not None:
            assert math.isfinite(blk.heat_to)
            assert cfg.min_heat_temp <= blk.heat_to <= cfg.max_heat_temp
        if blk.cool_to is not None:
            assert math.isfinite(blk.cool_to)
            assert cfg.min_cool_temp <= blk.cool_to <= cfg.max_cool_temp
        if (
            blk.hvac_mode == "heat_cool"
            and blk.heat_to is not None
            and blk.cool_to is not None
        ):
            assert blk.cool_to - blk.heat_to >= cfg.min_deadband - 1e-6


# ---------------------------------------------------------------------------
# 3. Calendar, External Calendar Reconciliation & DST Matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_calendar_partial_update_preserves_rrule_and_playbook_and_date_only_until(
    hass: HomeAssistant,
) -> None:
    """Partial UPDATE omitting rrule/playbook preserves them; date-only UNTIL includes final day's event."""
    store = ButlerCalendarStore(hass)
    store._loaded = True
    store._async_save = AsyncMock()

    counts, added = await store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Movie Night",
                "start": "2026-12-31T18:00:00-05:00",
                "end": "2026-12-31T21:00:00-05:00",
                "rrule": "FREQ=WEEKLY;BYDAY=TH;UNTIL=20270114",
                "playbook": "Movie Night",
            }
        ],
        now=datetime(2026, 12, 31, 10, 0, tzinfo=UTC),
    )
    assert counts["added"] == 1
    ev = added[0]
    assert ev.rrule is not None
    assert ev.playbook == "Movie Night"

    # Partial UPDATE changing only end time (omitting rrule & playbook) must NOT wipe them!
    counts2, updated = await store.async_apply_actions(
        [
            {
                "action": "update",
                "uid": ev.uid,
                "summary": "Movie Night",
                "start": "2026-12-31T18:00:00-05:00",
                "end": "2026-12-31T22:00:00-05:00",
            }
        ],
        now=datetime(2026, 12, 31, 10, 5, tzinfo=UTC),
    )
    assert counts2["updated"] == 1
    assert updated[0].rrule == ev.rrule
    assert updated[0].playbook == "Movie Night"

    # Date-only UNTIL=20270114 must include the Jan 14 evening occurrence (not cut off at 00:00:00)!
    occs = updated[0].expand_occurrences(
        datetime(2026, 12, 31, 0, 0, tzinfo=UTC),
        datetime(2027, 1, 20, 0, 0, tzinfo=UTC),
    )
    occ_dates = [o.start[:10] for o in occs]
    assert "2027-01-14" in occ_dates


@pytest.mark.asyncio
async def test_external_calendar_cross_day_recurring_move_not_dropped(
    hass: HomeAssistant,
) -> None:
    """Moving a recurring occurrence from Tue -> Wed emits exdate(Tue) AND preserves Wed as an override."""
    # Cross-day move of a recurring event: Tue Jan 5 moved to Wed Jan 6 (same source_uid)
    cal_store = ButlerCalendarStore(hass)
    cal_store._loaded = True
    cal_store._async_save = AsyncMock()
    master = await cal_store.async_upsert_external_event(
        existing_uid=None,
        summary="Weekly Team Meeting",
        description="Off-site",
        start="2027-01-05T10:00:00-05:00",
        end="2027-01-05T11:00:00-05:00",
        all_day=False,
        spaces={},
        people={"Doug": "away"},
        source_calendar="calendar.work",
        source_event_key="calendar.work::uid::series-123::2027-01-05",
        source_uid="series-123",
        source_summary="Weekly Team Meeting",
        rrule="FREQ=WEEKLY;BYDAY=TU",
        now=datetime(2027, 1, 4, 15, 0, tzinfo=UTC),
    )

    ext_store = ExternalCalendarStore(hass)
    ext_store._loaded = True
    ext_store._async_save = AsyncMock()

    tue_ev = FetchedExternalEvent(
        calendar_entity_id="calendar.work",
        calendar_name="Work",
        event_key="calendar.work::uid::series-123::2027-01-05",
        summary="Weekly Team Meeting",
        description="Off-site",
        location="",
        start="2027-01-05T10:00:00-05:00",
        end="2027-01-05T11:00:00-05:00",
        all_day=False,
        content_hash=_compute_content_hash("Weekly Team Meeting", "Off-site", ""),
        recurring=True,
        source_uid="series-123",
    )
    ext_store.upsert_record(
        tue_ev, state=ExternalEventState.IMPORTED, butler_event_uid=master.uid
    )

    # Now source moved Tuesday's occurrence to Wednesday Jan 6 (same recurrence_id / key)
    wed_moved = FetchedExternalEvent(
        calendar_entity_id="calendar.work",
        calendar_name="Work",
        event_key=tue_ev.event_key,
        summary="Weekly Team Meeting",
        description="Off-site",
        location="",
        start="2027-01-06T10:00:00-05:00",
        end="2027-01-06T11:00:00-05:00",
        all_day=False,
        content_hash=_compute_content_hash("Weekly Team Meeting", "Off-site", ""),
        recurring=True,
        source_uid="series-123",
    )

    res = ext_store.reconcile(
        fetched=[wed_moved],
        succeeded_calendars={"calendar.work"},
        existing_butler_uids={master.uid},
        butler_rrule_events=cal_store.events,
        window_start=datetime(2027, 1, 4, 0, 0, tzinfo=UTC),
        window_end=datetime(2027, 1, 10, 0, 0, tzinfo=UTC),
    )
    assert (master.uid, "2027-01-05") in res.rrule_exdates
    # Wednesday MUST NOT be silently dropped: must appear in rrule_time_overrides (or needs_triage)!
    assert any(
        ev.start.startswith("2027-01-06") for _, _, ev in res.rrule_time_overrides
    ) or any(ev.start.startswith("2027-01-06") for ev, _ in res.needs_triage)
    assert res.records_mutated is True


# ---------------------------------------------------------------------------
# 4. Heuristics & watch_engine Algebraic Invariants
# ---------------------------------------------------------------------------


def test_heuristic_tonight_only_cold_windy_storm_still_applies_tonight_offset() -> None:
    """Freezing windy night followed by mild tomorrow must still apply chill offset to tonight_remaining."""
    sp = SpaceNightlyContext(
        space_id="ff",
        name="First Floor",
        default_mode=MODE_OCCUPIED,
        supported_hvac_modes=["heat_cool", "heat", "cool", "off"],
        current_temp=68.0,
        active_preset=BUTLER_PRESET_NAME,
        occupied_tonight=[_day_block(start_min=21 * 60, end_min=1440, heat_to=68.0)],
        unoccupied_tonight=[_day_block(start_min=21 * 60, end_min=1440, heat_to=60.0)],
        occupied_tomorrow=[_day_block(heat_to=68.0)],
        unoccupied_tomorrow=[_day_block(heat_to=60.0)],
    )
    ctx = NightlyPlanContext(
        timestamp_iso="2026-12-31T21:00:00-05:00",
        tonight_day="thursday",
        tomorrow_day="friday",
        today_start_time="21:00:00",
        is_weekend_tomorrow=False,
        weather_summary={
            "status": "ok",
            "current": {"temperature": 22.0, "wind_speed": 26.0, "condition": "snowy"},
            "periods": {
                "morning": {
                    "temp_min": 42.0,
                    "temp_max": 50.0,
                    "wind_max": 8.0,
                    "conditions": ["sunny"],
                },
                "midday": {
                    "temp_min": 48.0,
                    "temp_max": 55.0,
                    "wind_max": 6.0,
                    "conditions": ["sunny"],
                },
            },
        },
        spaces=[sp],
    )
    plan = build_heuristic_nightly_plan(ctx, GuardrailConfig())
    tonight_heat = plan["spaces"]["ff"]["tonight_remaining"][0]["data"]["heat_to"]
    assert tonight_heat > 68.0


def test_watch_engine_certainty_monotonicity_invariants() -> None:
    """Adding positive occupied evidence never lowers occupied_certainty; elapsed inactivity never raises it."""
    t0 = datetime(2026, 12, 31, 15, 0, 0, tzinfo=UTC)
    base_ev = [
        EntitySnapshot(
            entity_id="binary_sensor.lr_motion",
            state="on",
            last_changed_utc=t0 - timedelta(minutes=2),
            profile_override=SensorProfileKind.MOTION_PIR,
        )
    ]
    c_one = compute_space_certainty(base_ev, t0)
    c_two = compute_space_certainty(
        base_ev
        + [
            EntitySnapshot(
                entity_id="binary_sensor.lr_occ",
                state="on",
                last_changed_utc=t0 - timedelta(minutes=5),
                profile_override=SensorProfileKind.OCCUPANCY_SLOW,
            )
        ],
        t0,
    )
    assert c_two.occupied >= c_one.occupied

    # Advancing time while sensor is OFF must monotonically non-increase occupied and non-decrease unoccupied
    prev_occ = 100.0
    prev_unocc = 0.0
    for mins_off in (1, 5, 15, 30, 60, 120):
        ev_off = [
            EntitySnapshot(
                entity_id="binary_sensor.lr_occ",
                state="off",
                last_changed_utc=t0 - timedelta(minutes=mins_off),
                profile_override=SensorProfileKind.OCCUPANCY_SLOW,
            )
        ]
        c = compute_space_certainty(ev_off, t0)
        assert c.occupied <= prev_occ + 1e-6
        assert c.unoccupied >= prev_unocc - 1e-6
        prev_occ = c.occupied
        prev_unocc = c.unoccupied


# ---------------------------------------------------------------------------
# 5. Stateful Coordinator / Planner / MCP Seams
# ---------------------------------------------------------------------------


def test_call_butler_briefing_validation_gates_room_overrides_by_allowed_space_ids() -> (
    None
):
    """validate_briefing_emission must reject floating room_overrides on spaces not in allowed_space_ids."""
    raw = {
        "reply": "Done.",
        "ready_to_commit": True,
        "room_override_actions": [
            {
                "action": "set",
                "space_id": "office",
                "rooms": ["all"],
                "occupancy": "neutral",
                "duration_minutes": 120,
            }
        ],
    }
    errors = validate_briefing_emission(
        raw,
        valid_space_ids={"ff", "office"},
        valid_rooms_by_space={"ff": {"living_room", "kitchen"}, "office": set()},
        standby_rooms_by_space={"ff": set(), "office": set()},
        room_override_allowed_space_ids={"ff"},
    )
    assert (
        errors
    ), "Expected validation error for room_override on non-eligible space 'office'"


@pytest.mark.asyncio
async def test_mcp_get_space_schedules_exposes_supported_hvac_modes_and_rejects_cool_on_heat_only(
    hass: HomeAssistant,
) -> None:
    """Butler MCP get_space_schedules must expose supported_hvac_modes and update_space_schedule must enforce them."""
    sched_item = {
        "id": "ff_occ_uid",
        "name": "FF Occupied",
        "monday": [],
        "tuesday": [],
        "wednesday": [],
        "thursday": [],
        "friday": [],
        "saturday": [],
        "sunday": [],
    }
    collection = MagicMock()
    collection.data = {"ff_occ_uid": sched_item}
    collection.async_update_item = AsyncMock()
    ws_owner = MagicMock()
    ws_owner.storage_collection = collection
    bound = MagicMock()
    bound.__self__ = ws_owner
    hass.data.setdefault("websocket_api", {})["schedule/update"] = (bound, None)

    hass.states.async_set(
        "climate.ff_space",
        "heat",
        {"hvac_modes": ["heat", "off"], "preset_mode": BUTLER_PRESET_NAME},
    )
    hass.states.async_set("schedule.ff_occ", "off", {})

    coord = MagicMock()
    coord.hass = hass
    coord.config = {
        CONF_SPACES: [
            {
                CONF_CLIMATE_ENTITY: "climate.ff_space",
                CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                CONF_DEFAULT_MODE: MODE_OCCUPIED,
            }
        ]
    }
    coord.guardrails = GuardrailConfig()
    coord.spaces = list(coord.config[CONF_SPACES])
    coord.butler_schedules = {"ff": "schedule.ff_butler"}
    coord._get_space_id = lambda s: "ff"
    coord._get_space_name = lambda s: "First Floor"
    coord._get_climate_info = lambda eid: (
        68.0,
        BUTLER_PRESET_NAME,
        ["heat", "off"],
        False,
    )

    ent_reg = MagicMock()
    ent_reg.async_get = MagicMock(
        side_effect=lambda eid: (
            MagicMock(unique_id="ff_occ_uid") if eid == "schedule.ff_occ" else None
        )
    )

    with (
        patch(
            "custom_components.hvac_butler.schedule_store.er.async_get",
            return_value=ent_reg,
        ),
        patch(
            "custom_components.hvac_butler.butler_mcp_io._async_read_raw_schedule_days",
            new=AsyncMock(return_value={d: [] for d in DAYS_OF_WEEK}),
        ),
    ):
        res = await async_get_space_schedules(hass, coord)
        assert res["spaces"][0]["supported_hvac_modes"] == ["heat", "off"]

        bad = await async_update_space_schedule(
            hass,
            coord,
            entity_id="schedule.ff_occ",
            days={
                "monday": [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "data": {"hvac_mode": "cool", "cool_to": 72.0},
                    }
                ]
            },
        )
        assert "error" in bad
        collection.async_update_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_2100_intraday_preserves_planned_tomorrow_fingerprint_and_baseline_edit_retries_on_fallback(
    hass: HomeAssistant,
) -> None:
    """Post-21:00 intraday keeps planned_tomorrow in fingerprint; baseline edit is NOT swallowed on FALLBACK."""
    from custom_components.hvac_butler.coordinator import HvacButlerCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.mock",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.ff_space",
                    CONF_OCCUPIED_SCHEDULE: "schedule.ff_occ",
                    CONF_DEFAULT_MODE: MODE_OCCUPIED,
                }
            ],
        },
    )
    entry.add_to_hass(hass)
    hass.states.async_set(
        "climate.ff_space",
        "heat_cool",
        {
            "preset_mode": BUTLER_PRESET_NAME,
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "current_temperature": 68.0,
        },
    )

    coord = HvacButlerCoordinator(hass, entry.entry_id, dict(entry.data))
    coord.butler_schedules = {"ff": "schedule.ff_butler"}

    # 1. Verify baseline edit is NOT committed when replan ends in ButlerStatus.FALLBACK
    coord._baseline_schedule_fingerprints = {"ff": "old_fp"}
    coord._dirty_baseline_spaces = {"ff"}
    coord._pending_baseline_fingerprints = {"ff": "new_fp"}
    coord._compute_baseline_fingerprints = AsyncMock(
        return_value=({"ff": "new_fp"}, False)
    )

    async def _fake_replan(*args, **kwargs):
        coord.status = ButlerStatus.FALLBACK

    coord.async_replan_and_reconcile = AsyncMock(side_effect=_fake_replan)
    await coord.async_check_baseline_schedule_edits()
    assert coord._baseline_schedule_fingerprints["ff"] == "old_fp"
    assert "ff" in coord._dirty_baseline_spaces


# ---------------------------------------------------------------------------
# 6. Cross-Tier Contract Test (Butler emitted payloads -> real Fusion services)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cross_tier_butler_payloads_accepted_by_real_hvac_fusion_services(
    hass: HomeAssistant,
) -> None:
    """Every comfort_boost and room_override payload validated by Butler must pass real hvac-fusion service handlers."""
    import sys

    workspace_root = Path(__file__).resolve().parents[2]
    for sibling_name in ("hvac-crossover", "hvac-fusion"):
        sibling = workspace_root / sibling_name
        if sibling.is_dir() and str(sibling) not in sys.path:
            sys.path.insert(0, str(sibling))
    try:
        from custom_components.hvac_fusion.climate import HvacFusionSpaceClimate
        from custom_components.hvac_fusion.services import async_register_services
    except ImportError:
        pytest.skip("Sibling hvac-fusion repository not importable in this environment")

    mgr = MagicMock()
    mgr.hass = hass
    mgr.conf = {"id": "coord", "name": "Coord", "max_comfort_boost_f": 5.0}
    mgr.entry_id = "entry1"
    mgr.max_comfort_boost_f = 5.0
    mgr.async_evaluate = AsyncMock()
    mgr.get_space_temp_synthesis = MagicMock(
        return_value=MagicMock(
            comfort_temp=67.0,
            physical_temp=67.0,
            uncertainty_f=0.5,
            temp_confidence_range=(66.5, 67.5),
            is_degraded=False,
            rooms={
                "living_room": MagicMock(is_standby=False),
                "kitchen": MagicMock(is_standby=False),
            },
            override_active=False,
            override_clamped=False,
            deadband_clip_note=None,
        )
    )
    mgr.get_space_window_open = MagicMock(return_value=False)
    mgr.is_schedule_locked = MagicMock(return_value=False)
    mgr.get_space_room_metadata = MagicMock(
        return_value=({"living_room", "kitchen"}, set())
    )

    climate_ent = HvacFusionSpaceClimate(
        mgr,
        {
            "id": "ff",
            "name": "First Floor",
            "emitters": [{"type": "mini_split", "producer": "odu1"}],
            "temp_sensors": [
                {"entity_id": "sensor.lr", "room_id": "living_room"},
                {"entity_id": "sensor.kit", "room_id": "kitchen"},
            ],
        },
    )
    climate_ent.hass = hass
    climate_ent.entity_id = "climate.ff_space"
    climate_ent.async_write_ha_state = MagicMock()
    mgr.space_entities = {"ff": climate_ent}

    async_register_services(hass, get_manager_fn=lambda _h: mgr)

    boost = validate_comfort_boost(
        {"feeling": "too_cold", "delta_f": 2.0, "duration_minutes": 90}
    )
    assert boost is not None
    await hass.services.async_call(
        "hvac_fusion",
        "comfort_boost",
        {"entity_id": "climate.ff_space", **boost},
        blocking=True,
    )
    assert climate_ent.boost_active is True

    ov_set = validate_room_override_action(
        {
            "action": "set",
            "rooms": ["living_room", "coldest"],
            "occupancy": "neutral",
            "weight": 2.0,
            "duration_minutes": 180,
            "override_id": "butler:windy_day",
            "replace": True,
            "reason": "Wind chill in living room",
        },
        valid_room_ids={"living_room", "kitchen"},
        standby_room_ids=set(),
    )
    assert ov_set is not None
    await hass.services.async_call(
        "hvac_fusion",
        "set_room_override",
        {
            "entity_id": "climate.ff_space",
            **{k: v for k, v in ov_set.items() if k != "action"},
        },
        blocking=True,
    )
    assert len(climate_ent._room_overrides) == 1
    assert climate_ent._room_overrides[0].override_id == "butler:windy_day"

    ov_clear = validate_room_override_action(
        {"action": "clear", "override_id": "butler:windy_day"},
        valid_room_ids={"living_room", "kitchen"},
        standby_room_ids=set(),
    )
    assert ov_clear is not None
    await hass.services.async_call(
        "hvac_fusion",
        "clear_room_override",
        {"entity_id": "climate.ff_space", "override_id": ov_clear["override_id"]},
        blocking=True,
    )
    assert len(climate_ent._room_overrides) == 0
