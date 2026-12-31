"""Call Butler conversational briefing, calendar deletion, and external calendar triage."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .coordinator import HvacButlerCoordinator

from .const import (
    BUTLER_PRESET_NAME,
    CONF_ALARM_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_PRESENCE_SENSORS,
    CONF_UNOCCUPIED_SCHEDULE,
    DAYS_OF_WEEK,
    EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_URGENT_HOURS,
    HVAC_FUSION_DOMAIN,
    HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE,
    HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE,
    MODE_OCCUPIED,
    NIGHTLY_PLAN_HOUR,
    QUESTIONS_CALENDAR_WINDOW_DAYS,
    QUESTIONS_NOTIFICATION_ID,
    AlmanacActor,
    BriefingEntityCategory,
    BriefingMode,
    BriefingSessionStatus,
    ButlerStatus,
    CalendarBoundaryPhase,
    ChatRole,
    ComfortBoostFeeling,
    ExternalEventState,
    JournalKind,
    NotebookScope,
    RoomOverrideAction,
    TelemetryContext,
    TriageDecision,
    TriggerType,
)
from .external_calendars import async_fetch_external_events, mark_recurring_events
from .guardrails import validate_comfort_boost, validate_room_override_action
from .prompts import (
    build_briefing_context_payload,
    build_briefing_prompt,
    build_calendar_triage_prompt,
)
from .telemetry import ACTIVE_TELEMETRY_CONTEXT, measure_prompt_sections

_LOGGER = logging.getLogger(__name__)


def build_briefing_inventory(
    coordinator: HvacButlerCoordinator,
    *,
    derive_space_fn: Callable[[HomeAssistant, str], tuple[str, str]],
    include_presence_sensors: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build fresh space summaries and core live entity inventory for Call Butler.

    By default omits per-space presence sensors from `configured_entities` since Call
    Butler has read-only HA lookup tools (`search__search`, `homeassistant__render_template`)
    to inspect any sensor on demand.
    """
    spaces_info: list[dict[str, Any]] = []
    entities: list[dict[str, Any]] = []

    def _append_entity(
        entity_id: str, category: BriefingEntityCategory, scope: str
    ) -> None:
        st = coordinator.hass.states.get(entity_id)
        attrs = st.attributes if st is not None else {}
        entry: dict[str, Any] = {
            "entity_id": entity_id,
            "name": str(attrs.get("friendly_name") or entity_id),
            "category": category.value,
            "scope": scope,
            "current_state": str(st.state) if st is not None else STATE_UNAVAILABLE,
        }
        if attrs.get("device_class"):
            entry["device_class"] = str(attrs["device_class"])
        unit = attrs.get("unit_of_measurement") or attrs.get("temperature_unit")
        if unit:
            entry["unit"] = str(unit)
        if (
            category == BriefingEntityCategory.WEATHER
            and attrs.get("temperature") is not None
        ):
            entry["temperature"] = attrs["temperature"]
        elif category == BriefingEntityCategory.CLIMATE:
            if attrs.get("current_temperature") is not None:
                entry["current_temperature"] = attrs["current_temperature"]
            if attrs.get("preset_mode") is not None:
                entry["preset_mode"] = str(attrs["preset_mode"])
            temp_degraded, temp_range = coordinator._get_climate_temp_quality(entity_id)
            if temp_degraded:
                entry["temp_sensor_degraded"] = True
                if temp_range is not None:
                    entry["temp_confidence_range"] = temp_range
        entities.append(entry)

    for weather_eid in coordinator.configured_weather_entities:
        _append_entity(weather_eid, BriefingEntityCategory.WEATHER, NotebookScope.HOUSE)

    alarm_eid = str(coordinator.config.get(CONF_ALARM_ENTITY) or "").strip()
    if alarm_eid:
        _append_entity(alarm_eid, BriefingEntityCategory.ALARM, NotebookScope.HOUSE)

    for cal_eid in coordinator.configured_calendars:
        _append_entity(cal_eid, BriefingEntityCategory.CALENDAR, NotebookScope.HOUSE)

    has_comfort_boost = coordinator.hass.services.has_service(
        HVAC_FUSION_DOMAIN, "comfort_boost"
    )
    has_room_override = coordinator.hass.services.has_service(
        HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE
    )
    for space_conf in coordinator.spaces:
        climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
        if not climate_eid:
            continue
        space_id, space_name = derive_space_fn(coordinator.hass, climate_eid)
        curr_temp, preset, modes, _is_locked = coordinator._get_climate_info(
            climate_eid
        )
        st = coordinator.hass.states.get(climate_eid)
        preset_modes = (
            st.attributes.get("preset_modes") if st is not None else None
        ) or []
        in_shadow_mode = (
            BUTLER_PRESET_NAME in preset_modes and preset != BUTLER_PRESET_NAME
        )
        temp_degraded, temp_range = coordinator._get_climate_temp_quality(climate_eid)
        rooms_ctx, active_overrides_ctx, _valid_r, _standby_r = (
            coordinator._get_climate_room_context(climate_eid)
        )
        space_info: dict[str, Any] = {
            "space_id": space_id,
            "name": space_name,
            "default_mode": space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
            "has_unoccupied_schedule": bool(space_conf.get(CONF_UNOCCUPIED_SCHEDULE)),
            "supported_hvac_modes": modes,
            "current_temp": curr_temp,
            "active_preset": preset,
            "comfort_boost_available": bool(
                has_comfort_boost and preset == BUTLER_PRESET_NAME
            ),
        }
        if rooms_ctx:
            space_info["rooms"] = rooms_ctx
        if active_overrides_ctx:
            space_info["active_room_overrides"] = active_overrides_ctx
        if has_room_override and (rooms_ctx or active_overrides_ctx):
            space_info["room_overrides_available"] = bool(preset == BUTLER_PRESET_NAME)
        if in_shadow_mode:
            space_info["shadow_mode"] = True
        if temp_degraded:
            space_info["temp_sensor_degraded"] = True
            if temp_range is not None:
                space_info["temp_confidence_range"] = temp_range
        spaces_info.append(space_info)
        _append_entity(climate_eid, BriefingEntityCategory.CLIMATE, space_id)
        if include_presence_sensors:
            for sensor_eid in space_conf.get(CONF_PRESENCE_SENSORS) or []:
                s_eid = str(sensor_eid or "").strip()
                if s_eid:
                    _append_entity(s_eid, BriefingEntityCategory.PRESENCE, space_id)

    return spaces_info, entities


def build_calendar_or_note_trigger(
    *,
    before_today_cal: list[dict[str, Any]],
    after_today_cal: list[dict[str, Any]],
    before_tomorrow_cal: list[dict[str, Any]],
    after_tomorrow_cal: list[dict[str, Any]],
    affected_notes: list[Any],
) -> dict[str, Any]:
    """Build a descriptive trigger_event for calendar or standing-note re-evaluation."""
    if before_today_cal != after_today_cal or before_tomorrow_cal != after_tomorrow_cal:
        before_list = (
            before_today_cal
            if before_today_cal != after_today_cal
            else before_tomorrow_cal
        )
        after_list = (
            after_today_cal
            if before_today_cal != after_today_cal
            else after_tomorrow_cal
        )
        before_by_uid = {ev.get("uid"): ev for ev in before_list}
        after_by_uid = {ev.get("uid"): ev for ev in after_list}
        removed = [ev for uid, ev in before_by_uid.items() if uid not in after_by_uid]
        changed_or_added = [
            ev
            for uid, ev in after_by_uid.items()
            if uid not in before_by_uid or before_by_uid[uid] != ev
        ]
        if changed_or_added:
            ev0 = changed_or_added[0]
            return {
                "type": TriggerType.CALENDAR_EVENT.value,
                "phase": CalendarBoundaryPhase.UPDATED.value,
                "summary": str(ev0.get("summary") or "Calendar updated"),
            }
        if removed:
            ev0 = removed[0]
            return {
                "type": TriggerType.CALENDAR_EVENT.value,
                "phase": CalendarBoundaryPhase.DELETED.value,
                "summary": str(ev0.get("summary") or "Calendar event deleted"),
            }
        return {
            "type": TriggerType.CALENDAR_EVENT.value,
            "phase": CalendarBoundaryPhase.UPDATED.value,
            "summary": "Calendar updated",
        }

    standing_affected = [n for n in affected_notes if n.scope != NotebookScope.PLAYBOOK]
    return {
        "type": TriggerType.NOTEBOOK_UPDATED.value,
        "summary": (
            standing_affected[0].text[:80]
            if standing_affected
            else "Standing guidance updated"
        ),
    }


class _CalendarReplanTracker:
    """Capture today/tomorrow calendar snapshots before mutations and trigger replan on diff."""

    def __init__(self, coordinator: HvacButlerCoordinator, now_local: datetime) -> None:
        self._coordinator = coordinator
        self._now_local = now_local
        self.plan_period_start = coordinator._get_plan_period_start(now_local)
        self.end_of_today = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        self.tomorrow_end = self.end_of_today + timedelta(days=1)
        self.before_today = coordinator._calendar_snapshot(
            self.plan_period_start, self.end_of_today
        )
        self.before_tomorrow = coordinator._calendar_snapshot(
            self.end_of_today, self.tomorrow_end
        )

    def maybe_trigger_replan(
        self,
        *,
        affected_notes: list[Any] | None = None,
        force_today: bool = False,
        force_tomorrow: bool = False,
    ) -> bool:
        """Compare post-mutation calendar snapshots and spawn replan+reconcile if impacted."""
        after_today = self._coordinator._calendar_snapshot(
            self.plan_period_start, self.end_of_today
        )
        after_tomorrow = self._coordinator._calendar_snapshot(
            self.end_of_today, self.tomorrow_end
        )
        today_changed = force_today or (self.before_today != after_today)
        tomorrow_changed = force_tomorrow or (self.before_tomorrow != after_tomorrow)
        if not (
            today_changed
            or (self._now_local.hour >= NIGHTLY_PLAN_HOUR and tomorrow_changed)
        ):
            return False

        trigger = build_calendar_or_note_trigger(
            before_today_cal=self.before_today,
            after_today_cal=after_today,
            before_tomorrow_cal=self.before_tomorrow,
            after_tomorrow_cal=after_tomorrow,
            affected_notes=affected_notes or [],
        )
        self._coordinator._spawn_task(
            self._coordinator.async_replan_and_reconcile(trigger_event=trigger)
        )
        return True


async def async_delete_calendar_event(
    coordinator: HvacButlerCoordinator,
    uid: str,
    *,
    recurrence_id: str | None = None,
    recurrence_range: str | None = None,
    now_local_fn: Callable[[], datetime] | None = None,
) -> bool:
    """Delete a Butler calendar event and re-plan+reconcile if it touched the active planning period."""
    now_local = (now_local_fn or dt_util.now)()
    replan = _CalendarReplanTracker(coordinator, now_local)

    deleted = await coordinator.calendar_store.async_delete_event(
        uid,
        recurrence_id=recurrence_id,
        recurrence_range=recurrence_range,
    )
    if not deleted:
        return False

    await coordinator.async_sync_advisor_checkin_notification(
        now_utc=dt_util.as_utc(now_local)
    )
    coordinator.reschedule_calendar_boundary()
    coordinator._notify_entities()
    replan.maybe_trigger_replan()
    return True


async def async_brief_butler(
    coordinator: HvacButlerCoordinator,
    messages: list[dict[str, str]],
    *,
    finalize: bool = False,
    user_name: str | None = None,
    session_id: str | None = None,
    mode: BriefingMode = BriefingMode.GENERAL,
    now_local_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Run one conversational briefing turn via ai_task.generate_data."""
    now_local = (now_local_fn or dt_util.now)()
    today_day = DAYS_OF_WEEK[now_local.weekday()]
    is_questions_mode = mode == BriefingMode.QUESTIONS
    spaces_info, entities = coordinator._build_briefing_inventory()
    prompt_spaces = (
        [{"space_id": s["space_id"], "name": s["name"]} for s in spaces_info]
        if is_questions_mode
        else spaces_info
    )
    prompt_entities = [] if is_questions_mode else entities

    plan_period_start = coordinator._get_plan_period_start(now_local)
    upcoming_days = QUESTIONS_CALENDAR_WINDOW_DAYS if is_questions_mode else 31
    upcoming = [
        ev.to_prompt_dict()
        for ev in coordinator.calendar_store.get_upcoming_events(
            plan_period_start, days=upcoming_days
        )
    ]
    standing_notes = [n.to_prompt_dict() for n in coordinator.notebook_store.notes]
    pending_questions = [
        rec.to_question_dict()
        for rec in coordinator.external_calendars.get_pending_questions(now_local)
    ]
    almanac_index = (
        coordinator.almanac_store.get_index() if mode == BriefingMode.GENERAL else []
    )
    due_checkins = (
        coordinator.get_due_advisor_checkins_payload(now_utc=dt_util.as_utc(now_local))
        if mode == BriefingMode.GENERAL
        else []
    )
    prompt_kwargs: dict[str, Any] = {
        "now_iso": now_local.isoformat(),
        "today_day": today_day,
        "spaces": prompt_spaces,
        "entities": prompt_entities,
        "guardrails": coordinator.guardrails,
        "standing_notes": standing_notes,
        "upcoming_events": upcoming,
        "pending_calendar_questions": pending_questions,
        "location_context": coordinator._get_location_context(),
        "speaker": user_name,
        "almanac_index": almanac_index,
        "due_advisor_checkins": due_checkins,
        "mode": mode,
        "messages": messages,
        "finalize": finalize,
    }
    briefing_payload = build_briefing_context_payload(**prompt_kwargs)
    prompt = build_briefing_prompt(**prompt_kwargs, prebuilt_payload=briefing_payload)
    section_chars = measure_prompt_sections(prompt, briefing_payload)
    telemetry_ctx = f"call_butler:{mode.value}"

    valid_space_ids = {s["space_id"] for s in spaces_info}
    valid_rooms_by_space: dict[str, set[str]] = {}
    standby_rooms_by_space: dict[str, set[str]] = {}
    for space_conf in coordinator.spaces:
        c_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
        if not c_eid:
            continue
        sp_id = next(
            (
                ent["scope"]
                for ent in entities
                if ent.get("entity_id") == c_eid
                and ent.get("category") == BriefingEntityCategory.CLIMATE.value
            ),
            None,
        )
        if not sp_id:
            continue
        _r_ctx, _ov_ctx, valid_r, standby_r = coordinator._get_climate_room_context(
            c_eid
        )
        valid_rooms_by_space[sp_id] = set(valid_r)
        standby_rooms_by_space[sp_id] = set(standby_r)
    allowed_room_override_spaces = {
        str(sp["space_id"]) for sp in spaces_info if sp.get("room_overrides_available")
    }
    ctx_tok = ACTIVE_TELEMETRY_CONTEXT.set(telemetry_ctx)
    try:
        parsed = await coordinator._async_call_ai_task(
            "hvac_butler_briefing",
            prompt,
            validator=lambda res: coordinator._validate_briefing_emission(
                res,
                valid_space_ids,
                valid_rooms_by_space=valid_rooms_by_space,
                standby_rooms_by_space=standby_rooms_by_space,
                room_override_allowed_space_ids=allowed_room_override_spaces,
            ),
            enable_lookup_tools=True,
            include_history_tool=True,
        )
    finally:
        ACTIVE_TELEMETRY_CONTEXT.reset(ctx_tok)
    reply = str(parsed.get("reply") or "Noted.")
    ready = bool(parsed.get("ready_to_commit", False))
    actions = parsed.get("calendar_actions")
    if not isinstance(actions, list):
        actions = []
    note_actions = parsed.get("note_actions")
    if not isinstance(note_actions, list):
        note_actions = []
    almanac_actions = parsed.get("almanac_actions")
    if not isinstance(almanac_actions, list):
        almanac_actions = []
    comfort_boost_actions = parsed.get("comfort_boost_actions")
    if not isinstance(comfort_boost_actions, list):
        comfort_boost_actions = []
    room_override_actions = parsed.get("room_override_actions")
    if not isinstance(room_override_actions, list):
        room_override_actions = []
    question_resolutions = parsed.get("question_resolutions")
    if not isinstance(question_resolutions, list):
        question_resolutions = []
    await coordinator.telemetry.async_record_run(
        telemetry_ctx,
        section_chars=section_chars,
        changed=bool(
            actions
            or note_actions
            or almanac_actions
            or comfort_boost_actions
            or room_override_actions
            or question_resolutions
        ),
    )
    if not finalize:
        transcript = [
            *messages,
            {"role": ChatRole.ASSISTANT.value, "content": reply},
        ]
        await coordinator.journal.async_record_briefing(
            {
                "session_id": session_id,
                "timestamp": now_local.isoformat(),
                "status": BriefingSessionStatus.OPEN.value,
                "user": user_name,
                "mode": mode.value,
                "messages": transcript,
                "ready_to_commit": ready,
                "proposed": {
                    "calendar_actions": actions,
                    "note_actions": note_actions,
                    "almanac_actions": almanac_actions,
                    "comfort_boost_actions": comfort_boost_actions,
                    "room_override_actions": room_override_actions,
                    "question_resolutions": question_resolutions,
                },
            }
        )
    return {
        "reply": reply,
        "ready_to_commit": ready,
        "calendar_actions": actions,
        "note_actions": note_actions,
        "almanac_actions": almanac_actions,
        "comfort_boost_actions": comfort_boost_actions,
        "room_override_actions": room_override_actions,
        "question_resolutions": question_resolutions,
    }


async def async_commit_briefing(
    coordinator: HvacButlerCoordinator,
    messages: list[dict[str, str]],
    proposed_actions: list[dict[str, Any]] | None = None,
    proposed_note_actions: list[dict[str, Any]] | None = None,
    proposed_question_resolutions: list[dict[str, Any]] | None = None,
    proposed_almanac_actions: list[dict[str, Any]] | None = None,
    proposed_comfort_boost_actions: list[dict[str, Any]] | None = None,
    proposed_room_override_actions: list[dict[str, Any]] | None = None,
    *,
    user_name: str | None = None,
    session_id: str | None = None,
    mode: BriefingMode = BriefingMode.GENERAL,
    derive_space_fn: Callable[[HomeAssistant, str], tuple[str, str]],
    now_local_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Finalize and commit calendar, standing notebook, Almanac, comfort boost, room override & question actions."""
    actions = list(proposed_actions or [])
    note_actions = list(proposed_note_actions or [])
    q_resolutions = list(proposed_question_resolutions or [])
    almanac_actions = list(proposed_almanac_actions or [])
    comfort_boost_actions = list(proposed_comfort_boost_actions or [])
    room_override_actions = list(proposed_room_override_actions or [])
    summary_reply = ""
    finalize_ran = False
    has_user_msg = any(
        str(m.get("role", "")).lower() == ChatRole.USER
        and str(m.get("content", "")).strip()
        for m in messages
    )
    if (
        not actions
        and not note_actions
        and not q_resolutions
        and not almanac_actions
        and not comfort_boost_actions
        and not room_override_actions
        and has_user_msg
    ):
        finalize_ran = True
        final_res = await coordinator.async_brief_butler(
            messages,
            finalize=True,
            user_name=user_name,
            session_id=session_id,
            mode=mode,
        )
        actions = list(final_res.get("calendar_actions") or [])
        note_actions = list(final_res.get("note_actions") or [])
        almanac_actions = list(final_res.get("almanac_actions") or [])
        comfort_boost_actions = list(final_res.get("comfort_boost_actions") or [])
        room_override_actions = list(final_res.get("room_override_actions") or [])
        q_resolutions = list(final_res.get("question_resolutions") or [])
        summary_reply = str(final_res.get("reply") or "")

    space_lookup: dict[str, tuple[str, str]] = {}
    for sc in coordinator.spaces:
        c_eid = str(sc.get(CONF_CLIMATE_ENTITY) or "").strip()
        if not c_eid:
            continue
        sid, sname = derive_space_fn(coordinator.hass, c_eid)
        space_lookup[sid] = (c_eid, sname)
    valid_space_ids = set(space_lookup)
    now_local = (now_local_fn or dt_util.now)()
    replan = _CalendarReplanTracker(coordinator, now_local)

    qid_to_butler_uid: dict[str, str] = {}
    counts, affected = await coordinator.calendar_store.async_apply_actions(
        actions,
        now=now_local,
        valid_space_ids=valid_space_ids,
        question_links=qid_to_butler_uid,
    )
    note_counts, affected_notes = await coordinator.notebook_store.async_apply_actions(
        note_actions, now=now_local, valid_space_ids=valid_space_ids
    )
    (
        almanac_counts,
        affected_almanac,
    ) = await coordinator.almanac_store.async_apply_actions(
        almanac_actions,
        updated_by=AlmanacActor.CALL_BUTLER,
        now_utc=dt_util.as_utc(now_local),
    )

    # Progressive enhancement: dispatch hvac_fusion.comfort_boost only if space is on "Butler"
    boost_counts = {"applied": 0, "skipped": 0}
    affected_boosts: list[dict[str, Any]] = []
    journal_action_spaces: dict[str, dict[str, Any]] = {}
    journal_summary_parts: dict[str, list[str]] = {}
    if comfort_boost_actions:
        has_comfort_boost = coordinator.hass.services.has_service(
            HVAC_FUSION_DOMAIN, "comfort_boost"
        )
        for raw_boost in comfort_boost_actions:
            if not isinstance(raw_boost, dict):
                continue
            sid = str(raw_boost.get("space_id") or "").strip()
            target = space_lookup.get(sid)
            boost = validate_comfort_boost(raw_boost)
            if target is None or boost is None:
                boost_counts["skipped"] += 1
                continue
            climate_eid, space_name = target
            _curr_temp, preset, _modes, _is_locked = coordinator._get_climate_info(
                climate_eid
            )
            if (
                not coordinator._unloaded
                and has_comfort_boost
                and preset == BUTLER_PRESET_NAME
            ):
                await coordinator.hass.services.async_call(
                    HVAC_FUSION_DOMAIN,
                    "comfort_boost",
                    {ATTR_ENTITY_ID: climate_eid, **boost},
                    blocking=False,
                )
                boost_counts["applied"] += 1
                affected_boosts.append(
                    {"space_id": sid, "name": space_name, **boost, "applied": True}
                )
                direction = (
                    "warmer"
                    if boost["feeling"] == ComfortBoostFeeling.TOO_COLD
                    else "cooler"
                )
                part = (
                    f"Call Butler applied {direction} comfort boost "
                    f"({boost['delta_f']:.1f}°F for {boost['duration_minutes']} min)."
                )
                journal_summary_parts.setdefault(sid, []).append(part)
                sp_rec = journal_action_spaces.setdefault(
                    sid,
                    {
                        "name": space_name,
                        "changed": True,
                        "summary": part,
                        "fallback": False,
                        "locked": False,
                        "comfort_boost": None,
                        "guardrail_notes": [],
                    },
                )
                sp_rec["comfort_boost"] = {**boost, "applied": True}
                sp_rec["summary"] = " ".join(journal_summary_parts[sid])
            else:
                boost_counts["skipped"] += 1
                affected_boosts.append(
                    {"space_id": sid, "name": space_name, **boost, "applied": False}
                )

    # Progressive enhancement: dispatch hvac_fusion room overrides only if space is on "Butler"
    override_counts = {"applied": 0, "skipped": 0}
    affected_room_overrides: list[dict[str, Any]] = []
    if room_override_actions:
        has_set_ov = coordinator.hass.services.has_service(
            HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE
        )
        has_clear_ov = coordinator.hass.services.has_service(
            HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE
        )
        for raw_ov in room_override_actions:
            if not isinstance(raw_ov, dict):
                continue
            sid = str(raw_ov.get("space_id") or "").strip()
            target = space_lookup.get(sid)
            if target is None:
                override_counts["skipped"] += 1
                continue
            climate_eid, space_name = target
            _r_ctx, _ov_ctx, valid_r, standby_r = coordinator._get_climate_room_context(
                climate_eid
            )
            validated = validate_room_override_action(
                raw_ov,
                valid_room_ids=valid_r,
                standby_room_ids=standby_r,
            )
            if validated is None:
                override_counts["skipped"] += 1
                continue
            _curr_temp, preset, _modes, _is_locked = coordinator._get_climate_info(
                climate_eid
            )
            verb = validated["action"]
            applied_ov = False
            if not coordinator._unloaded and preset == BUTLER_PRESET_NAME:
                if verb == RoomOverrideAction.SET.value and has_set_ov:
                    await coordinator.hass.services.async_call(
                        HVAC_FUSION_DOMAIN,
                        HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE,
                        {
                            ATTR_ENTITY_ID: climate_eid,
                            **{k: v for k, v in validated.items() if k != "action"},
                        },
                        blocking=True,
                    )
                    applied_ov = True
                elif verb == RoomOverrideAction.CLEAR.value and has_clear_ov:
                    await coordinator.hass.services.async_call(
                        HVAC_FUSION_DOMAIN,
                        HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE,
                        {
                            ATTR_ENTITY_ID: climate_eid,
                            "override_id": validated["override_id"],
                        },
                        blocking=True,
                    )
                    applied_ov = True
            if applied_ov:
                override_counts["applied"] += 1
                affected_room_overrides.append(
                    {"space_id": sid, "name": space_name, **validated, "applied": True}
                )
                label = validated.get("override_id") or ", ".join(
                    validated.get("rooms") or []
                )
                ov_part = (
                    f"Call Butler applied room override ({label}, {validated['duration_minutes']} min)."
                    if verb == RoomOverrideAction.SET.value
                    else f"Call Butler cleared room override ({label})."
                )
                journal_summary_parts.setdefault(sid, []).append(ov_part)
                sp_rec = journal_action_spaces.setdefault(
                    sid,
                    {
                        "name": space_name,
                        "changed": True,
                        "summary": ov_part,
                        "fallback": False,
                        "locked": False,
                        "comfort_boost": None,
                        "guardrail_notes": [],
                    },
                )
                sp_rec.setdefault("room_overrides", []).append(
                    {**validated, "applied": True}
                )
                sp_rec["summary"] = " ".join(journal_summary_parts[sid])
            else:
                override_counts["skipped"] += 1
                affected_room_overrides.append(
                    {"space_id": sid, "name": space_name, **validated, "applied": False}
                )

    if journal_action_spaces:
        acted_names = ", ".join(r["name"] for r in journal_action_spaces.values())
        did_boost = boost_counts["applied"] > 0
        did_override = override_counts["applied"] > 0
        if did_boost and did_override:
            action_noun = "comfort boost & room override"
        elif did_override:
            action_noun = "room override"
        else:
            action_noun = "comfort boost"
        await coordinator.journal.async_append(
            {
                "timestamp": now_local.isoformat(),
                "kind": JournalKind.INTRADAY.value,
                "status": ButlerStatus.OK.value,
                "heuristic": False,
                "trigger": {
                    "type": TriggerType.CALL_BUTLER.value,
                    "label": "Call Butler",
                    "summary": (
                        f"{action_noun.capitalize()} requested by {user_name}"
                        if user_name
                        else f"{action_noun.capitalize()} requested via Call Butler"
                    ),
                },
                "headline": f"Call Butler {action_noun} applied to {acted_names}",
                "spaces": journal_action_spaces,
            }
        )

    # Resolve any external calendar questions addressed in the briefing
    resolved_questions = 0
    if q_resolutions:
        for raw_res in q_resolutions:
            if not isinstance(raw_res, dict):
                continue
            qid = str(raw_res.get("question_id") or "").strip()
            res_str = str(raw_res.get("resolution") or "").strip().lower()
            if not qid or res_str not in (
                ExternalEventState.IMPORTED,
                ExternalEventState.IGNORED,
            ):
                continue
            rec = coordinator.external_calendars.get_by_question_id(qid)
            if rec is None:
                continue
            linked_uid: str | None = None
            if res_str == ExternalEventState.IMPORTED:
                linked_uid = qid_to_butler_uid.get(qid)
                if linked_uid is None and affected:
                    # Fallback match by summary similarity
                    rec_sum = rec.summary.lower()
                    for ev in affected:
                        if (
                            rec_sum in ev.summary.lower()
                            or ev.summary.lower() in rec_sum
                        ):
                            linked_uid = ev.uid
                            break
                if linked_uid:
                    ev_obj = coordinator.calendar_store.get_event(linked_uid)
                    if ev_obj is not None:
                        ev_obj.source_calendar = rec.calendar_entity_id
                        ev_obj.source_event_key = rec.event_key
                        ev_obj.source_summary = rec.summary
                        if rec.source_uid:
                            ev_obj.source_uid = rec.source_uid
                        await coordinator.calendar_store.async_save()
            coordinator.external_calendars.resolve_question(
                qid,
                resolution=(
                    ExternalEventState.IMPORTED
                    if res_str == ExternalEventState.IMPORTED
                    else ExternalEventState.IGNORED
                ),
                butler_event_uid=linked_uid,
                now=now_local,
            )
            resolved_questions += 1

        if resolved_questions:
            await coordinator.external_calendars.async_save()
            await coordinator.async_sync_urgent_notification()

    await coordinator.async_sync_advisor_checkin_notification(
        now_utc=dt_util.as_utc(now_local)
    )
    coordinator.reschedule_calendar_boundary()
    coordinator._notify_entities()

    standing_notes_changed = any(
        n.scope != NotebookScope.PLAYBOOK for n in affected_notes
    )
    triggered_reeval = replan.maybe_trigger_replan(
        affected_notes=affected_notes,
        force_today=standing_notes_changed,
        force_tomorrow=standing_notes_changed,
    )

    await coordinator.journal.async_record_briefing(
        {
            "session_id": session_id,
            "timestamp": now_local.isoformat(),
            "status": BriefingSessionStatus.COMMITTED.value,
            "user": user_name,
            "messages": list(messages),
            "finalize_ran": finalize_ran,
            "summary_reply": summary_reply,
            "proposed": {
                "calendar_actions": actions,
                "note_actions": note_actions,
                "almanac_actions": almanac_actions,
                "comfort_boost_actions": comfort_boost_actions,
                "room_override_actions": room_override_actions,
                "question_resolutions": q_resolutions,
            },
            "committed": {
                "calendar": counts,
                "notes": note_counts,
                "almanac": almanac_counts,
                "comfort_boosts": boost_counts,
                "room_overrides": override_counts,
                "questions_resolved": resolved_questions,
                "triggered_reeval": triggered_reeval,
            },
            "affected_events": [ev.to_prompt_dict() for ev in affected],
            "affected_notes": [n.to_prompt_dict() for n in affected_notes],
            "affected_almanac": [e.to_index_dict() for e in affected_almanac],
            "affected_comfort_boosts": affected_boosts,
            "affected_room_overrides": affected_room_overrides,
        }
    )
    _LOGGER.info(
        "Call Butler commit by %s: calendar +%d/~%d/-%d, notes +%d/~%d/-%d, almanac +%d/~%d/-%d, boosts %d/%d, room_overrides %d/%d, questions_resolved=%d, triggered_reeval=%s",
        user_name or "unknown",
        counts["added"],
        counts["updated"],
        counts["deleted"],
        note_counts["added"],
        note_counts["updated"],
        note_counts["deleted"],
        almanac_counts["added"],
        almanac_counts["updated"],
        almanac_counts["deleted"],
        boost_counts["applied"],
        boost_counts["applied"] + boost_counts["skipped"],
        override_counts["applied"],
        override_counts["applied"] + override_counts["skipped"],
        resolved_questions,
        triggered_reeval,
    )

    return {
        "committed": counts,
        "notes_committed": note_counts,
        "almanac_committed": almanac_counts,
        "comfort_boosts_committed": boost_counts,
        "room_overrides_committed": override_counts,
        "questions_resolved": resolved_questions,
        "summary_reply": summary_reply,
        "triggered_reeval": triggered_reeval,
    }


async def async_sync_urgent_notification(
    coordinator: HvacButlerCoordinator,
    *,
    now_local_fn: Callable[[], datetime] | None = None,
) -> None:
    """Create/update persistent_notification for urgent (<48h) calendar questions, or dismiss when clear."""
    urgent = coordinator.external_calendars.get_urgent_questions(
        (now_local_fn or dt_util.now)(), hours=EXTERNAL_CALENDAR_URGENT_HOURS
    )
    if not urgent:
        await coordinator.async_sync_persistent_notification(QUESTIONS_NOTIFICATION_ID)
        return

    lines = [
        f"- **{rec.summary}** ({rec.start[:16].replace('T', ' ')}): {rec.question}"
        for rec in urgent[:5]
    ]
    if len(urgent) > 5:
        lines.append(f"- *…and {len(urgent) - 5} more upcoming event(s).*")
    body = "\n".join(lines)
    dash_path = coordinator.external_calendars.dashboard_path
    if dash_path:
        sep = "&" if "?" in dash_path else "?"
        body += f"\n\n[Open Calendar Questions]({dash_path}{sep}hvac_butler=questions)"
    else:
        body += "\n\nOpen your HVAC Butler card and select **Calendar Questions**."

    await coordinator.async_sync_persistent_notification(
        QUESTIONS_NOTIFICATION_ID,
        title=f"HVAC Butler: {len(urgent)} Calendar Question{'s' if len(urgent) != 1 else ''}",
        message=body,
    )


async def async_scan_external_calendars(
    coordinator: HvacButlerCoordinator,
    *,
    days: int = 2,
    now_local_fn: Callable[[], datetime] | None = None,
) -> dict[str, int]:
    """Scan configured external calendars, sync time/delete changes, and AI-triage new/edited events."""
    calendars = coordinator.configured_calendars
    stats = {
        "fetched": 0,
        "triaged": 0,
        "imported": 0,
        "ignored": 0,
        "asked": 0,
        "time_updated": 0,
        "deleted": 0,
    }
    if not calendars:
        return stats

    async with coordinator._calendar_scan_lock:
        now_local = (now_local_fn or dt_util.now)()
        now_utc = dt_util.as_utc(now_local)
        window_start = now_local
        if days <= 2:
            window_end = (now_local + timedelta(days=2)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            fetch_end = window_end
        else:
            window_end = dt_util.as_local(now_utc + timedelta(days=days))
            fetch_end = dt_util.as_local(
                now_utc
                + timedelta(days=max(days, EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS))
            )

        lookahead_fetched, succeeded = await async_fetch_external_events(
            coordinator.hass, calendars, window_start, fetch_end
        )
        window_start_utc = dt_util.as_utc(window_start)
        window_end_utc = dt_util.as_utc(window_end)
        fetched = [
            ev
            for ev in lookahead_fetched
            if dt_util.as_utc(ev.end_dt()) > window_start_utc
            and dt_util.as_utc(ev.start_dt()) < window_end_utc
        ]
        mark_recurring_events(
            fetched, lookahead_fetched, coordinator.external_calendars.records
        )
        stats["fetched"] = len(fetched)
        if not succeeded:
            return stats

        existing_butler_uids = {ev.uid for ev in coordinator.calendar_store.events}
        butler_rrule_events = [
            ev for ev in coordinator.calendar_store.events if ev.rrule
        ]
        diff = coordinator.external_calendars.reconcile(
            fetched=fetched,
            succeeded_calendars=succeeded,
            window_start=window_start,
            window_end=window_end,
            existing_butler_uids=existing_butler_uids,
            butler_rrule_events=butler_rrule_events,
        )

        replan = _CalendarReplanTracker(coordinator, now_local)
        end_of_today = replan.end_of_today
        today_affected_summaries: list[str] = []
        butler_calendar_mutated = False

        # 0. Deterministic sync for source-linked recurring (rrule) Butler events
        for b_uid, exdate in diff.rrule_exdates:
            b_ev = coordinator.calendar_store.get_event(b_uid)
            if await coordinator.calendar_store.async_add_exdate(b_uid, exdate):
                stats["deleted"] += 1
                butler_calendar_mutated = True
                if b_ev is not None and exdate == now_local.date().isoformat():
                    today_affected_summaries.append(b_ev.summary)

        for b_uid, exdate, moved_ev in diff.rrule_time_overrides:
            b_ev = coordinator.calendar_store.get_event(b_uid)
            if b_ev is None:
                continue
            await coordinator.calendar_store.async_add_exdate(b_uid, exdate)
            override = await coordinator.calendar_store.async_upsert_external_event(
                existing_uid=None,
                summary=b_ev.summary,
                description=b_ev.description,
                start=moved_ev.start,
                end=moved_ev.end,
                all_day=moved_ev.all_day,
                spaces=dict(b_ev.spaces),
                people=dict(b_ev.people),
                playbook=b_ev.playbook,
                source_calendar=moved_ev.calendar_entity_id,
                source_event_key=moved_ev.event_key,
                now=now_local,
            )
            if override is not None:
                coordinator.external_calendars.upsert_record(
                    moved_ev,
                    state=ExternalEventState.IMPORTED,
                    butler_event_uid=override.uid,
                    now=now_local,
                )
                stats["time_updated"] += 1
                butler_calendar_mutated = True
                if override.expand_occurrences(now_local, end_of_today):
                    today_affected_summaries.append(override.summary)

        # 1. Deterministic time-only sync on tracked imported events (0 AI calls)
        for rec, ev in diff.time_updates:
            if rec.butler_event_uid:
                updated_ev = await coordinator.calendar_store.async_update_event_times(
                    rec.butler_event_uid,
                    start=ev.start,
                    end=ev.end,
                    all_day=ev.all_day,
                    now=now_local,
                )
                if updated_ev is not None:
                    stats["time_updated"] += 1
                    butler_calendar_mutated = True
                    if updated_ev.expand_occurrences(now_local, end_of_today):
                        today_affected_summaries.append(updated_ev.summary)

        # 2. Deterministic cleanup for source-deleted events (0 AI calls)
        for rec in diff.deleted_records:
            if rec.butler_event_uid:
                existing_ev = coordinator.calendar_store.get_event(rec.butler_event_uid)
                overlapped_today = bool(
                    existing_ev
                    and existing_ev.expand_occurrences(now_local, end_of_today)
                )
                if await coordinator.calendar_store.async_delete_event(
                    rec.butler_event_uid
                ):
                    stats["deleted"] += 1
                    butler_calendar_mutated = True
                    if overlapped_today and existing_ev is not None:
                        today_affected_summaries.append(existing_ev.summary)

        # 3. AI triage ONLY for genuinely new or content-modified events
        if diff.needs_triage:
            triage_payload: list[dict[str, Any]] = []
            by_key = {}
            for ev, existing_rec in diff.needs_triage:
                by_key[ev.event_key] = (ev, existing_rec)
                item = ev.to_triage_dict()
                if existing_rec is not None:
                    item["previous_state"] = existing_rec.state
                    if existing_rec.butler_event_uid:
                        b_ev = coordinator.calendar_store.get_event(
                            existing_rec.butler_event_uid
                        )
                        if b_ev is not None:
                            item["existing_butler_note"] = b_ev.to_prompt_dict()
                triage_payload.append(item)

            raw_spaces_info, _entities = coordinator._build_briefing_inventory()
            spaces_info = [
                {
                    "space_id": s["space_id"],
                    "name": s["name"],
                    "default_mode": s.get("default_mode", MODE_OCCUPIED),
                }
                for s in raw_spaces_info
            ]
            standing_notes = [
                n.to_prompt_dict() for n in coordinator.notebook_store.notes
            ]
            existing_butler = [
                ev.to_prompt_dict()
                for ev in coordinator.calendar_store.get_upcoming_events(
                    now_local, days=max(days, 14)
                )
            ]
            prompt = build_calendar_triage_prompt(
                now_iso=now_local.isoformat(),
                today_day=DAYS_OF_WEEK[now_local.weekday()],
                events_to_triage=triage_payload,
                spaces=spaces_info,
                standing_notes=standing_notes,
                existing_butler_events=existing_butler,
            )
            valid_space_ids = {s["space_id"] for s in spaces_info}
            triage_failed = False
            triage_ctx_tok = ACTIVE_TELEMETRY_CONTEXT.set(
                TelemetryContext.CALENDAR_TRIAGE.value
            )
            try:
                parsed = await coordinator._async_call_ai_task(
                    "hvac_butler_calendar_triage",
                    prompt,
                    validator=lambda res: coordinator._validate_triage_emission(
                        res, valid_space_ids
                    ),
                )
            except Exception as err:  # noqa: BLE001 - calendar triage must never crash loop
                triage_failed = True
                _LOGGER.warning("External calendar AI triage failed: %s", err)
                parsed = {}
            finally:
                ACTIVE_TELEMETRY_CONTEXT.reset(triage_ctx_tok)

            decisions = (
                parsed.get("decisions")
                if isinstance(parsed, dict)
                and isinstance(parsed.get("decisions"), list)
                else []
            )
            if not triage_failed:
                await coordinator.telemetry.async_record_run(
                    TelemetryContext.CALENDAR_TRIAGE.value,
                    section_chars=measure_prompt_sections(
                        prompt,
                        {
                            "standing_notes": standing_notes,
                            "existing_calendar_events": existing_butler,
                        },
                    ),
                    changed=any(
                        isinstance(d, dict)
                        and str(d.get("decision") or "").strip().lower()
                        != TriageDecision.IGNORE
                        for d in decisions
                    ),
                )

            for dec in decisions:
                if not isinstance(dec, dict):
                    continue
                key = str(dec.get("event_key") or "").strip()
                if key not in by_key:
                    continue
                ev, existing_rec = by_key[key]
                action = str(dec.get("decision") or "").strip().lower()
                stats["triaged"] += 1

                if action == TriageDecision.IMPORT:
                    curated_summary = str(dec.get("summary") or ev.summary).strip()
                    curated_desc = str(dec.get("description") or "").strip()
                    playbook = dec.get("playbook")
                    raw_rrule = dec.get("rrule")
                    upserted = (
                        await coordinator.calendar_store.async_upsert_external_event(
                            existing_uid=(
                                existing_rec.butler_event_uid if existing_rec else None
                            ),
                            summary=curated_summary,
                            description=curated_desc,
                            start=ev.start,
                            end=ev.end,
                            all_day=ev.all_day,
                            spaces=dec.get("spaces"),
                            people=dec.get("people"),
                            playbook=str(playbook).strip() if playbook else None,
                            rrule=str(raw_rrule).strip() if raw_rrule else None,
                            source_calendar=ev.calendar_entity_id,
                            source_event_key=ev.event_key,
                            source_summary=ev.summary,
                            source_uid=ev.source_uid or None,
                            valid_space_ids=valid_space_ids,
                            now=now_local,
                        )
                    )
                    if upserted is not None:
                        coordinator.external_calendars.upsert_record(
                            ev,
                            state=ExternalEventState.IMPORTED,
                            butler_event_uid=upserted.uid,
                            now=now_local,
                        )
                        stats["imported"] += 1
                        butler_calendar_mutated = True
                        if upserted.expand_occurrences(now_local, end_of_today):
                            today_affected_summaries.append(upserted.summary)
                elif action == TriageDecision.ASK:
                    question = str(dec.get("question") or "").strip()
                    if not question:
                        question = (
                            f"Does '{ev.summary}' affect home occupancy or HVAC needs?"
                        )
                    coordinator.external_calendars.upsert_record(
                        ev,
                        state=ExternalEventState.NEEDS_CLARIFICATION,
                        question=question,
                        now=now_local,
                    )
                    stats["asked"] += 1
                elif action == TriageDecision.IGNORE:
                    if existing_rec and existing_rec.butler_event_uid:
                        old_ev = coordinator.calendar_store.get_event(
                            existing_rec.butler_event_uid
                        )
                        if await coordinator.calendar_store.async_delete_event(
                            existing_rec.butler_event_uid
                        ):
                            butler_calendar_mutated = True
                            if old_ev and old_ev.expand_occurrences(
                                now_local, end_of_today
                            ):
                                today_affected_summaries.append(old_ev.summary)
                    coordinator.external_calendars.upsert_record(
                        ev,
                        state=ExternalEventState.IGNORED,
                        now=now_local,
                    )
                    stats["ignored"] += 1

        dirty = bool(
            diff.user_deleted_keys
            or diff.time_updates
            or diff.deleted_records
            or diff.rrule_exdates
            or diff.rrule_time_overrides
            or diff.records_mutated
            or stats["triaged"]
        )
        if dirty:
            await coordinator.external_calendars.async_save()
            await coordinator.async_sync_urgent_notification()
        if butler_calendar_mutated:
            coordinator.reschedule_calendar_boundary()
        if dirty or butler_calendar_mutated:
            coordinator._notify_entities()

        replan.maybe_trigger_replan(force_today=bool(today_affected_summaries))

        return stats
