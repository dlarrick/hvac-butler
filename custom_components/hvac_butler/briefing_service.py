"""Call Butler conversational briefing, calendar deletion, and external calendar triage."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .coordinator import HvacButlerCoordinator

from .const import (
    CONF_ALARM_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_PRESENCE_SENSORS,
    CONF_UNOCCUPIED_SCHEDULE,
    DAYS_OF_WEEK,
    EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_URGENT_HOURS,
    MODE_OCCUPIED,
    NIGHTLY_PLAN_HOUR,
    AlmanacActor,
    BriefingEntityCategory,
    BriefingMode,
    BriefingSessionStatus,
    CalendarBoundaryPhase,
    ChatRole,
    ExternalEventState,
    NotebookScope,
    TelemetryContext,
    TriageDecision,
    TriggerType,
)
from .external_calendars import async_fetch_external_events, mark_recurring_events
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
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build fresh space summaries and uniform live entity inventory for Call Butler."""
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

    for space_conf in coordinator.spaces:
        climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
        if not climate_eid:
            continue
        space_id, space_name = derive_space_fn(coordinator.hass, climate_eid)
        curr_temp, preset, modes, _is_locked = coordinator._get_climate_info(
            climate_eid
        )
        temp_degraded, temp_range = coordinator._get_climate_temp_quality(climate_eid)
        space_info: dict[str, Any] = {
            "space_id": space_id,
            "name": space_name,
            "default_mode": space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
            "has_unoccupied_schedule": bool(space_conf.get(CONF_UNOCCUPIED_SCHEDULE)),
            "supported_hvac_modes": modes,
            "current_temp": curr_temp,
            "active_preset": preset,
        }
        if temp_degraded:
            space_info["temp_sensor_degraded"] = True
            if temp_range is not None:
                space_info["temp_confidence_range"] = temp_range
        spaces_info.append(space_info)
        _append_entity(climate_eid, BriefingEntityCategory.CLIMATE, space_id)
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
    plan_period_start = coordinator._get_plan_period_start(now_local)
    end_of_today = (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    tomorrow_end = end_of_today + timedelta(days=1)
    before_today_cal = coordinator._calendar_snapshot(plan_period_start, end_of_today)
    before_tomorrow_cal = coordinator._calendar_snapshot(end_of_today, tomorrow_end)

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

    after_today_cal = coordinator._calendar_snapshot(plan_period_start, end_of_today)
    after_tomorrow_cal = coordinator._calendar_snapshot(end_of_today, tomorrow_end)
    today_changed = before_today_cal != after_today_cal
    tomorrow_changed = before_tomorrow_cal != after_tomorrow_cal
    if today_changed or (now_local.hour >= NIGHTLY_PLAN_HOUR and tomorrow_changed):
        trigger = build_calendar_or_note_trigger(
            before_today_cal=before_today_cal,
            after_today_cal=after_today_cal,
            before_tomorrow_cal=before_tomorrow_cal,
            after_tomorrow_cal=after_tomorrow_cal,
            affected_notes=[],
        )
        coordinator._spawn_task(
            coordinator.async_replan_and_reconcile(trigger_event=trigger)
        )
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
    spaces_info, entities = coordinator._build_briefing_inventory()

    plan_period_start = coordinator._get_plan_period_start(now_local)
    upcoming = [
        ev.to_prompt_dict()
        for ev in coordinator.calendar_store.get_upcoming_events(
            plan_period_start, days=31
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
        "spaces": spaces_info,
        "entities": entities,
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
    ctx_tok = ACTIVE_TELEMETRY_CONTEXT.set(telemetry_ctx)
    try:
        parsed = await coordinator._async_call_ai_task(
            "hvac_butler_briefing",
            prompt,
            validator=lambda res: coordinator._validate_briefing_emission(
                res, valid_space_ids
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
    question_resolutions = parsed.get("question_resolutions")
    if not isinstance(question_resolutions, list):
        question_resolutions = []
    await coordinator.telemetry.async_record_run(
        telemetry_ctx,
        section_chars=section_chars,
        changed=bool(
            actions or note_actions or almanac_actions or question_resolutions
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
        "question_resolutions": question_resolutions,
    }


async def async_commit_briefing(
    coordinator: HvacButlerCoordinator,
    messages: list[dict[str, str]],
    proposed_actions: list[dict[str, Any]] | None = None,
    proposed_note_actions: list[dict[str, Any]] | None = None,
    proposed_question_resolutions: list[dict[str, Any]] | None = None,
    proposed_almanac_actions: list[dict[str, Any]] | None = None,
    *,
    user_name: str | None = None,
    session_id: str | None = None,
    mode: BriefingMode = BriefingMode.GENERAL,
    derive_space_fn: Callable[[HomeAssistant, str], tuple[str, str]],
    now_local_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Finalize and commit calendar, standing notebook, Almanac & question resolution actions."""
    actions = list(proposed_actions or [])
    note_actions = list(proposed_note_actions or [])
    q_resolutions = list(proposed_question_resolutions or [])
    almanac_actions = list(proposed_almanac_actions or [])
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
        q_resolutions = list(final_res.get("question_resolutions") or [])
        summary_reply = str(final_res.get("reply") or "")

    valid_space_ids = {
        derive_space_fn(coordinator.hass, str(sc[CONF_CLIMATE_ENTITY]))[0]
        for sc in coordinator.spaces
        if sc.get(CONF_CLIMATE_ENTITY)
    }
    now_local = (now_local_fn or dt_util.now)()
    plan_period_start = coordinator._get_plan_period_start(now_local)
    end_of_today = (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    tomorrow_end = end_of_today + timedelta(days=1)
    before_today_cal = coordinator._calendar_snapshot(plan_period_start, end_of_today)
    before_tomorrow_cal = coordinator._calendar_snapshot(end_of_today, tomorrow_end)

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
                        await coordinator.calendar_store._async_save()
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

    # Immediate re-plan + intraday reconciliation if standing house/space notes
    # changed, or if any calendar occurrence changed since yesterday's 21:00 plan
    # (or tomorrow at/after 21:00).
    triggered_reeval = False
    standing_notes_changed = any(
        n.scope != NotebookScope.PLAYBOOK for n in affected_notes
    )
    after_today_cal = coordinator._calendar_snapshot(plan_period_start, end_of_today)
    after_tomorrow_cal = coordinator._calendar_snapshot(end_of_today, tomorrow_end)
    today_calendar_changed = before_today_cal != after_today_cal
    tomorrow_calendar_changed = before_tomorrow_cal != after_tomorrow_cal
    affects_today = standing_notes_changed or today_calendar_changed
    affects_tomorrow = standing_notes_changed or tomorrow_calendar_changed
    if affects_today or (now_local.hour >= NIGHTLY_PLAN_HOUR and affects_tomorrow):
        triggered_reeval = True
        trigger = build_calendar_or_note_trigger(
            before_today_cal=before_today_cal,
            after_today_cal=after_today_cal,
            before_tomorrow_cal=before_tomorrow_cal,
            after_tomorrow_cal=after_tomorrow_cal,
            affected_notes=affected_notes,
        )
        coordinator._spawn_task(
            coordinator.async_replan_and_reconcile(trigger_event=trigger)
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
                "question_resolutions": q_resolutions,
            },
            "committed": {
                "calendar": counts,
                "notes": note_counts,
                "almanac": almanac_counts,
                "questions_resolved": resolved_questions,
                "triggered_reeval": triggered_reeval,
            },
            "affected_events": [ev.to_prompt_dict() for ev in affected],
            "affected_notes": [n.to_prompt_dict() for n in affected_notes],
            "affected_almanac": [e.to_index_dict() for e in affected_almanac],
        }
    )
    _LOGGER.info(
        "Call Butler commit by %s: calendar +%d/~%d/-%d, notes +%d/~%d/-%d, almanac +%d/~%d/-%d, questions_resolved=%d, triggered_reeval=%s",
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
        resolved_questions,
        triggered_reeval,
    )

    return {
        "committed": counts,
        "notes_committed": note_counts,
        "almanac_committed": almanac_counts,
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
    notif_id = "hvac_butler_questions"
    urgent = coordinator.external_calendars.get_urgent_questions(
        (now_local_fn or dt_util.now)(), hours=EXTERNAL_CALENDAR_URGENT_HOURS
    )
    if not urgent:
        if coordinator.hass.services.has_service("persistent_notification", "dismiss"):
            await coordinator.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": notif_id},
                blocking=False,
            )
        return

    if not coordinator.hass.services.has_service("persistent_notification", "create"):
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

    await coordinator.hass.services.async_call(
        "persistent_notification",
        "create",
        {
            "notification_id": notif_id,
            "title": f"HVAC Butler: {len(urgent)} Calendar Question{'s' if len(urgent) != 1 else ''}",
            "message": body,
        },
        blocking=False,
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
        window_start = now_local
        if days <= 2:
            window_end = (now_local + timedelta(days=2)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            fetch_end = window_end
        else:
            window_end = now_local + timedelta(days=days)
            fetch_end = now_local + timedelta(
                days=max(days, EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS)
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

        plan_period_start = coordinator._get_plan_period_start(now_local)
        end_of_today = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        tomorrow_end = end_of_today + timedelta(days=1)
        before_today_cal = coordinator._calendar_snapshot(
            plan_period_start, end_of_today
        )
        before_tomorrow_cal = coordinator._calendar_snapshot(end_of_today, tomorrow_end)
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

            spaces_info, _entities = coordinator._build_briefing_inventory()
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

        after_today_cal = coordinator._calendar_snapshot(
            plan_period_start, end_of_today
        )
        after_tomorrow_cal = coordinator._calendar_snapshot(end_of_today, tomorrow_end)
        today_cal_changed = before_today_cal != after_today_cal
        tomorrow_cal_changed = before_tomorrow_cal != after_tomorrow_cal
        if (
            today_cal_changed
            or bool(today_affected_summaries)
            or (now_local.hour >= NIGHTLY_PLAN_HOUR and tomorrow_cal_changed)
        ):
            trigger = build_calendar_or_note_trigger(
                before_today_cal=before_today_cal,
                after_today_cal=after_today_cal,
                before_tomorrow_cal=before_tomorrow_cal,
                after_tomorrow_cal=after_tomorrow_cal,
                affected_notes=[],
            )
            coordinator._spawn_task(
                coordinator.async_replan_and_reconcile(trigger_event=trigger)
            )

        return stats
