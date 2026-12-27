"""Pure-Python AI JSON extraction, emission validators, and fingerprint comparison helpers.

Zero Home Assistant runtime/registry/store coupling — suitable for direct unit
testing and future extraction into a shared pure-Python utilities layer.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from .almanac_store import normalize_almanac_slug
from .const import (
    DAYS_OF_WEEK,
    HA_WEATHER_CONDITIONS,
    TEMP_DRIFT_INDOOR_F,
    TEMP_DRIFT_OUTDOOR_F,
    AlmanacAction,
    ComfortBoostFeeling,
    CrudAction,
    ExternalEventState,
    NotebookScope,
    PersonPresenceStatus,
    TriageDecision,
)
from .schedule_utils import ScheduleBlock
from .watch_engine import validate_watch_emission


def extract_json_object(raw_response: Any) -> dict[str, Any]:
    """Parse structured JSON from an `ai_task.generate_data` response."""
    data = raw_response.get("data") if isinstance(raw_response, dict) else raw_response
    if isinstance(data, dict):
        return data
    if not isinstance(data, str):
        raise TypeError(f"Unexpected AI response type: {type(data).__name__}")

    text = data.strip()
    # Strip optional markdown code fences (```json ... ```)
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1)
    else:
        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            text = text[first_brace : last_brace + 1]

    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise TypeError("AI JSON root must be an object")
    return parsed


def parse_finite_float(val: Any) -> float | None:
    """Parse a finite float, returning None for booleans, None, NaN, inf, or invalid text."""
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def serialize_day_blocks(blocks: list[ScheduleBlock]) -> tuple[Any, ...]:
    """Convert a day's ScheduleBlocks into a hashable fingerprint tuple."""
    return tuple(
        (b.start_min, b.end_min, b.hvac_mode, b.heat_to, b.cool_to) for b in blocks
    )


def serialize_week_schedule(
    week: dict[str, list[ScheduleBlock]],
) -> tuple[Any, ...]:
    """Convert a full 7-day schedule mapping into a hashable fingerprint tuple."""
    return tuple((day, serialize_day_blocks(week.get(day, []))) for day in DAYS_OF_WEEK)


def is_fingerprint_materially_unchanged(
    prev: dict[str, Any] | None, curr: dict[str, Any]
) -> bool:
    """Return True if nothing material changed since the space's last successful AI run."""
    if prev is None:
        return False
    curr_day = curr.get("current_day")
    prev_planned = prev.get("planned_schedules")
    if isinstance(prev_planned, dict) and curr_day in prev_planned:
        expected_sched = prev_planned[curr_day]
    elif prev.get("current_day") == curr_day:
        expected_sched = prev.get("unsliced_schedule")
    else:
        return False
    if curr.get("unsliced_schedule") != expected_sched:
        return False

    for key in ("alarm", "watched"):
        if prev.get(key) != curr.get(key):
            return False

    # Compare space-filtered calendar signatures for curr_day; naturally finished events
    # (curr_cal subset of expected_cal) already fired their end-boundary and do not need a wake.
    prev_planned_cals = prev.get("planned_calendars")
    if isinstance(prev_planned_cals, dict) and curr_day in prev_planned_cals:
        expected_cal = prev_planned_cals[curr_day]
    else:
        expected_cal = prev.get("calendar") or []
    curr_cal = curr.get("calendar") or []
    if any(ev not in expected_cal for ev in curr_cal):
        return False

    prev_deg = bool(prev.get("indoor_temp_degraded", False))
    curr_deg = bool(curr.get("indoor_temp_degraded", False))
    if prev_deg != curr_deg:
        return False

    if not curr_deg:
        prev_err = prev.get("indoor_temp_error")
        curr_err = curr.get("indoor_temp_error")
        if prev_err is not None and curr_err is not None:
            if not (math.isfinite(float(prev_err)) and math.isfinite(float(curr_err))):
                return False
            if abs(float(curr_err) - float(prev_err)) >= TEMP_DRIFT_INDOOR_F:
                return False
        else:
            prev_in, curr_in = prev.get("indoor_temp"), curr.get("indoor_temp")
            if (prev_in is None) != (curr_in is None):
                return False
            if prev_in is not None and curr_in is not None:
                if not (
                    math.isfinite(float(prev_in)) and math.isfinite(float(curr_in))
                ):
                    return False
                if abs(float(curr_in) - float(prev_in)) >= TEMP_DRIFT_INDOOR_F:
                    return False

    prev_out, curr_out = prev.get("outdoor_temp"), curr.get("outdoor_temp")
    if (prev_out is None) != (curr_out is None):
        return False
    if prev_out is not None and curr_out is not None:
        if not (math.isfinite(float(prev_out)) and math.isfinite(float(curr_out))):
            return False
        if abs(float(curr_out) - float(prev_out)) >= TEMP_DRIFT_OUTDOOR_F:
            return False

    return True


def is_tool_unsupported_error(err: Exception) -> bool:
    """Return True if an AI task provider error indicates tool calling is unsupported."""
    if isinstance(err, TypeError):
        return True
    msg = str(err).lower()
    return any(
        phrase in msg
        for phrase in (
            "does not support tools",
            "doesn't support tools",
            "tools are not supported",
            "tool calling is not supported",
            "function calling is not supported",
            "function calling is not enabled",
            "function calling is unsupported",
            "unsupported tool",
        )
    )


def validate_briefing_emission(
    parsed: dict[str, Any], valid_space_ids: set[str]
) -> list[str]:
    """Check deterministic closed-set fields in Call Butler AI output at emission time."""
    errors: list[str] = []
    valid_crud = {a.value for a in CrudAction}
    valid_people = {s.value for s in PersonPresenceStatus}
    valid_weather = set(HA_WEATHER_CONDITIONS)
    valid_resolutions = {
        ExternalEventState.IMPORTED.value,
        ExternalEventState.IGNORED.value,
    }

    for idx, act in enumerate(parsed.get("calendar_actions") or []):
        if not isinstance(act, dict):
            continue
        verb = str(act.get("action") or "").strip().lower()
        if verb and verb not in valid_crud:
            errors.append(
                f"calendar_actions[{idx}].action {verb!r} must be one of {sorted(valid_crud)}"
            )
        raw_spaces = act.get("spaces")
        if valid_space_ids and isinstance(raw_spaces, dict):
            bad_spaces = [
                k
                for k in raw_spaces
                if isinstance(k, str) and k.strip() not in valid_space_ids
            ]
            if bad_spaces:
                errors.append(
                    f"calendar_actions[{idx}].spaces has unknown space_id(s) {bad_spaces} (allowed: {sorted(valid_space_ids)}, or {{}} for whole-house)"
                )
        raw_people = act.get("people")
        if isinstance(raw_people, dict):
            for person, status in raw_people.items():
                st_val = str(status or "").strip().lower()
                if st_val not in valid_people:
                    errors.append(
                        f"calendar_actions[{idx}].people[{person!r}] status {status!r} must be one of {sorted(valid_people)}"
                    )

    for idx, act in enumerate(parsed.get("note_actions") or []):
        if not isinstance(act, dict):
            continue
        verb = str(act.get("action") or "").strip().lower()
        if verb and verb not in valid_crud:
            errors.append(
                f"note_actions[{idx}].action {verb!r} must be one of {sorted(valid_crud)}"
            )
        raw_scope = act.get("scope")
        if raw_scope is not None and str(raw_scope).strip():
            scope_str = str(raw_scope).strip()
            if (
                scope_str.lower() not in (NotebookScope.HOUSE, NotebookScope.PLAYBOOK)
                and valid_space_ids
                and scope_str not in valid_space_ids
            ):
                errors.append(
                    f"note_actions[{idx}].scope {scope_str!r} must be 'house', 'playbook', or one of {sorted(valid_space_ids)}"
                )
        triggers = act.get("triggers")
        if isinstance(triggers, dict) and isinstance(triggers.get("conditions"), list):
            bad_conds = [
                str(c).strip()
                for c in triggers["conditions"]
                if str(c or "").strip().lower() not in valid_weather
            ]
            if bad_conds:
                errors.append(
                    f"note_actions[{idx}].triggers.conditions has invalid HA weather slug(s) {bad_conds} (allowed: {list(HA_WEATHER_CONDITIONS)})"
                )

    for idx, res in enumerate(parsed.get("question_resolutions") or []):
        if not isinstance(res, dict):
            continue
        r_val = str(res.get("resolution") or "").strip().lower()
        if r_val and r_val not in valid_resolutions:
            errors.append(
                f"question_resolutions[{idx}].resolution {r_val!r} must be one of {sorted(valid_resolutions)}"
            )

    valid_almanac_actions = {a.value for a in AlmanacAction}
    for idx, act in enumerate(parsed.get("almanac_actions") or []):
        if not isinstance(act, dict):
            continue
        verb = str(act.get("action") or "").strip().lower()
        if verb not in valid_almanac_actions:
            errors.append(
                f"almanac_actions[{idx}].action {verb!r} must be one of {sorted(valid_almanac_actions)}"
            )
            continue
        slug = act.get("slug")
        if normalize_almanac_slug(slug) is None:
            errors.append(
                f"almanac_actions[{idx}].slug {slug!r} must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
            )
        if verb == AlmanacAction.UPSERT.value:
            if not str(act.get("title") or "").strip():
                errors.append(f"almanac_actions[{idx}].title is required for 'upsert'")
            if not str(act.get("content") or "").strip():
                errors.append(
                    f"almanac_actions[{idx}].content is required for 'upsert'"
                )

    valid_feelings = {f.value for f in ComfortBoostFeeling}
    for idx, act in enumerate(parsed.get("comfort_boost_actions") or []):
        if not isinstance(act, dict):
            continue
        raw_sid = str(act.get("space_id") or "").strip()
        if not raw_sid or (valid_space_ids and raw_sid not in valid_space_ids):
            errors.append(
                f"comfort_boost_actions[{idx}].space_id {raw_sid!r} must be one of {sorted(valid_space_ids)}"
            )
        feeling = str(act.get("feeling") or "").strip().lower()
        if feeling not in valid_feelings:
            errors.append(
                f"comfort_boost_actions[{idx}].feeling {feeling!r} must be one of {sorted(valid_feelings)}"
            )
        if (
            act.get("delta_f") is not None
            and parse_finite_float(act.get("delta_f")) is None
        ):
            errors.append(
                f"comfort_boost_actions[{idx}].delta_f {act.get('delta_f')!r} must be a finite number"
            )
        if (
            act.get("duration_minutes") is not None
            and parse_finite_float(act.get("duration_minutes")) is None
        ):
            errors.append(
                f"comfort_boost_actions[{idx}].duration_minutes {act.get('duration_minutes')!r} must be a finite number"
            )

    return errors


def validate_triage_emission(
    parsed: dict[str, Any], valid_space_ids: set[str]
) -> list[str]:
    """Check deterministic closed-set fields in External Calendar Triage output at emission time."""
    errors: list[str] = []
    valid_decisions = {d.value for d in TriageDecision}
    valid_people = {s.value for s in PersonPresenceStatus}

    for idx, dec in enumerate(parsed.get("decisions") or []):
        if not isinstance(dec, dict):
            continue
        action = str(dec.get("decision") or "").strip().lower()
        if action not in valid_decisions:
            errors.append(
                f"decisions[{idx}].decision {action!r} must be one of {sorted(valid_decisions)}"
            )
            continue
        if action != TriageDecision.IMPORT:
            continue
        raw_spaces = dec.get("spaces")
        if valid_space_ids and isinstance(raw_spaces, dict):
            bad_spaces = [
                k
                for k in raw_spaces
                if isinstance(k, str) and k.strip() not in valid_space_ids
            ]
            if bad_spaces:
                errors.append(
                    f"decisions[{idx}].spaces has unknown space_id(s) {bad_spaces} (allowed: {sorted(valid_space_ids)}, or {{}} for whole-house)"
                )
        raw_people = dec.get("people")
        if isinstance(raw_people, dict):
            for person, status in raw_people.items():
                st_val = str(status or "").strip().lower()
                if st_val not in valid_people:
                    errors.append(
                        f"decisions[{idx}].people[{person!r}] status {status!r} must be one of {sorted(valid_people)}"
                    )

    return errors


def validate_spaces_watches(
    parsed: dict[str, Any],
    space_ids: list[str],
    *,
    reference_utc: datetime | None = None,
    live_utc: datetime | None = None,
    is_known_entity: Callable[[str, str], bool],
    is_known_area: Callable[[str], bool],
    find_satisfied_triggers: Callable[[str, Any, datetime], list[str]] | None = None,
) -> list[str]:
    """Validate AI-emitted per-space `watch` objects (syntax + live satisfaction)."""
    ai_spaces = parsed.get("spaces")
    if not isinstance(ai_spaces, dict):
        return [f"top-level 'spaces' object is required covering {sorted(space_ids)}"]
    ref_utc = reference_utc or datetime.now(UTC)
    check_utc = live_utc if live_utc is not None else ref_utc
    errors: list[str] = []
    for sid in space_ids:
        entry = ai_spaces.get(sid)
        if not isinstance(entry, dict):
            errors.append(f"spaces[{sid!r}] object is required with a valid 'watch'")
            continue
        raw_watch = entry.get("watch")
        syntax_errors = validate_watch_emission(
            raw_watch,
            space_id=sid,
            now_utc=ref_utc,
            known_entities=lambda eid, _sid=sid: is_known_entity(eid, _sid),
            known_areas=is_known_area,
        )
        if syntax_errors:
            errors.extend(syntax_errors)
        elif find_satisfied_triggers is not None:
            errors.extend(find_satisfied_triggers(sid, raw_watch, check_utc))
    return errors
