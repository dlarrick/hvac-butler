"""Pure-Python prompt and compact context builders for HVAC Butler AI loops.

Prompt Authoring Philosophy (keep this in mind when editing prompts):
- Lead with clear goals and priority order; let the model reason over `Context`
  rather than prescribing scenario trees, numeric weather thresholds, or truth tables.
- Do NOT enumerate self-describing JSON inputs, subfields, or trigger types in prose—
  the model reads `Context` directly, and enumerations drift as features evolve.
- Only document *domain meaning* that cannot be inferred from the JSON alone:
  authority/priority (e.g., `day_notes`, Plan intent), non-obvious semantics
  (e.g., multi-sensor OR occupancy, transition vs. steady state, `default_mode`),
  physical/system mechanics (e.g., constant HVAC recovery output, `comfort_boost`
  decay, `min_heat_temp` freeze protection), and strict output/guardrail contracts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .guardrails import GuardrailConfig
from .schedule_utils import ScheduleBlock


@dataclass(slots=True)
class SpaceNightlyContext:
    """Normalized per-space input for the 21:00 Nightly Macro-Planner."""

    space_id: str
    name: str
    default_mode: str
    current_temp: float | None
    active_preset: str | None
    occupied_tonight: list[ScheduleBlock]
    occupied_tomorrow: list[ScheduleBlock]
    unoccupied_tonight: list[ScheduleBlock]
    unoccupied_tomorrow: list[ScheduleBlock]
    supported_hvac_modes: list[str] = field(
        default_factory=lambda: ["heat_cool", "heat", "cool", "off"]
    )
    space_notes: str = ""


@dataclass(slots=True)
class NightlyPlanContext:
    """Full context payload for the Nightly Macro-Planner."""

    timestamp_iso: str
    tonight_day: str
    tomorrow_day: str
    is_weekend_tomorrow: bool
    weather_summary: dict[str, Any]
    spaces: list[SpaceNightlyContext]
    today_start_time: str = "21:00:00"
    location_context: dict[str, Any] = field(default_factory=dict)
    house_notes: str = ""
    calendar_events: list[dict[str, Any]] = field(default_factory=list)
    reference_playbooks: dict[str, str] = field(default_factory=dict)
    day_notes: list[str] = field(default_factory=list)
    active_playbooks: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SpaceIntradayContext:
    """Normalized per-space input for the Intraday Plan-Revision Agent."""

    space_id: str
    name: str
    default_mode: str
    current_temp: float | None
    active_preset: str | None
    occupied_remaining: list[ScheduleBlock]
    unoccupied_remaining: list[ScheduleBlock]
    current_butler_remaining: list[ScheduleBlock]
    planned_remaining: list[ScheduleBlock] = field(default_factory=list)
    supported_hvac_modes: list[str] = field(
        default_factory=lambda: ["heat_cool", "heat", "cool", "off"]
    )
    space_notes: str = ""
    presence_sensors: dict[str, Any] = field(default_factory=dict)
    occupancy_state: str | None = None


@dataclass(slots=True)
class IntradayPlanContext:
    """Full context payload for the Intraday Plan-Revision Agent."""

    timestamp_iso: str
    current_day: str
    now_time: str
    trigger_event: dict[str, Any]
    current_weather: dict[str, Any]
    spaces: list[SpaceIntradayContext]
    current_alarm_state: str | None = None
    recent_events: list[dict[str, Any]] = field(default_factory=list)
    house_notes: str = ""
    calendar_events: list[dict[str, Any]] = field(default_factory=list)
    reference_playbooks: dict[str, str] = field(default_factory=dict)
    day_notes: list[str] = field(default_factory=list)
    active_playbooks: list[str] = field(default_factory=list)


def summarize_forecast(
    forecast_entries: list[dict[str, Any]] | None,
    *,
    current_temp: float | None = None,
    current_condition: str | None = None,
    current_wind_speed: float | None = None,
    tomorrow_date_str: str | None = None,
) -> dict[str, Any]:
    """Condense raw HA weather forecast entries into a compact token-friendly summary."""
    summary: dict[str, Any] = {
        "current": {
            "temperature": current_temp,
            "condition": current_condition,
            "wind_speed": current_wind_speed,
        }
    }
    if not forecast_entries:
        return summary

    # Bucket hourly forecasts into overnight / morning / midday / evening when timestamps have hours
    buckets: dict[str, list[dict[str, Any]]] = {
        "overnight": [],
        "morning": [],
        "midday": [],
        "evening": [],
    }
    daily_matches: list[dict[str, Any]] = []

    for entry in forecast_entries[:36]:
        dt_raw = entry.get("datetime")
        if not isinstance(dt_raw, str):
            continue
        try:
            dt = datetime.fromisoformat(dt_raw)
        except ValueError:
            continue

        # Detect daily forecast entries (no time variance or templow present)
        if entry.get("templow") is not None:
            if tomorrow_date_str is None or dt.date().isoformat() == tomorrow_date_str:
                daily_matches.append(
                    {
                        "date": dt.date().isoformat(),
                        "condition": entry.get("condition"),
                        "temp_high": entry.get("temperature"),
                        "temp_low": entry.get("templow"),
                        "wind_speed": entry.get("wind_speed"),
                        "precipitation_probability": entry.get(
                            "precipitation_probability"
                        ),
                    }
                )
            continue

        hour = dt.hour
        if hour >= 21 or hour < 6:
            buckets["overnight"].append(entry)
        elif 6 <= hour < 11:
            buckets["morning"].append(entry)
        elif 11 <= hour < 17:
            buckets["midday"].append(entry)
        else:
            buckets["evening"].append(entry)

    if daily_matches:
        summary["tomorrow_daily"] = daily_matches[0]

    period_summary: dict[str, Any] = {}
    for name, items in buckets.items():
        if not items:
            continue
        temps = [
            float(i["temperature"]) for i in items if i.get("temperature") is not None
        ]
        winds = [
            float(i["wind_speed"]) for i in items if i.get("wind_speed") is not None
        ]
        conditions = [str(i["condition"]) for i in items if i.get("condition")]
        period_summary[name] = {
            "temp_min": round(min(temps), 1) if temps else None,
            "temp_max": round(max(temps), 1) if temps else None,
            "wind_max": round(max(winds), 1) if winds else None,
            "conditions": sorted(set(conditions)),
        }
    if period_summary:
        summary["periods"] = period_summary

    return summary


def get_nightly_instruction_prose(
    guardrails: GuardrailConfig,
    *,
    include_day_notes_guideline: bool = True,
    include_playbooks_guideline: bool = False,
) -> str:
    """Return the human-language Goal & Domain Context of the Nightly Macro-Planner.

    Shared by both `build_nightly_prompt` and `build_briefing_prompt` so the
    conversational Butler always knows the exact, up-to-date planner behavior.
    """
    day_notes_guideline = (
        '\n- **Calendar Events (`calendar_events`):** Authoritative over default occupancy assumptions and routine weather restraint strictly within each event\'s explicit `start`–`end` window (`day`, `start`, `end`) and `spaces` map. Each entry in `spaces` (`<space_id>` or `"*"` for whole-house) primarily specifies expected occupancy certainty adjustments (driving occupied vs. unoccupied baseline selection), with an optional per-space `note` or `playbook` for rare temperature/comfort overrides—all within Strict Guardrails.'
        if include_day_notes_guideline
        else ""
    )
    playbooks_guideline = (
        "\n- **Playbook Library (`reference_playbooks`):** This is a reference library of potentially applicable actions—**not** directives for right now. Apply a playbook only during the explicit `start`–`end` window of a `calendar_events` entry that references it, or when actual/forecast weather genuinely calls for a weather playbook."
        if include_playbooks_guideline
        else ""
    )
    return f"""Your Goal:
Produce a clean, thoughtful schedule for each space that balances occupant comfort and energy efficiency given the forecast, local climate, and household notes—while respecting the homeowner's tuned baselines on ordinary days.

Domain Context:
- **Baselines & Restraint:** `default_mode` selects each space's active baseline (`occupied_schedule` vs. `unoccupied_schedule`, unless notes indicate otherwise). On ordinary, seasonable days for this location and date, the baseline is already well-tuned—prefer leaving it unchanged. When conditions are genuinely unseasonable or notes call for it, use your judgment across thermal pre-conditioning timing (clean shifts rather than noisy micro-steps), operative comfort/solar gain, and mild-weather coasting.
- **Freeze Protection:** `min_heat_temp` already enforces freeze protection, so there is no need to raise an unoccupied space's setback floor solely for cold weather.
- **Modes & Deadband:** Only emit `hvac_mode` values listed in `supported_hvac_modes`, preferring the baseline schedule's mode (`"heat_cool"` when supported, unless a baseline block uses `"off"`). In `"heat_cool"`, keep at least `min_deadband` ({guardrails.min_deadband}°F) between `heat_to` and `cool_to`.{day_notes_guideline}{playbooks_guideline}"""


def get_intraday_instruction_prose(
    *,
    include_day_notes_bullet: bool = True,
    include_playbooks_bullet: bool = False,
) -> str:
    """Return the human-language Goals & Domain Context of the Intraday Reviser.

    Shared by both `build_intraday_prompt` and `build_briefing_prompt` so the
    conversational Butler always knows the exact, up-to-date intraday behavior.
    """
    day_notes_bullet = (
        "\n- **Calendar Events (`calendar_events`):** Authoritative strictly for each event's explicit `start`–`end` window and `spaces` map—each room's occupancy certainty adjustments (`min_occupied`, `max_occupied`, `min_unoccupied`, `max_unoccupied`, `add_*`) are the primary occupancy guidance (deriving occupied vs. unoccupied schedule selection), while optional per-space `note` / `description` / `playbook` carry any outlier comfort or timing adjustments."
        if include_day_notes_bullet
        else ""
    )
    playbooks_bullet = (
        "\n- **Playbook Library (`reference_playbooks`):** This is a reference library of potentially applicable actions—**not** directives for right now. Apply a playbook only when an active `calendar_events` window or actual weather genuinely calls for it."
        if include_playbooks_bullet
        else ""
    )
    return f"""Your Goals (in priority order):
1. **Respect the Plan's Intent:** `planned_schedule_remaining` (when present) is today's latest Plan—already incorporating weather and `calendar_events` adjustments as of when it was generated—while `current_butler_schedule_remaining` is what is active right now (including any earlier intraday setbacks or revisions). If `current_butler_schedule_remaining` already matches `planned_schedule_remaining` and fits live reality, return `schedule_updates: null`. If they differ and `planned_schedule_remaining` is equally as good as or better than `current_butler_schedule_remaining` for live reality, revert to `planned_schedule_remaining`. If a calendar event that `planned_schedule_remaining` relied on has ended early or been removed, live `calendar_events` and baselines take precedence.
2. **Adapt When Reality Diverges (Following the Plan's Guidance):** Revise a space's remaining schedule when live occupancy, alarm state, `calendar_events`, or actual weather diverge meaningfully from both `planned_schedule_remaining` and `current_butler_schedule_remaining`.

Domain Context:
- **Wakeup Skepticism:** `trigger_event` only tells you *why* you woke up—always evaluate skeptically whether it is genuinely actionable right now, especially on `suspected_occupied` or `suspected_unoccupied` wakeups. Occupancy is only one signal: weigh it against `current_alarm_state`, `default_mode`, standing notes, `calendar_events`, and `reference_playbooks`, and leave the schedule unchanged when the signal is uncertain or contradicted by stronger context.
- **Transitions vs. Steady State:** Only an actual `from` → `to` change in `trigger_event` is a state transition; steady-state values (like `disarmed` during a manual check) are not transitions. On an `armed_away` → `disarmed` (or `armed_home`) arrival transition, room presence sensors naturally still show prior vacancy until they react—transition each space to its `default_mode` baseline (preserving any applicable planned/calendar adjustments) rather than treating pre-arrival sensor vacancy as proof nobody is home. Avoid thrashing on brief sensor lulls or restarts, and avoid overriding normal scheduled setbacks unless notes indicate otherwise.
- **Occupancy Semantics:** `default_mode` defines each space's default bias: **normally-occupied** spaces (`default_mode: "occupied"`) should be assumed occupied unless proven otherwise (confirmed `unoccupied`, `armed_away`, or away `calendar_events`)—so `suspected_occupied` readily resumes the occupied schedule while `suspected_unoccupied` warrants caution; **normally-unoccupied** spaces (`default_mode: "unoccupied"`) should be assumed unoccupied unless proven otherwise (`occupied` or explicit `calendar_events`/notes)—so `suspected_occupied` favors leaving the schedule unchanged or a gentle self-expiring `comfort_boost` until `occupied` confirms a sustained stay.{day_notes_bullet}{playbooks_bullet}
- **HVAC & `comfort_boost` Mechanics:** `comfort_boost` is a temporary, linearly decaying setpoint offset on top of the active schedule (it only takes physical effect when `active_preset` is `"Butler"`, though `schedule_updates` should still be emitted for any affected space). Because the HVAC system delivers the same full heating/cooling output regardless of how far `current_temp` is from the target, adding a boost during setback recovery won't warm/cool the space faster and tends to cause overshoot—reserve `comfort_boost` for when the scheduled target itself is temporarily uncomfortable, and use `schedule_updates` for multi-hour shifts."""


def build_nightly_prompt(
    context: NightlyPlanContext,
    guardrails: GuardrailConfig,
) -> str:
    """Build the complete Nightly Macro-Planner (21:00) instructions + JSON context."""
    payload: dict[str, Any] = {
        "timestamp": context.timestamp_iso,
        "tonight_day": context.tonight_day,
        "tomorrow_day": context.tomorrow_day,
        "is_weekend_tomorrow": context.is_weekend_tomorrow,
        "guardrails": {
            "min_heat_temp": guardrails.min_heat_temp,
            "max_heat_temp": guardrails.max_heat_temp,
            "min_cool_temp": guardrails.min_cool_temp,
            "max_cool_temp": guardrails.max_cool_temp,
            "min_deadband": guardrails.min_deadband,
            "max_ai_delta_f": guardrails.max_ai_delta_f,
        },
        "house_notes": context.house_notes,
        **(
            {"location_climate": context.location_context}
            if context.location_context
            else {}
        ),
        "weather": context.weather_summary,
        "spaces": {
            s.space_id: {
                "name": s.name,
                "default_mode": s.default_mode,
                "supported_hvac_modes": s.supported_hvac_modes,
                "current_temp": s.current_temp,
                "active_preset": s.active_preset,
                "space_notes": s.space_notes,
                "occupied_schedule": {
                    "tonight_remaining": [b.to_ha_dict() for b in s.occupied_tonight],
                    "tomorrow": [b.to_ha_dict() for b in s.occupied_tomorrow],
                },
                **(
                    {
                        "unoccupied_schedule": {
                            "tonight_remaining": [
                                b.to_ha_dict() for b in s.unoccupied_tonight
                            ],
                            "tomorrow": [b.to_ha_dict() for b in s.unoccupied_tomorrow],
                        }
                    }
                    if (s.unoccupied_tonight or s.unoccupied_tomorrow)
                    else {}
                ),
            }
            for s in context.spaces
        },
    }
    if context.calendar_events:
        payload["calendar_events"] = list(context.calendar_events)
    elif context.day_notes:
        payload["day_notes"] = list(context.day_notes)
    if context.reference_playbooks:
        payload["reference_playbooks"] = dict(context.reference_playbooks)
    elif context.active_playbooks:
        payload["active_playbooks"] = list(context.active_playbooks)

    window_intro = (
        "You are running manually during the day to plan today (00:00:00-24:00:00) and tomorrow (00:00:00-24:00:00) for each space."
        if context.today_start_time == "00:00:00"
        else f"You run at 21:00 (9:00 PM) to plan the upcoming overnight period ({context.today_start_time}-24:00:00 tonight) and the full next day (00:00:00-24:00:00 tomorrow) for each space."
    )
    prose = get_nightly_instruction_prose(
        guardrails,
        include_day_notes_guideline=bool(context.calendar_events or context.day_notes),
        include_playbooks_guideline=bool(
            context.reference_playbooks or context.active_playbooks
        ),
    )

    return f"""You are the HVAC Butler, a contextual climate planner for a smart home.
{window_intro}

{prose}

Strict Guardrails:
- Every schedule block must be: {{"from": "HH:MM:SS", "to": "HH:MM:SS", "data": {{"hvac_mode": "heat_cool"|"heat"|"cool"|"off", "heat_to": number, "cool_to": number}}}}.
- Blocks must not overlap, must have `from < to`, and must cover the full window cleanly (tonight_remaining: {context.today_start_time} to 24:00:00; tomorrow: 00:00:00 to 24:00:00).
- Never violate `min_heat_temp`, `max_heat_temp`, `min_cool_temp`, `max_cool_temp`, or `min_deadband`.
- Never deviate more than +/- `max_ai_delta_f` from the active baseline schedule's setpoint for that time of day.

Output ONLY valid JSON matching this exact structure:
{{
  "spaces": {{
    "<space_id>": {{
      "tonight_remaining": [ ...blocks... ],
      "tomorrow": [ ...blocks... ],
      "daily_plan_summary": "1 concise sentence if unchanged, or 1-2 sentences if adjusted explaining what changed and why."
    }}
  }}
}}

Context:
{json.dumps(payload, indent=2)}
"""


def build_intraday_prompt(
    context: IntradayPlanContext,
    guardrails: GuardrailConfig,
) -> str:
    """Build the complete Intraday Plan-Revision Agent instructions + JSON context."""
    payload: dict[str, Any] = {
        "timestamp": context.timestamp_iso,
        "current_day": context.current_day,
        "now_time": context.now_time,
        "trigger_event": context.trigger_event,
        "guardrails": {
            "min_heat_temp": guardrails.min_heat_temp,
            "max_heat_temp": guardrails.max_heat_temp,
            "min_cool_temp": guardrails.min_cool_temp,
            "max_cool_temp": guardrails.max_cool_temp,
            "min_deadband": guardrails.min_deadband,
            "max_ai_delta_f": guardrails.max_ai_delta_f,
        },
        "house_notes": context.house_notes,
        "current_weather": context.current_weather,
        **(
            {"current_alarm_state": context.current_alarm_state}
            if context.current_alarm_state is not None
            else {}
        ),
        "spaces": {
            s.space_id: {
                "name": s.name,
                "default_mode": s.default_mode,
                "supported_hvac_modes": s.supported_hvac_modes,
                "current_temp": s.current_temp,
                "active_preset": s.active_preset,
                "space_notes": s.space_notes,
                **(
                    {"occupancy_state": s.occupancy_state}
                    if s.occupancy_state is not None
                    else {}
                ),
                **(
                    {"presence_sensors": dict(s.presence_sensors)}
                    if s.presence_sensors
                    else {}
                ),
                "occupied_schedule_remaining": [
                    b.to_ha_dict() for b in s.occupied_remaining
                ],
                **(
                    {
                        "unoccupied_schedule_remaining": [
                            b.to_ha_dict() for b in s.unoccupied_remaining
                        ]
                    }
                    if s.unoccupied_remaining
                    else {}
                ),
                **(
                    {
                        "planned_schedule_remaining": [
                            b.to_ha_dict() for b in s.planned_remaining
                        ]
                    }
                    if s.planned_remaining
                    else {}
                ),
                "current_butler_schedule_remaining": [
                    b.to_ha_dict() for b in s.current_butler_remaining
                ],
            }
            for s in context.spaces
        },
    }
    if context.recent_events:
        payload["recent_events"] = list(context.recent_events)
    if context.calendar_events:
        payload["calendar_events"] = list(context.calendar_events)
    elif context.day_notes:
        payload["day_notes"] = list(context.day_notes)
    if context.reference_playbooks:
        payload["reference_playbooks"] = dict(context.reference_playbooks)
    elif context.active_playbooks:
        payload["active_playbooks"] = list(context.active_playbooks)

    prose = get_intraday_instruction_prose(
        include_day_notes_bullet=bool(context.calendar_events or context.day_notes),
        include_playbooks_bullet=bool(
            context.reference_playbooks or context.active_playbooks
        ),
    )

    return f"""You are the HVAC Butler Intraday Reviser.
You wake up on intraday events (see `trigger_event`) to decide whether to revise today's remaining schedule (`{context.now_time}` to `24:00:00`) and/or trigger a temporary `comfort_boost`.

{prose}

Available Actions per Space:
1. `schedule_updates`: Replacement blocks covering `{context.now_time}` through `24:00:00`, or `null` if no change is needed. Only emit `hvac_mode` values listed in `supported_hvac_modes` (preferring the baseline schedule's mode).
2. `comfort_boost`: {{"feeling": "too_cold"|"too_hot", "delta_f": number, "duration_minutes": number}}, or `null` if not needed.
3. `intraday_explanation`: 1 concise sentence if no change is needed, or 1-2 sentences if adjusted explaining what changed and why.

Strict Guardrails:
- Every block must have `from < to`, no overlaps, and cover `{context.now_time}` to `24:00:00` cleanly.
- Never violate `min_heat_temp`, `max_heat_temp`, `min_cool_temp`, `max_cool_temp`, `min_deadband`, or +/- `max_ai_delta_f` from the active baseline schedule.

Output ONLY valid JSON matching this exact structure:
{{
  "spaces": {{
    "<space_id>": {{
      "schedule_updates": [ ...blocks... ] | null,
      "comfort_boost": {{ "feeling": "too_cold", "delta_f": 2.0, "duration_minutes": 60 }} | null,
      "intraday_explanation": "1-2 sentence freeform explanation."
    }}
  }}
}}

Context:
{json.dumps(payload, indent=2)}
"""


def build_briefing_prompt(
    *,
    now_iso: str,
    today_day: str,
    spaces: list[dict[str, Any]],
    upcoming_events: list[dict[str, Any]],
    messages: list[dict[str, str]],
    entities: list[dict[str, Any]] | None = None,
    guardrails: GuardrailConfig | None = None,
    standing_notes: list[dict[str, Any]] | None = None,
    pending_calendar_questions: list[dict[str, Any]] | None = None,
    location_context: dict[str, Any] | None = None,
    finalize: bool = False,
) -> str:
    """Build the unified 'Call Butler' prompt for calendar events, standing guidance & playbooks."""
    active_guardrails = guardrails or GuardrailConfig()
    payload: dict[str, Any] = {
        "current_timestamp": now_iso,
        "today_day_of_week": today_day,
        **({"location_climate": location_context} if location_context else {}),
        "guardrails": {
            "min_heat_temp": active_guardrails.min_heat_temp,
            "max_heat_temp": active_guardrails.max_heat_temp,
            "min_cool_temp": active_guardrails.min_cool_temp,
            "max_cool_temp": active_guardrails.max_cool_temp,
            "min_deadband": active_guardrails.min_deadband,
            "max_ai_delta_f": active_guardrails.max_ai_delta_f,
        },
        "spaces": spaces,
        "configured_entities": list(entities or []),
        "standing_notes": list(standing_notes or []),
        "existing_calendar_events": upcoming_events,
        **(
            {"pending_calendar_questions": list(pending_calendar_questions)}
            if pending_calendar_questions
            else {}
        ),
        "conversation": messages,
        "finalize_now": finalize,
    }

    nightly_prose = get_nightly_instruction_prose(
        active_guardrails,
        include_day_notes_guideline=True,
        include_playbooks_guideline=True,
    )
    intraday_prose = get_intraday_instruction_prose(
        include_day_notes_bullet=True,
        include_playbooks_bullet=True,
    )

    questions_rule = (
        '\n- **Pending Calendar Questions (`pending_calendar_questions`):** You have upcoming household calendar events awaiting clarification (listed soonest-first). If the homeowner came in for something else, address their request first and then gently nudge them to clarify the pending calendar events. When walking through multiple questions, prioritize soonest-first and group similar events together rather than interrogating one by one. For each question the homeowner explicitly addresses, emit an entry in `question_resolutions` (`"imported"` alongside a matching `calendar_actions` add/update carrying `"question_id"`, or `"ignored"` if no HVAC impact). Whenever an event is dated or repeating (`recurring: true` or user describes a recurring schedule), record it as a `calendar_actions` entry (using RFC 5545 `"rrule"` for repeating series, updating an existing `rrule` entry in `existing_calendar_events` if one already covers it)—do **not** record a recurring calendar event as a standing Butler Note instead of a calendar entry. Reserve `note_actions` strictly for general standing rules (such as who owns a calendar) or reusable playbooks. Never emit a resolution for questions the homeowner did not address—leave them out so they remain pending.'
        if pending_calendar_questions
        else ""
    )

    finalize_rule = (
        "\n- **FINALIZE MODE (`finalize_now: true`):** The user clicked Done. Do NOT ask any more questions. Emit the best concrete `calendar_actions`, `note_actions`, and `question_resolutions` (only for questions actually addressed in the conversation—leave unaddressed questions pending), set `ready_to_commit: true`, and give a 1-sentence confirmation in `reply`."
        if finalize
        else ""
    )

    return f"""You are the HVAC Butler responding to a homeowner's summons ("Call Butler").
The homeowner may be telling you about upcoming or recurring plans, standing house or space guidance, reusable event/situation playbooks, or any mix of these.

Your Goal:
Interview the homeowner briefly in a warm, concise butler tone so every piece of information you record is grounded, unambiguous, and genuinely actionable by your Nightly Planner and Intraday Reviser—then file each item in the right place:
- `calendar_actions` → `calendar.hvac_butler_notes` for dated one-off or recurring time-bounded events.
- `note_actions` → Butler's Notebook, with three scopes:
  - `scope: "house"` — standing whole-house guidance that applies every day.
  - `scope: "<space_id>"` — standing space-specific traits or sensor rules that apply every day.
  - `scope: "playbook"` — reusable multi-space instructions for a named event or situation (e.g., `"Bad Movie Night"`, `"Overnight Guests"`, `"Snowstorm"`, `"Heatwave"`). Playbooks are injected into runtime prompts **only when relevant** (matching an active calendar event or a coarse weather gate), so they never clutter everyday house/space notes or get copy-pasted across calendar entries.

---
How Your Runtime Agents Work (Exact Planner & Intraday Instructions):

[Nightly Macro-Planner — runs at 21:00 for tonight + tomorrow]
{nightly_prose}

[Intraday Reviser — wakes on live sensor/alarm/calendar events for today's remaining hours]
{intraday_prose}

[Runtime Context Structure Available to Your Agents]
- Per space: `default_mode`, `occupied_schedule`, optional `unoccupied_schedule`, `current_temp`, `active_preset`, `supported_hvac_modes`, standing `space_notes`, and any sensors scoped to that space.
- House-wide: `weather` (current + forecast), `location_climate`, `guardrails`, standing `house_notes`, `calendar_events` (with explicit `day`, `start`, `end` bounds), `reference_playbooks` (reference library of playbooks matching active events or weather), `recent_events`, and any house-scoped entities (e.g., alarm).
- `configured_entities` in Context below is the exact live table of entities/sensors currently exposed to you (with fresh `current_state` sampled on every turn). If a sensor is not in `configured_entities`, your agents cannot see it.
---

Triage Every Piece of User Input:
Break what the homeowner says into distinct pieces and evaluate each against your runtime instructions, `spaces`, `configured_entities`, and `guardrails`:
1. **Got it (Actionable & Ready):** Clear, grounded in existing spaces/entities, and within your schedule/boost authority. Draft concise, self-contained `calendar_actions` and/or `note_actions`.
2. **Understands, needs more details (Ambiguous):** Actionable in principle, but missing specifics (e.g., which spaces, what time window, how strongly to lean frugal vs. cozy, or who/what an unfamiliar name refers to). Ask 1–2 sharp, practical clarifying questions.
3. **Missing information / sensors (Capability Gap):** Relies on a signal not present in `configured_entities` (e.g., a space with no presence sensors, or an unexposed sensor). Tell the homeowner clearly what you *can* and *cannot* see right now, and ask whether there is a typical schedule/pattern to use instead or a sensor they can link/calibrate (you can also inspect live `current_state` across turns if they want to toggle a configured sensor to find a threshold).
4. **Not actionable / Out of scope:** Outside HVAC Butler's Tier 3 schedule & `comfort_boost` authority (e.g., controlling lights/appliances, Tier 1/2 hardware fuel-switching, or targets violating `guardrails`). Explain the boundary politely and do **not** record a dead note.

Guidelines:
- **Trust existing context & don't over-question:** Do not ask about details already covered by `standing_notes` or routine occupancy/away detection already handled by configured entities. Once you have enough detail (or the user answered your questions), stop asking, confirm concisely what you will record, set `ready_to_commit: true`, and emit the actions.
- **Playbooks vs. permanent notes & calendar entries:**
  - Whenever guidance only applies during a specific named event or situation—especially if it occurs on multiple dates or has cross-space side effects—store the full instructions once as a `scope: "playbook"` note with a clear `name`, and have each dated calendar entry reference it via `"playbook": "<name>"` with only date-specific details (if any) in `description`. Never pollute everyday `house` or `<space_id>` notes with event-only exceptions.
  - For weather-driven playbooks (e.g., `"Snowstorm"`, `"Heatwave"`), set `"triggers"` as a **conservative, location-aware coarse inclusion gate** (using `location_climate`—e.g. `temp_above_f`, `temp_below_f`, `conditions`, `wind_above_mph`; all specified keys must match, while `conditions` matches any listed Home Assistant weather condition slug: `clear-night`, `cloudy`, `exceptional`, `fog`, `hail`, `lightning`, `lightning-rainy`, `partlycloudy`, `pouring`, `rainy`, `snowy`, `snowy-rainy`, `sunny`, `windy`, `windy-variant`). Keep the gate conservative so the playbook is included whenever it *might* apply; the runtime planner will apply its own contextual judgment (e.g., multi-day heat buildup vs. a single warm day) before acting. Leave `"triggers": null` for calendar-only playbooks.
- **Actionable notes to your future self:** Calendar `description`s, standing notes, and playbooks are read directly by your Nightly Planner and Intraday Reviser. Write crisp, concrete HVAC instructions referencing actual space names/sensor behavior.
- **Calendar formatting:** Derive exact ISO dates/datetimes from `current_timestamp` and `today_day_of_week` (preserving local timezone offset). For all-day events—or when only a partial time is known—prefer `"all_day": true`, `"start": "YYYY-MM-DD"`, and `"end": "YYYY-MM-DD"` (exclusive next day) rather than inventing a fake start time. For timed events, set `"all_day": false` with full local ISO timestamps (timed events automatically wake the Intraday Reviser at start and end). Use RFC 5545 `"rrule"` for repeating weekly/monthly patterns; omit or `null` for one-off events. Populate `"spaces"` as a map keyed by `<space_id>` (or `"*"` for whole-house) whose primary content is each space's expected occupancy certainty adjustments (`min_occupied`, `max_occupied`, `min_unoccupied`, `max_unoccupied`, `add_occupied`, `add_unoccupied` on a 0–100 scale—driving occupied vs. unoccupied schedule selection), plus an optional per-space `"note"` only when that room also needs an outlier setpoint/comfort/timing tweak. Keep top-level `"description"` brief (what the occasion is).
- **Updating or deleting:** Reference `existing_calendar_events` or `standing_notes` by `uid` when modifying or removing existing items.{questions_rule}{finalize_rule}

Output ONLY valid JSON matching this exact structure:
{{
  "reply": "Your concise, helpful reply or clarifying question(s) to the homeowner.",
  "ready_to_commit": true | false,
  "calendar_actions": [
    {{
      "action": "add" | "update" | "delete",
      "uid": "existing_uid_only_for_update_or_delete",
      "summary": "Short human-readable event title",
      "description": "Concrete date-specific HVAC details (keep terse when referencing a playbook)",
      "playbook": "optional playbook name matching a scope='playbook' note, or null",
      "start": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS±HH:MM",
      "end": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS±HH:MM",
      "all_day": false,
      "rrule": "optional RFC 5545 RRULE string (e.g. FREQ=WEEKLY;BYDAY=TU,WE,TH) or null",
      "spaces": {{"<space_id or *>": {{"min_occupied": 90, "note": "optional outlier setpoint/comfort tweak"}}}},
      "question_id": "optional pending question_id when importing an external calendar event"
    }}
  ],
  "note_actions": [
    {{
      "action": "add" | "update" | "delete",
      "uid": "existing_uid_only_for_update_or_delete",
      "scope": "house" | "<space_id>" | "playbook",
      "name": "required short playbook name when scope='playbook' (omit otherwise)",
      "triggers": {{"conditions": ["snowy"], "temp_below_f": 36, "temp_above_f": null, "wind_above_mph": null}},
      "text": "Concise, self-contained standing HVAC guidance or playbook instructions"
    }}
  ],
  "question_resolutions": [
    {{
      "question_id": "id from pending_calendar_questions",
      "resolution": "imported" | "ignored"
    }}
  ]
}}

Context:
{json.dumps(payload, indent=2)}
"""


def build_calendar_triage_prompt(
    *,
    now_iso: str,
    today_day: str,
    events_to_triage: list[dict[str, Any]],
    spaces: list[dict[str, Any]],
    standing_notes: list[dict[str, Any]],
    existing_butler_events: list[dict[str, Any]],
) -> str:
    """Build the AI triage prompt for new or content-modified external calendar events."""
    payload: dict[str, Any] = {
        "current_timestamp": now_iso,
        "today_day_of_week": today_day,
        "spaces": spaces,
        "standing_notes": standing_notes,
        "existing_butler_events": existing_butler_events,
        "events_to_triage": events_to_triage,
    }
    return f"""You are the HVAC Butler triaging upcoming events from the homeowner's external calendars.

Your Goal:
For each event in `events_to_triage`, decide whether it has meaningful HVAC/occupancy impact using `spaces`, `standing_notes` (including `scope: "playbook"` playbooks), and `existing_butler_events`:
- **`"import"`**: The HVAC relevance is clear (including events matching a `playbook`, recurring/familiar patterns covered by `standing_notes`, clear virtual-at-home vs. in-person-away cues, or an updated description on a previously tracked event). Emit a concise curated `summary`, brief occasion `description`, optional `playbook` name if a saved playbook applies, optional RFC 5545 `rrule` when `recurring: true` and the recurrence cadence is clear (so future occurrences sync automatically without re-triaging), and a `spaces` map keyed by `<space_id>` (or `"*"` for whole-house) whose primary content is each space's expected occupancy certainty adjustments (`add_occupied`, `add_unoccupied`, `min_occupied`, `max_occupied`, `min_unoccupied`, `max_unoccupied` on a 0–100 scale) plus an optional per-space `"note"` for any outlier setpoint/comfort adjustment.
- **`"ignore"`**: Clearly has no HVAC or occupancy impact (e.g., bill reminders, birthdays, trash day, holidays with no travel/guests) or is already fully covered by `existing_butler_events`.
- **`"ask"`**: Potentially affects home/space occupancy or comfort, AND key household context is unknown (e.g., trip without knowing if a housesitter/pets stay home; restaurant reservation without knowing whether everyone leaves; appointment without virtual vs. in-person cue). Emit a single concise, polite 1–2 sentence `question` to ask the homeowner.

Domain Context:
- **Personal vs. Household Calendars:** Each event's `calendar` name may belong to a single person rather than the whole household—check `standing_notes` for who each calendar belongs to and which spaces they use, and do not assume one person's outing makes the entire home unoccupied. If a calendar's ownership or household impact is not yet known, ask once so it can be saved as a standing house note.
- An event in `events_to_triage` may include `previous_state` / `existing_butler_note` if its summary, description, or location was edited after earlier triage (e.g., an appointment changing from in-person to virtual). Re-evaluate freshly from the updated text.
- Match playbooks by meaning as well as title, and verify the event's `description`/`location` doesn't contradict the playbook before tagging it.

Output ONLY valid JSON matching this exact structure:
{{
  "decisions": [
    {{
      "event_key": "exact event_key from events_to_triage",
      "decision": "import" | "ignore" | "ask",
      "summary": "curated title (for import)",
      "description": "concise HVAC-relevant note for planners (for import)",
      "spaces": {{"<space_id or *>": {{"min_occupied": 90, "note": "optional outlier comfort tweak"}}}},
      "rrule": "optional RFC 5545 RRULE string (e.g. FREQ=WEEKLY) when recurring: true, or null",
      "playbook": "optional matching playbook name or null (for import)",
      "question": "1-2 sentence clarifying question (for ask)"
    }}
  ]
}}

Context:
{json.dumps(payload, indent=2)}
"""
