"""Nightly Macro-Planner and Intraday Plan-Revision execution loops for HVAC Butler."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .coordinator import HvacButlerCoordinator

from .ai_validation import validate_intraday_room_overrides
from .const import (
    AI_FAILED_RETRY_LEASE,
    AWAY_ALARM_STATES,
    BUTLER_PRESET_NAME,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_UNOCCUPIED_SCHEDULE,
    DAYS_OF_WEEK,
    HVAC_FUSION_DOMAIN,
    HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE,
    HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE,
    INTRADAY_COOLDOWN_PERIOD,
    MODE_OCCUPIED,
    NIGHTLY_PLAN_HOUR,
    RECENT_ENDED_EVENT_GRACE,
    ButlerStatus,
    JournalKind,
    NotebookScope,
    RoomOverrideAction,
    TelemetryContext,
    TriggerType,
    WatchWakeReason,
    WeatherStatus,
)
from .guardrails import (
    validate_and_clamp_blocks,
    validate_comfort_boost,
    validate_room_override_action,
)
from .heuristics import (
    build_heuristic_intraday_revision,
    build_heuristic_nightly_plan,
)
from .prompts import (
    IntradayPlanContext,
    NightlyPlanContext,
    SpaceIntradayContext,
    SpaceNightlyContext,
    build_intraday_context_payload,
    build_intraday_prompt,
    build_nightly_context_payload,
    build_nightly_prompt,
)
from .schedule_store import (
    async_ensure_butler_schedule,
    async_read_schedule,
    async_write_butler_schedule,
)
from .schedule_utils import (
    ScheduleBlock,
    build_butler_week_payload,
    merge_intraday_blocks,
    minutes_to_time_str,
    parse_ha_blocks,
    slice_blocks_to_window,
)
from .telemetry import ACTIVE_TELEMETRY_CONTEXT, measure_prompt_sections
from .watch_engine import WatchParseResult

_LOGGER = logging.getLogger(__name__)

_TRIGGER_LABELS: dict[str, str] = {
    TriggerType.PRESENCE_CHANGE.value: "Presence",
    TriggerType.ALARM_CHANGE.value: "Arm/Disarm",
    TriggerType.CALENDAR_EVENT.value: "Calendar",
    TriggerType.NOTEBOOK_UPDATED.value: "Notebook",
    TriggerType.BASELINE_SCHEDULE_CHANGED.value: "Schedule Edit",
    TriggerType.MANUAL_INTRADAY.value: "Manual Check",
    TriggerType.WEATHER_RECOVERED.value: "Weather Recovery",
}


def _resolve_trigger_label(raw_trigger_type: str, trigger_event: dict[str, Any]) -> str:
    """Resolve a human-readable journal badge label for an intraday trigger."""
    if raw_trigger_type == TriggerType.WATCH_TRIGGERED.value:
        return (
            "Recheck"
            if trigger_event.get("reason") == WatchWakeReason.RECHECK_AT
            else "Watch"
        )
    return _TRIGGER_LABELS.get(
        raw_trigger_type, raw_trigger_type.replace("_", " ").title()
    )


def _resolve_run_status(
    *, any_write_failed: bool, ai_failed: bool, any_guardrail_fallback: bool
) -> ButlerStatus:
    """Derive canonical ButlerStatus from write/AI/guardrail outcomes."""
    if any_write_failed:
        return ButlerStatus.ERROR
    if ai_failed or any_guardrail_fallback:
        return ButlerStatus.FALLBACK
    return ButlerStatus.OK


def _filter_calendar_for_spaces(
    coordinator: HvacButlerCoordinator,
    start_dt: datetime,
    end_dt: datetime,
    space_ids: set[str] | None,
) -> list[dict[str, Any]]:
    """Return planner-formatted calendar occurrences affecting any space in `space_ids`."""
    events = coordinator.calendar_store.get_events_in_range(start_dt, end_dt)
    if space_ids is not None:
        events = [
            ev
            for ev in events
            if ev.affected_space_ids() is None
            or bool(space_ids.intersection(ev.affected_space_ids() or ()))
        ]
    return [ev.to_planner_dict() for ev in events]


def _collect_recently_ended_events(
    coordinator: HvacButlerCoordinator,
    now_local: datetime,
    space_ids: set[str] | None,
) -> list[Any]:
    """Return timed events whose window ended within `RECENT_ENDED_EVENT_GRACE` (strict UTC math)."""
    now_utc = dt_util.as_utc(now_local)
    lookback_utc = now_utc - RECENT_ENDED_EVENT_GRACE
    candidates = coordinator.calendar_store.get_events_in_range(lookback_utc, now_utc)
    ended: list[Any] = []
    for ev in candidates:
        if ev.all_day:
            continue
        if space_ids is not None:
            aff = ev.affected_space_ids()
            if aff is not None and not space_ids.intersection(aff):
                continue
        try:
            ev_end_utc = dt_util.as_utc(ev.end_dt())
        except ValueError:
            continue
        if lookback_utc <= ev_end_utc <= now_utc:
            ended.append(ev)
    return ended


def _install_or_retry_watch(
    coordinator: HvacButlerCoordinator,
    *,
    space_id: str,
    ai_failed: bool,
    raw_watch: Any,
    next_boundary_utc: datetime | None,
    now_utc: datetime,
) -> WatchParseResult | None:
    """Install AI-emitted watch on success or arm retry lease when AI failed."""
    if ai_failed:
        coordinator.watch_manager.arm_retry_lease(
            space_id, delay=AI_FAILED_RETRY_LEASE, now_utc=now_utc
        )
        return None
    parse_res = coordinator.watch_manager.install_watch(
        space_id,
        raw_watch,
        next_boundary_utc=next_boundary_utc,
        now_utc=now_utc,
    )
    if parse_res is not None and (parse_res.warnings or parse_res.used_fallback):
        _LOGGER.warning(
            "Watch for %s adjusted%s: %s",
            space_id,
            " (reverted to default)" if parse_res.used_fallback else "",
            "; ".join(parse_res.warnings) or "used default watch",
        )
    return parse_res


def _collect_entity_mining_texts(
    *,
    house_notes: str,
    space_notes_list: list[str],
    playbooks: dict[str, str],
    calendar_events: list[dict[str, Any]],
    trigger_event: dict[str, Any] | None = None,
) -> list[str]:
    """Collect active prompt prose strings to mine for referenced HA entity IDs."""
    texts: list[str] = []
    if house_notes:
        texts.append(house_notes)
    for note in space_notes_list:
        if note:
            texts.append(note)
    for pb_text in playbooks.values():
        if pb_text:
            texts.append(pb_text)
    for ev in calendar_events:
        for k in ("summary", "description"):
            val = ev.get(k)
            if isinstance(val, str) and val:
                texts.append(val)
        sp_map = ev.get("spaces")
        if isinstance(sp_map, dict):
            for sp_note in sp_map.values():
                if isinstance(sp_note, str) and sp_note:
                    texts.append(sp_note)
    if isinstance(trigger_event, dict):
        for k in ("summary", "matched_trigger", "watching_summary"):
            val = trigger_event.get(k)
            if isinstance(val, str) and val:
                texts.append(val)
    return texts


async def async_run_nightly_plan_locked(
    coordinator: HvacButlerCoordinator,
    *,
    manual: bool = False,
    weather_recovered: bool = False,
    trigger_event: dict[str, Any] | None = None,
    derive_space_fn: Callable[[HomeAssistant, str], tuple[str, str]],
    ensure_schedule_fn: Callable[..., Any] = async_ensure_butler_schedule,
    read_schedule_fn: Callable[..., Any] = async_read_schedule,
    write_schedule_fn: Callable[..., Any] = async_write_butler_schedule,
    now_local_fn: Callable[[], datetime] | None = None,
    utc_now_fn: Callable[[], datetime] | None = None,
) -> bool:
    """Execute the serialized Nightly Macro-Planner body across all configured spaces."""
    if not coordinator.spaces:
        coordinator.status = ButlerStatus.IDLE
        coordinator.daily_plan_summary = "No spaces configured."
        coordinator._notify_entities()
        return False

    get_local_now = now_local_fn or dt_util.now
    get_utc_now = utc_now_fn or (lambda: datetime.now(UTC))

    now_local = get_local_now()
    now_utc = dt_util.as_utc(now_local)
    now_min = min(1439, now_local.hour * 60 + now_local.minute)
    current_alarm_state = coordinator._get_current_alarm_state()
    current_alarm_ctx = coordinator._get_current_alarm_context(now_utc)
    tonight_day = DAYS_OF_WEEK[now_local.weekday()]
    tomorrow_dt = now_local + timedelta(days=1)
    tomorrow_day = DAYS_OF_WEEK[tomorrow_dt.weekday()]
    is_weekend_tomorrow = tomorrow_dt.weekday() >= 5
    # When run before 21:00 (e.g. daytime manual button press), plan full today (00:00–24:00)
    # plus tomorrow so the current day is populated immediately rather than left blank.
    tonight_start_min = (
        NIGHTLY_PLAN_HOUR * 60 if now_local.hour >= NIGHTLY_PLAN_HOUR else 0
    )
    today_start_time = minutes_to_time_str(tonight_start_min)

    coordinator.status = ButlerStatus.PLANNING
    coordinator._notify_entities()

    weather_summary, outdoor_temp = await coordinator._async_get_weather_context(
        tomorrow_dt.date().isoformat()
    )
    weather_degraded = bool(
        coordinator.configured_weather_entities
        and weather_summary.get("status")
        in (WeatherStatus.UNAVAILABLE.value, WeatherStatus.PARTIAL.value)
    )

    space_contexts: list[SpaceNightlyContext] = []
    space_meta: dict[str, dict[str, Any]] = {}

    for space_conf in coordinator.spaces:
        climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
        occ_eid = space_conf.get(CONF_OCCUPIED_SCHEDULE)
        unocc_eid = space_conf.get(CONF_UNOCCUPIED_SCHEDULE) or ""
        if not climate_eid or not occ_eid:
            continue

        space_id, space_name = derive_space_fn(coordinator.hass, climate_eid)
        curr_temp, preset, modes, is_locked = coordinator._get_climate_info(climate_eid)
        temp_degraded, temp_range = coordinator._get_climate_temp_quality(climate_eid)
        default_mode = space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED)

        occ_week = await read_schedule_fn(coordinator.hass, occ_eid)
        unocc_week = (
            await read_schedule_fn(coordinator.hass, unocc_eid)
            if unocc_eid
            else {day: [] for day in DAYS_OF_WEEK}
        )

        occ_tonight = slice_blocks_to_window(
            occ_week[tonight_day], tonight_start_min, 1440
        )
        occ_tomorrow = slice_blocks_to_window(occ_week[tomorrow_day], 0, 1440)
        unocc_tonight = (
            slice_blocks_to_window(unocc_week[tonight_day], tonight_start_min, 1440)
            if unocc_eid
            else []
        )
        unocc_tomorrow = (
            slice_blocks_to_window(unocc_week[tomorrow_day], 0, 1440)
            if unocc_eid
            else []
        )

        use_unocc = default_mode != MODE_OCCUPIED and bool(unocc_eid)
        live_cert = coordinator.watch_manager.get_space_certainty(
            space_id, now_utc=now_utc
        )
        # Include current_butler_remaining only when it actually differs from default baseline
        butler_schedule_eid = coordinator.butler_schedules.get(space_id)
        current_butler_rem: list[ScheduleBlock] = []
        if butler_schedule_eid:
            butler_week = await read_schedule_fn(coordinator.hass, butler_schedule_eid)
            butler_today_blocks = butler_week.get(tonight_day, [])
            if butler_today_blocks:
                live_rem = slice_blocks_to_window(butler_today_blocks, now_min, 1440)
                default_today_blocks = (
                    unocc_week[tonight_day] if use_unocc else occ_week[tonight_day]
                )
                default_rem = slice_blocks_to_window(
                    default_today_blocks, now_min, 1440
                )
                if live_rem and live_rem != default_rem:
                    current_butler_rem = live_rem
        if prev_def := coordinator._deferred_cancels.pop(space_id, None):
            prev_def()
        space_contexts.append(
            SpaceNightlyContext(
                space_id=space_id,
                name=space_name,
                default_mode=default_mode if use_unocc else MODE_OCCUPIED,
                current_temp=curr_temp,
                active_preset=preset,
                occupied_tonight=occ_tonight,
                occupied_tomorrow=occ_tomorrow,
                unoccupied_tonight=unocc_tonight,
                unoccupied_tomorrow=unocc_tomorrow,
                supported_hvac_modes=modes,
                space_notes=coordinator.notebook_store.format_notes_for_scope(space_id),
                presence_sensors=coordinator.watch_manager.get_space_sensor_states(
                    space_id, now_utc=now_utc, compact=True
                ),
                occupancy_certainty=live_cert.to_dict(include_contributions=True),
                temp_sensor_degraded=temp_degraded,
                temp_confidence_range=temp_range,
                current_butler_remaining=current_butler_rem,
            )
        )
        space_meta[space_id] = {
            "name": space_name,
            "climate_eid": climate_eid,
            "curr_temp": curr_temp,
            "temp_degraded": temp_degraded,
            "default_mode": default_mode,
            "modes": set(modes),
            "is_locked": is_locked,
            "baseline_tonight": unocc_tonight if use_unocc else occ_tonight,
            "baseline_tomorrow": unocc_tomorrow if use_unocc else occ_tomorrow,
            "reference_tonight": [*occ_week[tonight_day], *unocc_week[tonight_day]],
            "reference_tomorrow": [
                *occ_week[tomorrow_day],
                *unocc_week[tomorrow_day],
            ],
            "baseline_fp": (
                (
                    coordinator._serialize_week_schedule(occ_week),
                    coordinator._serialize_week_schedule(unocc_week),
                )
                if any(occ_week.values())
                and (not unocc_eid or any(unocc_week.values()))
                else None
            ),
        }

    if not space_contexts:
        coordinator.status = ButlerStatus.IDLE
        coordinator.daily_plan_summary = "No spaces with baseline schedules configured."
        coordinator._notify_entities()
        return False

    location_context = coordinator._get_location_context()

    tonight_start_dt = now_local.replace(
        hour=tonight_start_min // 60,
        minute=tonight_start_min % 60,
        second=0,
        microsecond=0,
    )
    tomorrow_end_dt = (now_local + timedelta(days=2)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    event_window_start = max(tonight_start_dt, now_local)
    nightly_events = coordinator.calendar_store.get_events_in_range(
        event_window_start, tomorrow_end_dt
    )
    nightly_calendar_events = [ev.to_planner_dict() for ev in nightly_events]
    nightly_recently_ended = (
        _collect_recently_ended_events(coordinator, now_local, None)
        if trigger_event is not None
        else []
    )
    nightly_recently_ended_dicts = [
        ev.to_planner_dict() for ev in nightly_recently_ended
    ]
    nightly_playbooks = coordinator.notebook_store.get_reference_playbooks(
        active_events=[*nightly_events, *nightly_recently_ended],
        weather_summary=weather_summary,
    )

    house_notes_text = coordinator.notebook_store.format_notes_for_scope(
        NotebookScope.HOUSE
    )
    nightly_exclude_ids: set[str] = {
        eid for sc in space_contexts for eid in sc.presence_sensors
    }
    nightly_referenced = coordinator._collect_referenced_entities(
        _collect_entity_mining_texts(
            house_notes=house_notes_text,
            space_notes_list=[sc.space_notes for sc in space_contexts],
            playbooks=nightly_playbooks,
            calendar_events=[*nightly_calendar_events, *nightly_recently_ended_dicts],
            trigger_event=trigger_event,
        ),
        exclude_ids=nightly_exclude_ids,
        now_utc=now_utc,
    )

    ctx = NightlyPlanContext(
        timestamp_iso=now_local.isoformat(),
        tonight_day=tonight_day,
        tomorrow_day=tomorrow_day,
        is_weekend_tomorrow=is_weekend_tomorrow,
        weather_summary=weather_summary,
        spaces=space_contexts,
        today_start_time=today_start_time,
        location_context=location_context,
        current_alarm_state=current_alarm_state,
        current_alarm=current_alarm_ctx,
        curated_calendars=coordinator.configured_calendars,
        referenced_entities=nightly_referenced,
        trigger_event=trigger_event,
        house_notes=house_notes_text,
        calendar_events=nightly_calendar_events,
        recently_ended_events=nightly_recently_ended_dicts,
        reference_playbooks=nightly_playbooks,
    )
    prompt_payload = build_nightly_context_payload(ctx, coordinator.guardrails)
    prompt = build_nightly_prompt(
        ctx, coordinator.guardrails, prebuilt_payload=prompt_payload
    )
    nightly_section_chars = measure_prompt_sections(prompt, prompt_payload)

    ai_json: dict[str, Any] | None = None
    ai_spaces: dict[str, Any] = {}
    ai_failed = False
    unlocked_space_ids = [
        sid for sid, meta in space_meta.items() if not meta["is_locked"]
    ]
    nightly_prompt_utc = get_utc_now()
    nightly_prompt_seq = coordinator._next_causal_seq()
    for _sid in unlocked_space_ids:
        coordinator._last_ai_prompt_seq_by_space[_sid] = nightly_prompt_seq
    ctx_tok = ACTIVE_TELEMETRY_CONTEXT.set(TelemetryContext.NIGHTLY.value)
    try:
        ai_json = await coordinator._async_call_ai_task(
            "hvac_butler_nightly_plan",
            prompt,
            validator=lambda res: coordinator._validate_spaces_watches(
                res, unlocked_space_ids, reference_utc=nightly_prompt_utc
            ),
            enable_lookup_tools=True,
        )
        ai_spaces = ai_json.get("spaces", {}) if isinstance(ai_json, dict) else {}
        coordinator.last_error = None
    except Exception as err:  # noqa: BLE001 - AI task failures degrade cleanly to heuristics
        ai_failed = True
        coordinator.last_error = str(err).splitlines()[0][:240]
        _LOGGER.warning(
            "Nightly plan AI task failed, using deterministic heuristic fallback: %s",
            err,
        )
        ai_json = build_heuristic_nightly_plan(ctx, coordinator.guardrails)
        ai_spaces = ai_json.get("spaces", {})
    finally:
        ACTIVE_TELEMETRY_CONTEXT.reset(ctx_tok)

    if coordinator._unloaded:
        return False

    any_guardrail_fallback = False
    any_write_failed = False
    summaries: dict[str, str] = {}
    journal_spaces: dict[str, dict[str, Any]] = {}
    spaces_modified = 0
    guardrails = coordinator.guardrails

    for space_id, meta in space_meta.items():
        if meta["is_locked"]:
            summaries[space_id] = "Skipped (schedule currently being edited)."
            journal_spaces[space_id] = {
                "name": meta["name"],
                "changed": False,
                "summary": summaries[space_id],
                "fallback": False,
                "locked": True,
                "comfort_boost": None,
                "guardrail_notes": [],
                "before_blocks": {
                    tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                    tomorrow_day: [b.to_ha_dict() for b in meta["baseline_tomorrow"]],
                },
                "after_blocks": {
                    tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                    tomorrow_day: [b.to_ha_dict() for b in meta["baseline_tomorrow"]],
                },
            }
            continue

        ai_entry = ai_spaces.get(space_id, {}) if isinstance(ai_spaces, dict) else {}
        tonight_res = validate_and_clamp_blocks(
            ai_entry.get("tonight_remaining"),
            meta["baseline_tonight"],
            tonight_start_min,
            1440,
            guardrails,
            outdoor_temp_f=outdoor_temp,
            supported_hvac_modes=meta["modes"],
            reference_blocks=meta["reference_tonight"],
        )
        tomorrow_res = validate_and_clamp_blocks(
            ai_entry.get("tomorrow"),
            meta["baseline_tomorrow"],
            0,
            1440,
            guardrails,
            outdoor_temp_f=outdoor_temp,
            supported_hvac_modes=meta["modes"],
            reference_blocks=meta["reference_tomorrow"],
        )
        used_fallback = tonight_res.used_fallback or tomorrow_res.used_fallback
        blocks_changed = (
            tonight_res.blocks != meta["baseline_tonight"]
            or tomorrow_res.blocks != meta["baseline_tomorrow"]
        )
        if used_fallback and not ai_failed:
            any_guardrail_fallback = True

        butler_schedule_eid = coordinator.butler_schedules.get(space_id)
        if not butler_schedule_eid:
            butler_schedule_eid = await ensure_schedule_fn(
                coordinator.hass, space_id, meta["name"]
            )
            if butler_schedule_eid:
                coordinator.butler_schedules[space_id] = butler_schedule_eid

        write_ok = True
        post_write_today: list[ScheduleBlock] = tonight_res.blocks
        if butler_schedule_eid:
            async with coordinator._schedule_write_lock:
                if coordinator._unloaded:
                    return False
                tonight_write_blocks = tonight_res.blocks
                if tonight_start_min > 0:
                    existing_butler_week = await read_schedule_fn(
                        coordinator.hass, butler_schedule_eid
                    )
                    existing_today = existing_butler_week.get(tonight_day, [])
                    if existing_today:
                        tonight_write_blocks = merge_intraday_blocks(
                            existing_today,
                            tonight_res.blocks,
                            split_min=tonight_start_min,
                        )
                week_payload = build_butler_week_payload(
                    tonight_day=tonight_day,
                    tonight_blocks=tonight_write_blocks,
                    tomorrow_day=tomorrow_day,
                    tomorrow_blocks=tomorrow_res.blocks,
                )
                wrote = await write_schedule_fn(
                    coordinator.hass,
                    butler_schedule_eid,
                    f"{meta['name']} Butler",
                    week_payload,
                )
                write_ok = wrote is not False
                if write_ok:
                    post_write_today = tonight_write_blocks
        if not write_ok:
            blocks_changed = False
            any_write_failed = True
        if blocks_changed and not used_fallback:
            spaces_modified += 1

        if not write_ok:
            summaries[space_id] = "Schedule write failed; plan not applied."
        elif used_fallback:
            summaries[space_id] = "Fallback to baseline schedule."
        else:
            summaries[space_id] = str(
                ai_entry.get("daily_plan_summary") or "Plan updated."
            )

        guardrail_notes: list[str] = []
        if not write_ok:
            guardrail_notes.append("Schedule write failed; blocks not applied.")
        if tonight_res.warnings:
            guardrail_notes.extend(tonight_res.warnings)
        if tonight_res.fallback_reason:
            guardrail_notes.append(f"Tonight fallback: {tonight_res.fallback_reason}")
        if tomorrow_res.warnings:
            guardrail_notes.extend(tomorrow_res.warnings)
        if tomorrow_res.fallback_reason:
            guardrail_notes.append(f"Tomorrow fallback: {tomorrow_res.fallback_reason}")

        recorded_tonight = tonight_res.blocks if write_ok else meta["baseline_tonight"]
        recorded_tomorrow = (
            tomorrow_res.blocks if write_ok else meta["baseline_tomorrow"]
        )
        if coordinator._unloaded:
            return False
        post_ai_utc = get_utc_now()
        post_ai_local = get_local_now()
        watch_res = _install_or_retry_watch(
            coordinator,
            space_id=space_id,
            ai_failed=ai_failed,
            raw_watch=ai_entry.get("watch"),
            next_boundary_utc=None,
            now_utc=post_ai_utc,
        )
        if not ai_failed and write_ok:
            if meta.get("baseline_fp") is not None:
                async with coordinator._baseline_poll_lock:
                    coordinator._baseline_schedule_fingerprints[space_id] = meta[
                        "baseline_fp"
                    ]
                    if (
                        coordinator._pending_baseline_fingerprints.get(space_id)
                        == meta["baseline_fp"]
                    ):
                        coordinator._dirty_baseline_spaces.discard(space_id)
                        coordinator._pending_baseline_fingerprints.pop(space_id, None)
            end_of_today_plan = (post_ai_local + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            end_of_tomorrow_plan = end_of_today_plan + timedelta(days=1)
            today_cal_plan = _filter_calendar_for_spaces(
                coordinator, post_ai_local, end_of_today_plan, {space_id}
            )
            tomorrow_cal_plan = _filter_calendar_for_spaces(
                coordinator, end_of_today_plan, end_of_tomorrow_plan, {space_id}
            )
            coordinator._last_ai_fingerprint_by_space[space_id] = (
                coordinator._build_space_fingerprint(
                    space_id=space_id,
                    current_day=tonight_day,
                    unsliced_today_blocks=post_write_today,
                    alarm_state=coordinator._get_current_alarm_state(),
                    calendar_events=today_cal_plan,
                    indoor_temp=meta.get("curr_temp"),
                    outdoor_temp=outdoor_temp,
                    now_utc=post_ai_utc,
                    planned_tomorrow=(tomorrow_day, recorded_tomorrow),
                    planned_tomorrow_calendar=(tomorrow_day, tomorrow_cal_plan),
                    indoor_temp_degraded=bool(meta.get("temp_degraded", False)),
                )
            )
        active_watch = coordinator.watch_manager.get_space_watch(space_id)
        journal_spaces[space_id] = {
            "name": meta["name"],
            "changed": bool(blocks_changed and not used_fallback),
            "summary": summaries[space_id],
            "fallback": bool(used_fallback),
            "locked": False,
            "comfort_boost": None,
            "guardrail_notes": guardrail_notes,
            **(
                {"watch_warnings": list(watch_res.warnings)}
                if watch_res is not None and watch_res.warnings
                else {}
            ),
            **({"watch": active_watch.to_dict()} if active_watch is not None else {}),
            "before_blocks": {
                tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                tomorrow_day: [b.to_ha_dict() for b in meta["baseline_tomorrow"]],
            },
            "after_blocks": {
                tonight_day: [b.to_ha_dict() for b in recorded_tonight],
                tomorrow_day: [b.to_ha_dict() for b in recorded_tomorrow],
            },
        }

    if coordinator._unloaded:
        return False

    total_spaces = len(space_meta)
    if ai_failed:
        coordinator.daily_plan_headline = (
            f"Heuristic fallback ({spaces_modified} of {total_spaces} spaces adjusted)"
            if spaces_modified
            else f"Heuristic fallback (all {total_spaces} spaces match baseline)"
        )
    elif spaces_modified == 0:
        coordinator.daily_plan_headline = f"All {total_spaces} spaces match baseline"
    else:
        coordinator.daily_plan_headline = (
            f"{spaces_modified} of {total_spaces} spaces differ from baseline"
        )
    coordinator.space_daily_summaries = summaries
    coordinator.daily_plan_summary = " | ".join(
        f"{space_meta[s]['name']}: {txt}" for s, txt in summaries.items()
    )
    coordinator.last_nightly_run = now_local.isoformat()
    coordinator.status = _resolve_run_status(
        any_write_failed=any_write_failed,
        ai_failed=ai_failed,
        any_guardrail_fallback=any_guardrail_fallback,
    )
    coordinator._weather_degraded = weather_degraded
    if weather_degraded:
        coordinator._arm_weather_recovery_listener()
    else:
        coordinator._disarm_weather_recovery_listener()

    if weather_recovered:
        plan_trigger: dict[str, Any] = {
            "type": TriggerType.WEATHER_RECOVERED.value,
            "label": "Weather Recovery Plan",
            "manual": manual,
        }
    elif trigger_event is not None:
        raw_t = str(trigger_event.get("type") or TriggerType.SCHEDULED_PLAN.value)
        plan_trigger = {
            **trigger_event,
            "type": raw_t,
            "label": _resolve_trigger_label(raw_t, trigger_event),
            "manual": manual,
        }
    else:
        plan_trigger = {
            "type": (
                TriggerType.MANUAL_PLAN.value
                if manual
                else TriggerType.SCHEDULED_PLAN.value
            ),
            "label": "Plan",
            "manual": manual,
        }
    await coordinator.journal.async_append(
        {
            "timestamp": now_local.isoformat(),
            "kind": JournalKind.PLAN.value,
            "status": coordinator.status,
            "heuristic": bool(ai_failed),
            "weather_degraded": weather_degraded,
            "trigger": plan_trigger,
            "target_days": [tonight_day, tomorrow_day],
            "weather_snapshot": weather_summary,
            "headline": coordinator.daily_plan_headline,
            "error": coordinator.last_error,
            "spaces": journal_spaces,
            "raw_response": ai_json,
        }
    )
    if not coordinator._unloaded:
        if not ai_failed:
            await coordinator.telemetry.async_record_run(
                TelemetryContext.NIGHTLY.value,
                section_chars=nightly_section_chars,
                changed=spaces_modified > 0,
                total_spaces=total_spaces,
                now_utc=get_utc_now(),
            )
        coordinator.reschedule_calendar_boundary()
    coordinator._notify_entities()
    return True


async def async_run_intraday_revision(
    coordinator: HvacButlerCoordinator,
    trigger_event: dict[str, Any],
    target_space_ids: list[str] | None = None,
    bypass_cooldown: bool = False,
    *,
    derive_space_fn: Callable[[HomeAssistant, str], tuple[str, str]],
    read_schedule_fn: Callable[..., Any] = async_read_schedule,
    write_schedule_fn: Callable[..., Any] = async_write_butler_schedule,
    now_local_fn: Callable[[], datetime] | None = None,
    utc_now_fn: Callable[[], datetime] | None = None,
) -> bool:
    """Run event-driven Intraday Plan-Revision for affected space(s)."""
    get_local_now = now_local_fn or dt_util.now
    get_utc_now = utc_now_fn or (lambda: datetime.now(UTC))

    now_local = get_local_now()
    now_utc = dt_util.as_utc(now_local)
    current_day = DAYS_OF_WEEK[now_local.weekday()]
    # Quantize now to current minute (clamped < 1440)
    now_min = min(1439, now_local.hour * 60 + now_local.minute)
    now_time_str = minutes_to_time_str(now_min)

    weather_summary, outdoor_temp = await coordinator._async_get_weather_context(
        now_local.date().isoformat()
    )

    current_alarm_state = coordinator._get_current_alarm_state()
    current_alarm_ctx = coordinator._get_current_alarm_context(now_utc)
    has_room_override_svc_global = coordinator.hass.services.has_service(
        HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE
    )
    any_space_supports_room_overrides = False
    if has_room_override_svc_global:
        for _sc in coordinator.spaces:
            _c_eid = str(_sc.get(CONF_CLIMATE_ENTITY) or "").strip()
            if not _c_eid:
                continue
            _r_ctx, _ov_ctx, _vr, _sr = coordinator._get_climate_room_context(_c_eid)
            if _r_ctx or _ov_ctx:
                any_space_supports_room_overrides = True
                break

    latest_plan_spaces = coordinator._get_valid_latest_plan_spaces(now_utc)

    space_contexts: list[SpaceIntradayContext] = []
    space_meta: dict[str, dict[str, Any]] = {}
    other_spaces_summary: list[dict[str, Any]] = []

    for space_conf in coordinator.spaces:
        climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
        occ_eid = space_conf.get(CONF_OCCUPIED_SCHEDULE)
        unocc_eid = space_conf.get(CONF_UNOCCUPIED_SCHEDULE) or ""
        if not climate_eid or not occ_eid:
            continue

        space_id, space_name = derive_space_fn(coordinator.hass, climate_eid)
        if target_space_ids is not None and space_id not in target_space_ids:
            curr_temp, preset, _modes, _is_locked = coordinator._get_climate_info(
                climate_eid
            )
            other_cert = coordinator.watch_manager.get_space_certainty(
                space_id, now_utc=now_utc
            )
            other_spaces_summary.append(
                {
                    "space_id": space_id,
                    "name": space_name,
                    "current_temp": curr_temp,
                    "active_preset": preset,
                    "occupied_certainty": other_cert.occupied,
                    "unoccupied_certainty": other_cert.unoccupied,
                }
            )
            continue

        if not bypass_cooldown:
            last_ts = coordinator._last_intraday_by_space.get(space_id)
            if (
                last_ts is not None
                and (now_utc - dt_util.as_utc(last_ts)) < INTRADAY_COOLDOWN_PERIOD
            ):
                _LOGGER.debug(
                    "Skipping intraday revision for %s (cooldown active)", space_id
                )
                if trigger_event.get("type") == TriggerType.WATCH_TRIGGERED:
                    remaining = (
                        INTRADAY_COOLDOWN_PERIOD - (now_utc - dt_util.as_utc(last_ts))
                    ).total_seconds()
                    coordinator._schedule_deferred_watch_dispatch(
                        space_id,
                        trigger_event,
                        remaining + 1.0,
                        source_watch=coordinator._last_wake_watch_by_space.get(
                            space_id
                        ),
                        event_seq=coordinator._last_wake_event_seq_by_space.get(
                            space_id
                        ),
                    )
                continue

        if prev_def := coordinator._deferred_cancels.pop(space_id, None):
            prev_def()

        curr_temp, preset, modes, is_locked = coordinator._get_climate_info(climate_eid)
        temp_degraded, temp_range = coordinator._get_climate_temp_quality(climate_eid)
        rooms_ctx, active_overrides_ctx, valid_room_ids, standby_room_ids = (
            coordinator._get_climate_room_context(climate_eid)
        )
        has_room_override_svc = coordinator.hass.services.has_service(
            HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE
        )
        room_overrides_available = bool(
            has_room_override_svc
            and (rooms_ctx or active_overrides_ctx)
            and preset == BUTLER_PRESET_NAME
        )
        default_mode = space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED)

        occ_week = await read_schedule_fn(coordinator.hass, occ_eid)
        unocc_week = (
            await read_schedule_fn(coordinator.hass, unocc_eid)
            if unocc_eid
            else {day: [] for day in DAYS_OF_WEEK}
        )
        butler_schedule_eid = coordinator.butler_schedules.get(space_id)
        butler_week = (
            await read_schedule_fn(coordinator.hass, butler_schedule_eid)
            if butler_schedule_eid
            else {day: [] for day in DAYS_OF_WEEK}
        )

        occ_rem = slice_blocks_to_window(occ_week[current_day], now_min, 1440)
        unocc_rem = (
            slice_blocks_to_window(unocc_week[current_day], now_min, 1440)
            if unocc_eid
            else []
        )
        butler_rem = slice_blocks_to_window(butler_week[current_day], now_min, 1440)
        planned_rem = []
        plan_rec = latest_plan_spaces.get(space_id)
        if isinstance(plan_rec, dict):
            raw_plan_day = (plan_rec.get("after_blocks") or {}).get(current_day)
            if isinstance(raw_plan_day, list) and raw_plan_day:
                try:
                    candidate_planned = slice_blocks_to_window(
                        parse_ha_blocks(raw_plan_day), now_min, 1440
                    )
                    if (
                        candidate_planned
                        and candidate_planned[0].start_min == now_min
                        and candidate_planned[-1].end_min == 1440
                        and all(
                            a.end_min == b.start_min
                            for a, b in itertools.pairwise(candidate_planned)
                        )
                    ):
                        planned_rem = candidate_planned
                except (ValueError, KeyError, TypeError):
                    planned_rem = []

        live_cert = coordinator.watch_manager.get_space_certainty(
            space_id, now_utc=now_utc
        )
        trigger_type = trigger_event.get("type")
        if trigger_type in (
            TriggerType.WATCH_TRIGGERED,
            TriggerType.PRESENCE_CHANGE,
            TriggerType.MANUAL_INTRADAY,
        ):
            if current_alarm_state in AWAY_ALARM_STATES:
                wants_unocc = True
            elif live_cert.occupied >= 55:
                wants_unocc = False
            elif (live_cert.unoccupied >= 75 and live_cert.occupied < 50) or (
                trigger_type == TriggerType.PRESENCE_CHANGE
                and str(
                    trigger_event.get("to") or trigger_event.get("state") or ""
                ).lower()
                == STATE_OFF
            ):
                wants_unocc = True
            else:
                wants_unocc = default_mode != MODE_OCCUPIED
        elif str(trigger_event.get("to") or "").lower() in AWAY_ALARM_STATES or (
            trigger_type != TriggerType.ALARM_CHANGE
            and current_alarm_state in AWAY_ALARM_STATES
        ):
            wants_unocc = True
        else:
            # On disarmed / armed_home, each space reverts to its own default_mode
            wants_unocc = default_mode != MODE_OCCUPIED
        space_contexts.append(
            SpaceIntradayContext(
                space_id=space_id,
                name=space_name,
                default_mode=default_mode,
                current_temp=curr_temp,
                active_preset=preset,
                occupied_remaining=occ_rem,
                unoccupied_remaining=unocc_rem,
                current_butler_remaining=butler_rem,
                planned_remaining=planned_rem,
                supported_hvac_modes=modes,
                space_notes=coordinator.notebook_store.format_notes_for_scope(space_id),
                presence_sensors=coordinator.watch_manager.get_space_sensor_states(
                    space_id, now_utc=now_utc
                ),
                occupancy_certainty=live_cert.to_dict(include_contributions=True),
                previous_watch_warnings=list(
                    coordinator.watch_manager.get_previous_watch_warnings(space_id)
                ),
                temp_sensor_degraded=temp_degraded,
                temp_confidence_range=temp_range,
                rooms=rooms_ctx,
                active_room_overrides=active_overrides_ctx,
                room_overrides_available=room_overrides_available,
            )
        )
        space_meta[space_id] = {
            "name": space_name,
            "climate_eid": climate_eid,
            "curr_temp": curr_temp,
            "temp_degraded": temp_degraded,
            "valid_room_ids": valid_room_ids,
            "standby_room_ids": standby_room_ids,
            "room_overrides_available": room_overrides_available,
            "preset": preset,
            "modes": set(modes),
            "is_locked": is_locked,
            "existing_butler_today": butler_week[current_day],
            "existing_butler_week": butler_week,
            "current_butler_remaining": butler_rem,
            "baseline_remaining": (
                unocc_rem if (wants_unocc and unocc_rem) else occ_rem
            ),
            "reference_today": [*occ_week[current_day], *unocc_week[current_day]],
        }

    if not space_contexts:
        return True

    coordinator.status = ButlerStatus.REVISING
    coordinator._notify_entities()

    raw_trigger_type = str(trigger_event.get("type", JournalKind.INTRADAY))
    journal_trigger = {
        **trigger_event,
        "type": raw_trigger_type,
        "label": _resolve_trigger_label(raw_trigger_type, trigger_event),
    }

    recent_events = coordinator.journal.get_recent_context_since_keyframe(
        target_space_ids=list(space_meta.keys())
    )
    end_of_today_dt = (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    intraday_events = coordinator.calendar_store.get_events_in_range(
        now_local, end_of_today_dt
    )
    if target_space_ids is not None:
        target_set = set(space_meta.keys())
        intraday_events = [
            ev
            for ev in intraday_events
            if ev.affected_space_ids() is None
            or bool(target_set.intersection(ev.affected_space_ids() or ()))
        ]
    intraday_recently_ended = _collect_recently_ended_events(
        coordinator,
        now_local,
        set(space_meta.keys()) if target_space_ids is not None else None,
    )
    intraday_calendar_events = [ev.to_planner_dict() for ev in intraday_events]
    intraday_playbooks = coordinator.notebook_store.get_reference_playbooks(
        active_events=[*intraday_events, *intraday_recently_ended],
        weather_summary=weather_summary,
    )
    intraday_weather: dict[str, Any] = dict(weather_summary.get("current") or {})
    if weather_summary.get("status") is not None:
        intraday_weather["status"] = weather_summary["status"]
    if weather_summary.get("source") is not None:
        intraday_weather["source"] = weather_summary["source"]
    if weather_summary.get("note"):
        intraday_weather["note"] = weather_summary["note"]
    house_notes_text = coordinator.notebook_store.format_notes_for_scope(
        NotebookScope.HOUSE
    )
    intraday_recently_ended_dicts = [
        ev.to_planner_dict() for ev in intraday_recently_ended
    ]
    intraday_exclude_ids: set[str] = {
        eid for sc in space_contexts for eid in sc.presence_sensors
    }
    intraday_referenced = coordinator._collect_referenced_entities(
        _collect_entity_mining_texts(
            house_notes=house_notes_text,
            space_notes_list=[sc.space_notes for sc in space_contexts],
            playbooks=intraday_playbooks,
            calendar_events=[*intraday_calendar_events, *intraday_recently_ended_dicts],
            trigger_event=trigger_event,
        ),
        exclude_ids=intraday_exclude_ids,
        now_utc=now_utc,
    )
    ctx = IntradayPlanContext(
        timestamp_iso=now_local.isoformat(),
        current_day=current_day,
        now_time=now_time_str,
        trigger_event=trigger_event,
        current_weather=intraday_weather,
        spaces=space_contexts,
        current_alarm_state=current_alarm_state,
        current_alarm=current_alarm_ctx,
        curated_calendars=coordinator.configured_calendars,
        referenced_entities=intraday_referenced,
        any_space_supports_room_overrides=any_space_supports_room_overrides,
        recent_events=recent_events,
        house_notes=house_notes_text,
        calendar_events=intraday_calendar_events,
        recently_ended_events=intraday_recently_ended_dicts,
        reference_playbooks=intraday_playbooks,
        other_spaces_summary=other_spaces_summary,
    )
    intraday_payload, matches_plan_count = build_intraday_context_payload(
        ctx, coordinator.guardrails
    )
    prompt = build_intraday_prompt(
        ctx, coordinator.guardrails, prebuilt_payload=intraday_payload
    )
    intraday_section_chars = measure_prompt_sections(prompt, intraday_payload)
    intraday_telemetry_ctx = f"intraday:{raw_trigger_type}"

    ai_json: dict[str, Any] | None = None
    ai_failed = False
    target_watch_space_ids = list(space_meta.keys())
    intraday_prompt_utc = get_utc_now()
    intraday_prompt_seq = coordinator._next_causal_seq()
    for _sid in target_watch_space_ids:
        coordinator._last_ai_prompt_seq_by_space[_sid] = intraday_prompt_seq
    ctx_tok = ACTIVE_TELEMETRY_CONTEXT.set(intraday_telemetry_ctx)
    valid_rooms_by_space = {
        sid: meta["valid_room_ids"] for sid, meta in space_meta.items()
    }
    standby_rooms_by_space = {
        sid: meta["standby_room_ids"] for sid, meta in space_meta.items()
    }

    allowed_room_override_spaces = {
        sid for sid, meta in space_meta.items() if meta["room_overrides_available"]
    }

    def _validate_intraday_response(res: dict[str, Any]) -> list[str]:
        errs = coordinator._validate_spaces_watches(
            res, target_watch_space_ids, reference_utc=intraday_prompt_utc
        )
        errs.extend(
            validate_intraday_room_overrides(
                res,
                valid_rooms_by_space=valid_rooms_by_space,
                standby_rooms_by_space=standby_rooms_by_space,
                allowed_space_ids=allowed_room_override_spaces,
            )
        )
        return errs

    try:
        ai_json = await coordinator._async_call_ai_task(
            "hvac_butler_intraday_revision",
            prompt,
            validator=_validate_intraday_response,
            enable_lookup_tools=True,
        )
        ai_spaces = ai_json.get("spaces", {}) if isinstance(ai_json, dict) else {}
        coordinator.last_error = None
    except Exception as err:  # noqa: BLE001 - AI task failures degrade cleanly to heuristics
        ai_failed = True
        coordinator.last_error = str(err).splitlines()[0][:240]
        _LOGGER.warning(
            "Intraday revision AI task failed, using deterministic heuristic fallback: %s",
            err,
        )
        ai_json = build_heuristic_intraday_revision(ctx, coordinator.guardrails)
        ai_spaces = ai_json.get("spaces", {})
    finally:
        ACTIVE_TELEMETRY_CONTEXT.reset(ctx_tok)

    if coordinator._unloaded:
        return not ai_failed

    explanations: dict[str, str] = {}
    journal_spaces: dict[str, dict[str, Any]] = {}
    spaces_changed = 0
    any_guardrail_fallback = False
    any_write_failed = False
    guardrails = coordinator.guardrails
    has_comfort_boost = coordinator.hass.services.has_service(
        HVAC_FUSION_DOMAIN, "comfort_boost"
    )
    has_set_room_override = coordinator.hass.services.has_service(
        HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE
    )
    has_clear_room_override = coordinator.hass.services.has_service(
        HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE
    )

    for space_id, meta in space_meta.items():
        coordinator._last_intraday_by_space[space_id] = now_utc
        ai_entry = ai_spaces.get(space_id, {}) if isinstance(ai_spaces, dict) else {}
        explanations[space_id] = str(
            ai_entry.get("intraday_explanation") or "No change needed."
        )

        before_remaining = meta["current_butler_remaining"]
        after_remaining = before_remaining
        blocks_changed = False
        used_fallback = False
        guardrail_notes: list[str] = []

        # 1. Apply schedule_updates if proposed and not edit-locked
        raw_updates = ai_entry.get("schedule_updates")
        post_write_today: list[ScheduleBlock] = meta["existing_butler_today"]
        write_ok = True
        if raw_updates and not meta["is_locked"]:
            res = validate_and_clamp_blocks(
                raw_updates,
                meta["baseline_remaining"],
                now_min,
                1440,
                guardrails,
                outdoor_temp_f=outdoor_temp,
                supported_hvac_modes=meta["modes"],
                reference_blocks=meta["reference_today"],
            )
            after_remaining = res.blocks
            used_fallback = bool(res.used_fallback)
            if res.warnings:
                guardrail_notes.extend(res.warnings)
            if res.fallback_reason:
                guardrail_notes.append(f"Fallback: {res.fallback_reason}")
            if used_fallback:
                any_guardrail_fallback = True
            blocks_changed = after_remaining != before_remaining
            butler_schedule_eid = coordinator.butler_schedules.get(space_id)
            merged_today_result: list[ScheduleBlock] = merge_intraday_blocks(
                meta["existing_butler_today"], res.blocks, split_min=now_min
            )
            if butler_schedule_eid:
                tomorrow_day = DAYS_OF_WEEK[(now_local.weekday() + 1) % 7]
                async with coordinator._schedule_write_lock:
                    if coordinator._unloaded:
                        return not ai_failed
                    fresh_week = await read_schedule_fn(
                        coordinator.hass, butler_schedule_eid
                    )
                    fresh_today = (
                        fresh_week.get(current_day) or meta["existing_butler_today"]
                    )
                    merged_today_result = merge_intraday_blocks(
                        fresh_today, res.blocks, split_min=now_min
                    )
                    # Preserve tomorrow if already populated (e.g. after 21:00)
                    tomorrow_existing = fresh_week.get(tomorrow_day) or meta[
                        "existing_butler_week"
                    ].get(tomorrow_day, [])
                    week_payload = build_butler_week_payload(
                        tonight_day=current_day,
                        tonight_blocks=merged_today_result,
                        tomorrow_day=tomorrow_day if tomorrow_existing else None,
                        tomorrow_blocks=tomorrow_existing
                        if tomorrow_existing
                        else None,
                    )
                    wrote = await write_schedule_fn(
                        coordinator.hass,
                        butler_schedule_eid,
                        f"{meta['name']} Butler",
                        week_payload,
                    )
                    write_ok = wrote is not False
            if not write_ok:
                blocks_changed = False
                any_write_failed = True
                after_remaining = before_remaining
                guardrail_notes.append("Schedule write failed; blocks not applied.")
            else:
                post_write_today = merged_today_result
            if blocks_changed:
                spaces_changed += 1

        # 2. Progressive enhancement: dispatch hvac_fusion levers only if space is on "Butler"
        # Invariant: routine intraday checks & heuristic fallbacks NEVER implicitly cancel overrides.
        boost = validate_comfort_boost(ai_entry.get("comfort_boost"))
        boost_applied = False
        if (
            not coordinator._unloaded
            and boost
            and has_comfort_boost
            and meta["preset"] == BUTLER_PRESET_NAME
        ):
            boost_applied = True
            await coordinator.hass.services.async_call(
                HVAC_FUSION_DOMAIN,
                "comfort_boost",
                {ATTR_ENTITY_ID: meta["climate_eid"], **boost},
                blocking=False,
            )

        room_override_records: list[dict[str, Any]] = []
        any_room_override_applied = False
        raw_room_ovs = ai_entry.get("room_overrides")
        if (
            isinstance(raw_room_ovs, list)
            and not ai_failed
            and meta["room_overrides_available"]
        ):
            for raw_ov in raw_room_ovs:
                validated_ov = validate_room_override_action(
                    raw_ov,
                    valid_room_ids=meta["valid_room_ids"],
                    standby_room_ids=meta["standby_room_ids"],
                )
                if validated_ov is None:
                    continue
                verb = validated_ov["action"]
                applied_ov = False
                if not coordinator._unloaded and meta["preset"] == BUTLER_PRESET_NAME:
                    if verb == RoomOverrideAction.SET.value and has_set_room_override:
                        payload_data = {
                            ATTR_ENTITY_ID: meta["climate_eid"],
                            **{k: v for k, v in validated_ov.items() if k != "action"},
                        }
                        await coordinator.hass.services.async_call(
                            HVAC_FUSION_DOMAIN,
                            HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE,
                            payload_data,
                            blocking=True,
                        )
                        applied_ov = True
                    elif (
                        verb == RoomOverrideAction.CLEAR.value
                        and has_clear_room_override
                    ):
                        await coordinator.hass.services.async_call(
                            HVAC_FUSION_DOMAIN,
                            HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE,
                            {
                                ATTR_ENTITY_ID: meta["climate_eid"],
                                "override_id": validated_ov["override_id"],
                            },
                            blocking=True,
                        )
                        applied_ov = True
                if applied_ov:
                    any_room_override_applied = True
                room_override_records.append({**validated_ov, "applied": applied_ov})

        if (boost_applied or any_room_override_applied) and not blocks_changed:
            spaces_changed += 1

        if coordinator._unloaded:
            return not ai_failed

        # 3. Install ephemeral watch (or arm retry lease on AI outage) & update anti-spam fingerprint
        post_ai_utc = get_utc_now()
        watch_res = _install_or_retry_watch(
            coordinator,
            space_id=space_id,
            ai_failed=ai_failed,
            raw_watch=ai_entry.get("watch"),
            next_boundary_utc=None,
            now_utc=post_ai_utc,
        )
        if not ai_failed and not meta["is_locked"] and (not raw_updates or write_ok):
            prev_fp = coordinator._last_ai_fingerprint_by_space.get(space_id)
            prev_planned_scheds = (
                dict(prev_fp.get("planned_schedules") or {})
                if isinstance(prev_fp, dict)
                else {}
            )
            prev_planned_cals = (
                dict(prev_fp.get("planned_calendars") or {})
                if isinstance(prev_fp, dict)
                else {}
            )
            space_cals = [
                ev
                for ev in intraday_calendar_events
                if not ev.get("spaces") or space_id in ev.get("spaces", {})
            ]
            fresh_alarm = coordinator._get_current_alarm_state()
            new_fp = coordinator._build_space_fingerprint(
                space_id=space_id,
                current_day=current_day,
                unsliced_today_blocks=post_write_today,
                alarm_state=fresh_alarm
                if fresh_alarm is not None
                else current_alarm_state,
                calendar_events=space_cals,
                indoor_temp=meta.get("curr_temp"),
                outdoor_temp=outdoor_temp,
                now_utc=post_ai_utc,
                indoor_temp_degraded=bool(meta.get("temp_degraded", False)),
            )
            # Preserve tomorrow's nightly planned schedule/calendar across post-21:00 intraday runs
            next_day = DAYS_OF_WEEK[(DAYS_OF_WEEK.index(current_day) + 1) % 7]
            if next_day in prev_planned_scheds:
                new_fp["planned_schedules"][next_day] = prev_planned_scheds[next_day]
            if next_day in prev_planned_cals:
                new_fp["planned_calendars"][next_day] = prev_planned_cals[next_day]
            coordinator._last_ai_fingerprint_by_space[space_id] = new_fp

        active_watch = coordinator.watch_manager.get_space_watch(space_id)
        journal_spaces[space_id] = {
            "name": meta["name"],
            "changed": bool(
                blocks_changed or boost_applied or any_room_override_applied
            ),
            "summary": explanations[space_id],
            "fallback": bool(used_fallback),
            "locked": bool(meta["is_locked"]),
            "comfort_boost": ({**boost, "applied": boost_applied} if boost else None),
            **(
                {"room_overrides": room_override_records}
                if room_override_records
                else {}
            ),
            "guardrail_notes": guardrail_notes,
            **(
                {"watch_warnings": list(watch_res.warnings)}
                if watch_res is not None and watch_res.warnings
                else {}
            ),
            **({"watch": active_watch.to_dict()} if active_watch is not None else {}),
            "before_blocks": {current_day: [b.to_ha_dict() for b in before_remaining]},
            "after_blocks": {current_day: [b.to_ha_dict() for b in after_remaining]},
        }

    if coordinator._unloaded:
        return not ai_failed

    trigger_label = str(trigger_event.get("type", "event")).replace("_", " ")
    if ai_failed:
        coordinator.intraday_headline = (
            f"Heuristic fallback: {spaces_changed} of {len(space_meta)} spaces revised ({trigger_label})"
            if spaces_changed
            else f"Heuristic fallback: no schedule changes ({trigger_label})"
        )
    else:
        coordinator.intraday_headline = (
            f"{spaces_changed} of {len(space_meta)} spaces revised ({trigger_label})"
            if spaces_changed
            else f"No schedule changes ({trigger_label})"
        )
    coordinator.space_intraday_explanations = explanations
    coordinator.intraday_explanation = " | ".join(
        f"{space_meta[s]['name']}: {txt}" for s, txt in explanations.items()
    )
    coordinator.last_trigger = trigger_event
    coordinator.last_intraday_run = now_local.isoformat()
    coordinator.status = _resolve_run_status(
        any_write_failed=any_write_failed,
        ai_failed=ai_failed,
        any_guardrail_fallback=any_guardrail_fallback,
    )
    await coordinator.journal.async_append(
        {
            "timestamp": now_local.isoformat(),
            "kind": JournalKind.INTRADAY.value,
            "status": coordinator.status,
            "heuristic": bool(ai_failed),
            "trigger": journal_trigger,
            "target_days": [current_day],
            "weather_snapshot": weather_summary,
            "headline": coordinator.intraday_headline,
            "error": coordinator.last_error if ai_failed else None,
            "spaces": journal_spaces,
            "raw_response": ai_json,
        }
    )
    if not coordinator._unloaded:
        if not ai_failed:
            await coordinator.telemetry.async_record_run(
                intraday_telemetry_ctx,
                section_chars=intraday_section_chars,
                changed=spaces_changed > 0,
                matches_plan_spaces=matches_plan_count,
                total_spaces=len(space_meta),
                now_utc=get_utc_now(),
            )
        coordinator.reschedule_calendar_boundary()
    coordinator._notify_entities()
    return True
