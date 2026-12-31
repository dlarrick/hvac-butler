"""Pure-Python prompt and compact context builders for HVAC Butler AI loops.

Prompt Authoring Philosophy (keep this in mind when editing prompts):
- Lead with clear goals and priority order; let the model reason over `Context`
  rather than prescribing scenario trees, numeric weather thresholds, or truth tables.
- Do NOT enumerate self-describing JSON inputs, subfields, or trigger types in prose—
  the model reads `Context` directly, and enumerations drift as features evolve.
- Only document *domain meaning* that cannot be inferred from the JSON alone:
  authority/priority (e.g., `calendar_events`, Plan intent), non-obvious semantics
  (e.g., multi-sensor OR occupancy, transition vs. steady state, `default_mode`),
  physical/system mechanics (e.g., constant HVAC recovery output, `comfort_boost`
  decay, `min_heat_temp` freeze protection), and strict output/guardrail contracts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any

from .const import (
    DEFAULT_HVAC_MODES,
    HA_WEATHER_CONDITIONS,
    BriefingMode,
    ForecastPeriod,
)
from .guardrails import GuardrailConfig
from .schedule_utils import ScheduleBlock
from .watch_engine import format_watch_capabilities_prompt


def _compact_json(obj: Any) -> str:
    """Serialize prompt JSON compactly (zero indentation whitespace)."""
    return json.dumps(obj, separators=(",", ":"))


def _degraded_temp_fields(
    temp_sensor_degraded: bool, temp_confidence_range: list[float] | None
) -> dict[str, Any]:
    """Return optional degraded-sensor telemetry fields for prompt payloads."""
    if not temp_sensor_degraded:
        return {}
    out: dict[str, Any] = {"temp_sensor_degraded": True}
    if temp_confidence_range is not None:
        out["temp_confidence_range"] = list(temp_confidence_range)
    return out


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
        default_factory=lambda: list(DEFAULT_HVAC_MODES)
    )
    space_notes: str = ""
    presence_sensors: dict[str, Any] = field(default_factory=dict)
    occupancy_certainty: dict[str, Any] | None = None
    temp_sensor_degraded: bool = False
    temp_confidence_range: list[float] | None = None
    current_butler_remaining: list[ScheduleBlock] = field(default_factory=list)

    def to_prompt_dict(self) -> dict[str, Any]:
        """Serialize per-space nightly context for the Nightly Macro-Planner prompt."""
        out: dict[str, Any] = {
            "name": self.name,
            "default_mode": self.default_mode,
            "supported_hvac_modes": self.supported_hvac_modes,
            "current_temp": self.current_temp,
            **_degraded_temp_fields(
                self.temp_sensor_degraded, self.temp_confidence_range
            ),
            "active_preset": self.active_preset,
            "space_notes": self.space_notes,
        }
        if self.occupancy_certainty is not None:
            out["occupancy_certainty"] = dict(self.occupancy_certainty)
        if self.presence_sensors:
            out["presence_sensors"] = dict(self.presence_sensors)
        if self.current_butler_remaining:
            out["current_butler_schedule_remaining"] = [
                b.to_ha_dict() for b in self.current_butler_remaining
            ]
        out["occupied_schedule"] = {
            "tonight_remaining": [b.to_ha_dict() for b in self.occupied_tonight],
            "tomorrow": [b.to_ha_dict() for b in self.occupied_tomorrow],
        }
        if self.unoccupied_tonight or self.unoccupied_tomorrow:
            out["unoccupied_schedule"] = {
                "tonight_remaining": [b.to_ha_dict() for b in self.unoccupied_tonight],
                "tomorrow": [b.to_ha_dict() for b in self.unoccupied_tomorrow],
            }
        return out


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
    current_alarm_state: str | None = None
    current_alarm: dict[str, Any] | None = None
    curated_calendars: list[str] = field(default_factory=list)
    referenced_entities: dict[str, dict[str, Any]] = field(default_factory=dict)
    trigger_event: dict[str, Any] | None = None
    house_notes: str = ""
    calendar_events: list[dict[str, Any]] = field(default_factory=list)
    recently_ended_events: list[dict[str, Any]] = field(default_factory=list)
    reference_playbooks: dict[str, str] = field(default_factory=dict)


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
        default_factory=lambda: list(DEFAULT_HVAC_MODES)
    )
    space_notes: str = ""
    presence_sensors: dict[str, Any] = field(default_factory=dict)
    occupancy_certainty: dict[str, Any] | None = None
    previous_watch_warnings: list[str] = field(default_factory=list)
    temp_sensor_degraded: bool = False
    temp_confidence_range: list[float] | None = None
    rooms: list[dict[str, Any]] = field(default_factory=list)
    active_room_overrides: list[dict[str, Any]] = field(default_factory=list)
    room_overrides_available: bool = False

    def to_prompt_dict(self) -> tuple[dict[str, Any], bool]:
        """Serialize per-space intraday context; returns `(space_dict, matches_plan)`."""
        plan_matches = bool(
            self.planned_remaining
            and self.planned_remaining == self.current_butler_remaining
        )
        out: dict[str, Any] = {
            "name": self.name,
            "default_mode": self.default_mode,
            "supported_hvac_modes": self.supported_hvac_modes,
            "current_temp": self.current_temp,
            **_degraded_temp_fields(
                self.temp_sensor_degraded, self.temp_confidence_range
            ),
            "active_preset": self.active_preset,
            "space_notes": self.space_notes,
        }
        if self.rooms:
            out["rooms"] = list(self.rooms)
        if self.room_overrides_available:
            out["room_overrides_available"] = True
        if self.active_room_overrides:
            out["active_room_overrides"] = list(self.active_room_overrides)
        if self.occupancy_certainty is not None:
            out["occupancy_certainty"] = dict(self.occupancy_certainty)
        if self.previous_watch_warnings:
            out["previous_watch_warnings"] = list(self.previous_watch_warnings)
        if self.presence_sensors:
            out["presence_sensors"] = dict(self.presence_sensors)
        out["occupied_schedule_remaining"] = [
            b.to_ha_dict() for b in self.occupied_remaining
        ]
        if self.unoccupied_remaining:
            out["unoccupied_schedule_remaining"] = [
                b.to_ha_dict() for b in self.unoccupied_remaining
            ]
        out["current_butler_schedule_remaining"] = [
            b.to_ha_dict() for b in self.current_butler_remaining
        ]
        if plan_matches:
            out["matches_plan"] = True
        elif self.planned_remaining:
            out["planned_schedule_remaining"] = [
                b.to_ha_dict() for b in self.planned_remaining
            ]
        return out, plan_matches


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
    current_alarm: dict[str, Any] | None = None
    curated_calendars: list[str] = field(default_factory=list)
    referenced_entities: dict[str, dict[str, Any]] = field(default_factory=dict)
    any_space_supports_room_overrides: bool | None = None
    recent_events: list[dict[str, Any]] = field(default_factory=list)
    house_notes: str = ""
    calendar_events: list[dict[str, Any]] = field(default_factory=list)
    recently_ended_events: list[dict[str, Any]] = field(default_factory=list)
    reference_playbooks: dict[str, str] = field(default_factory=dict)
    other_spaces_summary: list[dict[str, Any]] = field(default_factory=list)


def summarize_forecast(
    forecast_entries: list[dict[str, Any]] | None,
    *,
    current_temp: float | None = None,
    current_condition: str | None = None,
    current_wind_speed: float | None = None,
    tomorrow_date_str: str | None = None,
    local_tz: tzinfo | None = None,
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

    # Bucket hourly forecasts into overnight / morning / midday / evening (in local_tz when supplied)
    buckets: dict[str, list[dict[str, Any]]] = {
        ForecastPeriod.OVERNIGHT.value: [],
        ForecastPeriod.MORNING.value: [],
        ForecastPeriod.MIDDAY.value: [],
        ForecastPeriod.EVENING.value: [],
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
        if dt.tzinfo is not None and local_tz is not None:
            dt = dt.astimezone(local_tz)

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
            buckets[ForecastPeriod.OVERNIGHT.value].append(entry)
        elif 6 <= hour < 11:
            buckets[ForecastPeriod.MORNING.value].append(entry)
        elif 11 <= hour < 17:
            buckets[ForecastPeriod.MIDDAY.value].append(entry)
        else:
            buckets[ForecastPeriod.EVENING.value].append(entry)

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


def _calendar_events_guidance(*, include_sensor_override: bool) -> str:
    """Return shared plain-English Calendar Events guidance for Nightly & Intraday prompts."""
    closing = (
        (
            "When live sensors (`armed_away`, active presence/lights) disagree with the calendar, trust the sensors. "
            if include_sensor_override
            else "Follow explicit comfort notes and `playbook` overrides within Strict Guardrails. "
        )
        + "Events already incorporated into the active schedule do not wake you at start/end; "
        "delegate a `watch` trigger or `recheck_at` only if an event carries genuine uncertainty."
    )
    return (
        "\n- **Calendar Events (`calendar_events`):** Apply only within each event's `start`–`end` window "
        "(when multiple events overlap, honor their union without cutting off the longer window). "
        "`recently_ended_events` (when present) lists timed events whose window just closed so you can "
        "interpret lingering slow occupancy sensors and transition cleanly. "
        "Treat occupancy entries as expectations, not guarantees: weigh `people` against the household roster in `house_notes` "
        "plus any active guest or housesitter events. One person being away does not make the house unoccupied while others are still home. "
        f"Use `spaces` for room-specific guidance. {closing}"
    )


def get_nightly_instruction_prose(
    guardrails: GuardrailConfig,
    *,
    include_calendar_events: bool = True,
    include_playbooks_guideline: bool = False,
) -> str:
    """Return the human-language Goal & Domain Context of the Nightly Macro-Planner.

    Shared by both `build_nightly_prompt` and `build_briefing_prompt` so the
    conversational Butler always knows the exact, up-to-date planner behavior.
    """
    calendar_guideline = (
        _calendar_events_guidance(include_sensor_override=False)
        if include_calendar_events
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
- **Unavailable Weather:** If `weather.status` is `"unavailable"` (or `"partial"` with no forecast), do not assume or invent weather conditions—plan strictly from tuned baselines, `calendar_events`, and standing notes.
- **Degraded Space Temperature:** If a space reports `temp_sensor_degraded: true`, its `current_temp` is unreliable (e.g., an off exterior-wall emitter) and true room temperature likely lies within `temp_confidence_range`—do not overreact to that reading alone.
- **Freeze Protection:** `min_heat_temp` already enforces freeze protection, so there is no need to raise an unoccupied space's setback floor solely for cold weather.
- **Modes & Deadband:** Only emit `hvac_mode` values listed in `supported_hvac_modes`, preferring the baseline schedule's mode (`"heat_cool"` when supported, unless a baseline block uses `"off"`). In `"heat_cool"`, keep at least `min_deadband` ({guardrails.min_deadband}°F) between `heat_to` and `cool_to`.
- **Live Reality & Mid-Day Replans:** Respect still-valid live state right now (`current_alarm`, live occupancy, and active adjustments in `current_butler_schedule_remaining` when present), while cleanly dropping anything from a removed or edited event (`trigger_event`) and planning the rest of the window from baselines, weather, and `calendar_events`.
- **On-Demand HA Lookups:** Entities explicitly cited in active notes or events are already auto-inlined in `referenced_entities` (and `current_alarm` already includes your configured alarm's `entity_id` and duration). Events within this planning window from `curated_calendars` are already triaged into `calendar_events`—only query `curated_calendars` via tools if you specifically need events beyond the included window. For any other unconfigured entity, HA group, room/area, or extra `weather.current.entity_id` attributes, query on demand with your read-only HA tools rather than guessing.{calendar_guideline}{playbooks_guideline}"""


def get_intraday_instruction_prose(
    *,
    include_calendar_events: bool = True,
    include_playbooks_bullet: bool = False,
) -> str:
    """Return the human-language Goals & Domain Context of the Intraday Reviser.

    Shared by both `build_intraday_prompt` and `build_briefing_prompt` so the
    conversational Butler always knows the exact, up-to-date intraday behavior.
    """
    calendar_bullet = (
        _calendar_events_guidance(include_sensor_override=True)
        if include_calendar_events
        else ""
    )
    playbooks_bullet = (
        "\n- **Playbook Library (`reference_playbooks`):** This is a reference library of potentially applicable actions—**not** directives for right now. Apply a playbook only when an active `calendar_events` window or actual weather genuinely calls for it."
        if include_playbooks_bullet
        else ""
    )
    return f"""Your Goals (in priority order):
1. **Respect the Plan's Intent:** `planned_schedule_remaining` (when present) is today's latest Plan—already incorporating weather and `calendar_events` adjustments as of when it was generated—while `current_butler_schedule_remaining` is what is active right now (including any earlier intraday setbacks or revisions). When `"matches_plan": true` is present instead of `planned_schedule_remaining`, `current_butler_schedule_remaining` already matches the latest Plan verbatim. If it already matches the Plan and fits live reality, return `schedule_updates: null`. If they differ and `planned_schedule_remaining` is equally as good as or better than `current_butler_schedule_remaining` for live reality, revert to `planned_schedule_remaining`. If a calendar event that `planned_schedule_remaining` relied on has ended early or been removed, live `calendar_events` and baselines take precedence.
2. **Adapt When Reality Diverges (Following the Plan's Guidance):** Revise a space's remaining schedule when live occupancy, alarm state, `calendar_events`, or actual weather diverge meaningfully from both `planned_schedule_remaining` and `current_butler_schedule_remaining`.

Domain Context:
- **Wakeup Skepticism:** `trigger_event` only tells you *why* you woke up—always evaluate skeptically whether it is genuinely actionable right now, especially on `recheck_at` expirations or ambiguous occupancy scores. Occupancy is only one signal: weigh it against `current_alarm`, `default_mode`, standing notes, `calendar_events`, and `reference_playbooks`, and leave the schedule unchanged when the signal is uncertain or contradicted by stronger context.
- **Transitions vs. Steady State:** Only an actual `from` → `to` change in `trigger_event` is a state transition; steady-state values (like `disarmed` during a manual check) are not transitions. On an `armed_away` → `disarmed` (or `armed_home`) arrival transition, room presence sensors naturally still show prior vacancy until they react—transition each space to its `default_mode` baseline (preserving any applicable planned/calendar adjustments) rather than treating pre-arrival sensor vacancy as proof nobody is home. Avoid thrashing on brief sensor lulls or restarts, and avoid overriding normal scheduled setbacks unless notes indicate otherwise.
- **Dual-Axis Occupancy Certainty & `default_mode`:** `default_mode` is each space's default bias—normally-occupied spaces assume someone is home unless clear evidence says otherwise, while normally-unoccupied spaces assume vacancy unless sustained occupancy or a calendar/note says otherwise. `occupancy_certainty` scores `occupied` (0–100) and `unoccupied` (0–100) independently: lights/switches are capped at 70 occupied (`playing` media players—or `on` for TV/projector—can score higher, e.g. 75), none of lights/switches/media players can prove vacancy alone, and `contradiction: true` flags conflicting signals (e.g., `armed_away` while a light is on)—inspect context rather than blindly trusting either axis. If `previous_watch_warnings` is present on a space, fix those issues in your new `watch`.
- **On-Demand HA Lookups:** Entities explicitly cited in active notes or events are already auto-inlined in `referenced_entities` (and `current_alarm` already includes your configured alarm's `entity_id` and duration). Events within this planning window from `curated_calendars` are already triaged into `calendar_events`—only query `curated_calendars` via tools if you specifically need events beyond the included window. For any other unconfigured entity, HA group, room/area, or extra `current_weather.entity_id` attributes, query on demand with your read-only HA tools rather than guessing. If `current_weather.status` is `"unavailable"`, do not assume or invent weather conditions.{calendar_bullet}{playbooks_bullet}
- **Degraded Space Temperature:** If a space reports `temp_sensor_degraded: true`, its `current_temp` is unreliable (e.g., an off exterior-wall emitter) and true room temperature likely lies within `temp_confidence_range`—do not issue a `comfort_boost` or schedule shift solely from that reading.
- **HVAC & `comfort_boost` Mechanics:** `comfort_boost` is a temporary, linearly decaying setpoint offset on top of the active schedule (it only takes physical effect when `active_preset` is `"Butler"`, though `schedule_updates` should still be emitted for any affected space). Because the HVAC system delivers the same full heating/cooling output regardless of how far `current_temp` is from the target, adding a boost during setback recovery won't warm/cool the space faster and tends to cause overshoot—reserve `comfort_boost` for when the scheduled target itself is temporarily uncomfortable, and use `schedule_updates` for multi-hour shifts."""


def build_nightly_context_payload(
    context: NightlyPlanContext,
    guardrails: GuardrailConfig,
) -> dict[str, Any]:
    """Build prefix-cache-friendly JSON context payload for the Nightly Macro-Planner."""
    payload: dict[str, Any] = {
        # Static / slow-changing prefix first for provider prompt caching
        "guardrails": guardrails.to_dict(),
        **(
            {"location_climate": context.location_context}
            if context.location_context
            else {}
        ),
        "house_notes": context.house_notes,
        **(
            {"curated_calendars": list(context.curated_calendars)}
            if context.curated_calendars
            else {}
        ),
        # Volatile per-run state after static prefix
        "timestamp": context.timestamp_iso,
        "tonight_day": context.tonight_day,
        "tomorrow_day": context.tomorrow_day,
        "is_weekend_tomorrow": context.is_weekend_tomorrow,
        **(
            {"trigger_event": dict(context.trigger_event)}
            if context.trigger_event
            else {}
        ),
        "weather": context.weather_summary,
        **(
            {"current_alarm": dict(context.current_alarm)}
            if context.current_alarm is not None
            else (
                {"current_alarm_state": context.current_alarm_state}
                if context.current_alarm_state is not None
                else {}
            )
        ),
        **(
            {"referenced_entities": dict(context.referenced_entities)}
            if context.referenced_entities
            else {}
        ),
        "spaces": {s.space_id: s.to_prompt_dict() for s in context.spaces},
    }
    if context.calendar_events:
        payload["calendar_events"] = list(context.calendar_events)
    if context.recently_ended_events:
        payload["recently_ended_events"] = list(context.recently_ended_events)
    if context.reference_playbooks:
        payload["reference_playbooks"] = dict(context.reference_playbooks)
    return payload


def build_nightly_prompt(
    context: NightlyPlanContext,
    guardrails: GuardrailConfig,
    *,
    prebuilt_payload: dict[str, Any] | None = None,
) -> str:
    """Build the complete Nightly Macro-Planner (21:00) instructions + JSON context."""
    payload = (
        prebuilt_payload
        if prebuilt_payload is not None
        else build_nightly_context_payload(context, guardrails)
    )

    if context.trigger_event:
        window_intro = (
            f"You are re-planning today ({context.today_start_time}-24:00:00) and tomorrow "
            "(00:00:00-24:00:00) for each space in response to `trigger_event`."
        )
    elif context.today_start_time == "00:00:00":
        window_intro = (
            "You are running manually during the day to plan today (00:00:00-24:00:00) "
            "and tomorrow (00:00:00-24:00:00) for each space."
        )
    else:
        window_intro = (
            f"You run at 21:00 (9:00 PM) to plan the upcoming overnight period "
            f"({context.today_start_time}-24:00:00 tonight) and the full next day "
            "(00:00:00-24:00:00 tomorrow) for each space."
        )
    prose = get_nightly_instruction_prose(
        guardrails,
        include_calendar_events=bool(
            context.calendar_events or context.recently_ended_events
        ),
        include_playbooks_guideline=bool(context.reference_playbooks),
    )
    watch_spec = format_watch_capabilities_prompt()

    return f"""You are the HVAC Butler, a contextual climate planner for a smart home.
{window_intro}

{prose}

{watch_spec}

Strict Guardrails:
- Every schedule block must be: {{"from": "HH:MM:SS", "to": "HH:MM:SS", "data": {{"hvac_mode": "heat_cool"|"heat"|"cool"|"off", "heat_to": number, "cool_to": number}}}}.
- Blocks must not overlap, must have `from < to`, and must cover the full window cleanly (tonight_remaining: {context.today_start_time} to 24:00:00; tomorrow: 00:00:00 to 24:00:00).
- Never violate `min_heat_temp`, `max_heat_temp`, `min_cool_temp`, `max_cool_temp`, or `min_deadband`.
- Never push setpoints more than `max_ai_delta_f` outside the inclusive envelope defined by the space's `occupied_schedule` and `unoccupied_schedule` (switching baselines or choosing an intermediate setpoint between them is allowed).

Output ONLY valid JSON matching this exact structure:
{{
  "spaces": {{
    "<space_id>": {{
      "tonight_remaining": [ ...blocks... ],
      "tomorrow": [ ...blocks... ],
      "daily_plan_summary": "1 concise sentence if unchanged, or 1-2 sentences if adjusted explaining what changed and why.",
      "watch": {{
        "triggers": [ ...0 or more exception watch triggers... ],
        "recheck_at": null,
        "watching_summary": "1 short sentence describing what the sub-butler is watching for."
      }}
    }}
  }}
}}

Context:
{_compact_json(payload)}
"""


def build_intraday_context_payload(
    context: IntradayPlanContext,
    guardrails: GuardrailConfig,
) -> tuple[dict[str, Any], int]:
    """Build prefix-cache-friendly & diff-trimmed JSON payload for Intraday Reviser.

    Returns `(payload, matches_plan_count)`.
    """
    matches_plan_count = 0
    spaces_payload: dict[str, Any] = {}
    for s in context.spaces:
        sp_dict, plan_matches = s.to_prompt_dict()
        if plan_matches:
            matches_plan_count += 1
        spaces_payload[s.space_id] = sp_dict

    payload: dict[str, Any] = {
        # Static / slow-changing prefix first for provider prompt caching
        "guardrails": guardrails.to_dict(),
        "house_notes": context.house_notes,
        **(
            {"curated_calendars": list(context.curated_calendars)}
            if context.curated_calendars
            else {}
        ),
        # Volatile per-run state after static prefix
        "timestamp": context.timestamp_iso,
        "current_day": context.current_day,
        "now_time": context.now_time,
        "trigger_event": context.trigger_event,
        "current_weather": context.current_weather,
        **(
            {"current_alarm": dict(context.current_alarm)}
            if context.current_alarm is not None
            else (
                {"current_alarm_state": context.current_alarm_state}
                if context.current_alarm_state is not None
                else {}
            )
        ),
        **(
            {"referenced_entities": dict(context.referenced_entities)}
            if context.referenced_entities
            else {}
        ),
        "spaces": spaces_payload,
    }
    if context.other_spaces_summary:
        payload["other_spaces_summary"] = list(context.other_spaces_summary)
    if context.recent_events:
        payload["recent_events"] = list(context.recent_events)
    if context.calendar_events:
        payload["calendar_events"] = list(context.calendar_events)
    if context.recently_ended_events:
        payload["recently_ended_events"] = list(context.recently_ended_events)
    if context.reference_playbooks:
        payload["reference_playbooks"] = dict(context.reference_playbooks)
    return payload, matches_plan_count


def _room_overrides_domain_guidance(*, is_briefing: bool) -> str:
    """Return shared, lean domain-meaning guidance for `room_overrides` / `room_override_actions`."""
    field_name = "room_override_actions" if is_briefing else "room_overrides"
    prefix = f"- `{field_name}` →" if is_briefing else f"5. `{field_name}`:"
    source_line = (
        "Emit directly for immediate intra-space adjustments, or record future, recurring, or standing room-sensing preferences in `calendar_actions` / `note_actions` (including playbooks) for runtime agents to apply when relevant."
        if is_briefing
        else "Use when live conditions, `calendar_events`, standing notes, or `reference_playbooks` call for rebalancing sensing within a space."
    )
    return (
        f"{prefix} TTL-bounded overrides on spaces with `room_overrides_available: true` that activate `standby` sensors or prioritize/deprioritize specific room sensors (via occupancy or weight) to balance perceived comfort **within** a space rather than across spaces. "
        f"{source_line} "
        '`"all"` targets non-standby rooms only; `"occupied"`/`"unoccupied"` accept `weight` only; `duration_minutes` (15–720) is required on `set`. '
        'Supply `"butler:<slug>"` `override_id` if Butler may clear/renew it later, or omit it for fire-and-forget TTL. '
        'Routine checks never auto-cancel active overrides, and Butler may only `clear` `"butler:*"` IDs (never human/external overrides).'
    )


def build_intraday_prompt(
    context: IntradayPlanContext,
    guardrails: GuardrailConfig,
    *,
    prebuilt_payload: dict[str, Any] | None = None,
) -> str:
    """Build the complete Intraday Plan-Revision Agent instructions + JSON context."""
    if prebuilt_payload is not None:
        payload = prebuilt_payload
    else:
        payload, _matches = build_intraday_context_payload(context, guardrails)

    # Keep the instruction prefix static across runs (independent of volatile
    # per-run calendar/playbook presence) to preserve provider prefix caching.
    prose = get_intraday_instruction_prose(
        include_calendar_events=True,
        include_playbooks_bullet=True,
    )
    watch_spec = format_watch_capabilities_prompt()

    if context.any_space_supports_room_overrides is not None:
        any_room_ov = bool(context.any_space_supports_room_overrides)
    else:
        any_room_ov = any(
            s.room_overrides_available and (s.rooms or s.active_room_overrides)
            for s in context.spaces
        )

    extra_actions_lines = ""
    extra_schema_lines = ""
    if any_room_ov:
        extra_actions_lines += "\n" + _room_overrides_domain_guidance(is_briefing=False)
        extra_schema_lines += '\n      "room_overrides": [ { "action": "set", "override_id": "butler:<slug> (optional)", "rooms": ["<room_id>|all|standby|coldest|occupied|unoccupied"], "occupancy": "occupied"|"unoccupied"|"neutral (optional)", "weight": "optional relative multiplier (0.0 excludes, >1.0 boosts)", "duration_minutes": 120, "reason": "short reason" } | { "action": "clear", "override_id": "butler:<slug>" } ],'

    # Keep the entire instruction + schema prefix free of volatile `now_time` so
    # consecutive intraday runs and multi-turn tool calls hit provider prefix caches.
    return f"""You are the HVAC Butler Intraday Reviser.
You wake up on intraday events (see `trigger_event`) to decide whether to revise today's remaining schedule (`now_time` to `24:00:00`), trigger a temporary `comfort_boost`, and delegate the next per-space `watch` to your sub-butler.

{prose}

{watch_spec}

Available Actions per Space:
1. `schedule_updates`: Replacement blocks covering `now_time` through `24:00:00`, or `null` if no change is needed. Only emit `hvac_mode` values listed in `supported_hvac_modes` (preferring the baseline schedule's mode).
2. `comfort_boost`: {{"feeling": "too_cold"|"too_hot", "delta_f": number, "duration_minutes": number}}, or `null` if not needed.
3. `intraday_explanation`: 1 concise sentence if no change is needed, or 1-2 sentences if adjusted explaining what changed and why.
4. `watch`: Required ephemeral wake delegation (`triggers`, optional `recheck_at`, and concise `watching_summary`) so quiet periods stay silent until an actionable exception occurs.{extra_actions_lines}

Strict Guardrails:
- Every block must have `from < to`, no overlaps, and cover `now_time` to `24:00:00` cleanly.
- Never violate `min_heat_temp`, `max_heat_temp`, `min_cool_temp`, `max_cool_temp`, or `min_deadband`, and never push setpoints more than `max_ai_delta_f` outside the inclusive envelope defined by the space's `occupied_schedule_remaining` and `unoccupied_schedule_remaining` (switching baselines or choosing an intermediate setpoint between them is allowed).

Output ONLY valid JSON matching this exact structure:
{{
  "spaces": {{
    "<space_id>": {{
      "schedule_updates": [ ...blocks... ] | null,
      "comfort_boost": {{ "feeling": "too_cold", "delta_f": 2.0, "duration_minutes": 60 }} | null,{extra_schema_lines}
      "intraday_explanation": "1-2 sentence freeform explanation.",
      "watch": {{
        "triggers": [ ...0 or more exception watch triggers... ],
        "recheck_at": null,
        "watching_summary": "1 short sentence describing what the sub-butler is watching for."
      }}
    }}
  }}
}}

Context:
{_compact_json(payload)}
"""


def build_briefing_context_payload(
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
    speaker: str | None = None,
    almanac_index: list[dict[str, str]] | None = None,
    due_advisor_checkins: list[dict[str, Any]] | None = None,
    mode: BriefingMode = BriefingMode.GENERAL,
    finalize: bool = False,
) -> dict[str, Any]:
    """Build prefix-cache-friendly JSON context payload for Call Butler."""
    active_guardrails = guardrails or GuardrailConfig()
    is_questions_mode = mode == BriefingMode.QUESTIONS
    payload: dict[str, Any] = {
        # Static / slow-changing prefix first (no per-turn ticking timestamp ahead of stable data)
        **({"location_climate": location_context} if location_context else {}),
        "guardrails": active_guardrails.to_dict(),
        "standing_notes": list(standing_notes or []),
        **(
            {"almanac_index": list(almanac_index)}
            if (not is_questions_mode and almanac_index)
            else {}
        ),
        **({"speaker": speaker} if speaker else {}),
        "spaces": spaces,
        **(
            {"configured_entities": list(entities)}
            if (not is_questions_mode and entities)
            else {}
        ),
        "existing_calendar_events": upcoming_events,
        **(
            {"pending_calendar_questions": list(pending_calendar_questions)}
            if pending_calendar_questions
            else {}
        ),
        **(
            {"due_advisor_checkins": list(due_advisor_checkins)}
            if (not is_questions_mode and due_advisor_checkins)
            else {}
        ),
        # Volatile per-turn tail last so multi-turn chats hit provider prefix caches
        "current_timestamp": now_iso,
        "today_day_of_week": today_day,
        "conversation": messages,
        "finalize_now": finalize,
    }
    return payload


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
    speaker: str | None = None,
    almanac_index: list[dict[str, str]] | None = None,
    due_advisor_checkins: list[dict[str, Any]] | None = None,
    mode: BriefingMode = BriefingMode.GENERAL,
    finalize: bool = False,
    prebuilt_payload: dict[str, Any] | None = None,
) -> str:
    """Build the unified 'Call Butler' prompt for calendar events, standing guidance & Almanac."""
    active_guardrails = guardrails or GuardrailConfig()
    is_questions_mode = mode == BriefingMode.QUESTIONS
    payload = (
        prebuilt_payload
        if prebuilt_payload is not None
        else build_briefing_context_payload(
            now_iso=now_iso,
            today_day=today_day,
            spaces=spaces,
            upcoming_events=upcoming_events,
            messages=messages,
            entities=entities,
            guardrails=active_guardrails,
            standing_notes=standing_notes,
            pending_calendar_questions=pending_calendar_questions,
            location_context=location_context,
            speaker=speaker,
            almanac_index=almanac_index,
            due_advisor_checkins=due_advisor_checkins,
            mode=mode,
            finalize=finalize,
        )
    )

    weather_slugs = ", ".join(f"`{c}`" for c in HA_WEATHER_CONDITIONS)

    questions_rule = (
        '\n- **Pending Calendar Questions (`pending_calendar_questions`):** Listed soonest-first. Address the homeowner\'s main request first, then gently group and walk through pending questions. Emit `question_resolutions` (`"imported"` with a matching `calendar_actions` entry carrying `"question_id"`, or `"ignored"`) ONLY for questions the homeowner explicitly addressed—leave unaddressed questions out so they remain pending. Dated or recurring events belong in `calendar_actions` (using RFC 5545 `"rrule"` for repeating series), never as standing notes; reserve `note_actions` for standing rules (like household roster / calendar ownership) or reusable playbooks.'
        if pending_calendar_questions
        else ""
    )

    checkin_rule = (
        "\n- **Due Advisor Check-Ins (`due_advisor_checkins`):** You may briefly remind the homeowner if helpful. If they ask how to connect an external AI via Home Assistant MCP, call `get_setup_help`. If they ask to skip or postpone a check-in, emit a `delete` or `update` entry in `calendar_actions` referencing its `uid`."
        if (not is_questions_mode and due_advisor_checkins)
        else ""
    )

    any_room_ov = (not is_questions_mode) and any(
        "room_overrides_available" in s for s in spaces
    )

    finalize_actions_list = (
        "`calendar_actions`, `note_actions`, `almanac_actions`, `comfort_boost_actions`, `room_override_actions`, and `question_resolutions`"
        if any_room_ov
        else "`calendar_actions`, `note_actions`, `almanac_actions`, `comfort_boost_actions`, and `question_resolutions`"
    )
    finalize_rule = (
        f"\n- **FINALIZE MODE (`finalize_now: true`):** The user clicked Save & Apply / Done. Do NOT ask any more questions. Emit the best concrete {finalize_actions_list} (only for questions actually addressed in the conversation—leave unaddressed questions pending), set `ready_to_commit: true`, and give a 1-sentence confirmation in `reply`."
        if finalize
        else ""
    )

    room_override_goal_line = (
        "\n" + _room_overrides_domain_guidance(is_briefing=True) if any_room_ov else ""
    )
    authority_levers = (
        "calendar, Notebook, Almanac, `comfort_boost`, and `room_override_actions`"
        if any_room_ov
        else "calendar, Notebook, Almanac, and `comfort_boost`"
    )
    shadow_levers = (
        "neither Butler's schedule, `comfort_boost`, nor `room_override_actions`"
        if any_room_ov
        else "neither Butler's schedule nor `comfort_boost`"
    )
    room_override_schema_block = (
        """
  "room_override_actions": [
    {
      "space_id": "<configured space_id with room_overrides_available=true>",
      "action": "set" | "clear",
      "override_id": "butler:<short_slug> (optional on set; required on clear)",
      "rooms": ["<room_id from space.rooms or selector: all (non-standby only)|standby|coldest|occupied|unoccupied>"],
      "occupancy": "occupied" | "unoccupied" | "neutral (optional)",
      "weight": "optional relative multiplier (0.0 excludes, >1.0 boosts)",
      "duration_minutes": 120,
      "reason": "short human-readable reason"
    }
  ],"""
        if any_room_ov
        else ""
    )

    if is_questions_mode:
        runtime_section = (
            "[Context & Tools]\n"
            "- This conversation opened specifically to clarify `pending_calendar_questions`.\n"
            "- You still have full read-only HA lookup tools (`search__search`, `homeassistant__render_template`, `history__get_history`), `get_almanac_entries(slugs)`, and `get_setup_help` if the homeowner pivots to standing guidance, sensors, or House Almanac details."
        )
    else:
        runtime_section = (
            "How Your Runtime Agents Work (Summary):\n"
            "- **Nightly Macro-Planner (21:00 & replans):** Plans tonight + tomorrow per space from occupied/unoccupied baselines (`default_mode`), forecast weather, `calendar_events`, and Notebook notes/playbooks, respecting `guardrails` (`min_deadband`, `max_ai_delta_f`, hard bounds) and `supported_hvac_modes`.\n"
            "- **Intraday Reviser (event-driven):** Revises today's remaining schedule when live occupancy (`occupancy_certainty` 0–100 + `default_mode`), alarm state, `calendar_events`, or actual weather diverge from the Plan; can also apply decaying `comfort_boost` nudges and TTL-bounded intra-space `room_overrides` (when available).\n"
            "- **Sub-Butler Watches & HA Lookups:** Runtime agents delegate quiet-period exception watches (`entity`, `area`, `numeric`, `certainty`, flat `all_of` with `for_minutes`, optional `recheck_at`; configured alarm arm/disarm wakes Butler automatically) and share your read-only HA tools (`search__search`, `homeassistant__render_template`; you also have `history__get_history`, `get_almanac_entries(slugs)`, and `get_setup_help`).\n"
            "- **Auto-Included Entities:** Any exact valid `entity_id` written into Notebook notes or `calendar_events` is automatically fetched for Nightly/Intraday without extra tool round-trips—so verify and record exact `entity_id`s (and canonical `area_id`s) whenever the homeowner references specific sensors, trackers, lights, locks, or media players."
        )

    if is_questions_mode:
        return f"""You are the HVAC Butler clarifying `pending_calendar_questions` with the homeowner.

Your Goal:
Walk through `pending_calendar_questions` (listed soonest-first) concisely in a warm butler tone, emit `question_resolutions` (`"imported"` with a matching `calendar_actions` entry carrying `"question_id"`, or `"ignored"`) ONLY for questions the homeowner explicitly addressed (leave unaddressed questions pending), and save any reusable household/roster rules in `note_actions`.

---
{runtime_section}
---

Guidelines:
- **Dated vs. standing:** Put dated or recurring events in `calendar_actions` (using RFC 5545 `"rrule"` for repeating series), never as standing notes; reserve `note_actions` for standing rules (household roster / calendar ownership) or reusable playbooks.
- **Household Roster & People (`people`):** Record temporary visitors as `"people": {{"<guest>": "home"}}` (and any guest room in `"spaces"`). Record an individual's away outing as `"people": {{"<person>": "away"}}` and leave `"spaces"` empty unless a specific room is also affected.
- **Calendar formatting:** Derive exact ISO dates/datetimes from `current_timestamp` and `today_day_of_week` (preserving local timezone offset). For all-day events, use `"all_day": true` with an exclusive `"end"` date (`YYYY-MM-DD`). Record verified exact `entity_id`s when referencing specific sensors/devices so runtime agents auto-include their live states.
- **Never claim saved before commit:** While `finalize_now` is `false`, never speak in past tense as if already saved—remind the homeowner to click **Save & Apply** when ready.{finalize_rule}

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
      "people": {{"<name>": "home" | "away"}},
      "spaces": {{"<space_id>": "optional plain-English occupancy or comfort note for this room"}},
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
  "almanac_actions": [],
  "comfort_boost_actions": [],
  "question_resolutions": [
    {{
      "question_id": "id from pending_calendar_questions",
      "resolution": "imported" | "ignored"
    }}
  ]
}}

Context:
{_compact_json(payload)}
"""

    return f"""You are the HVAC Butler responding to a homeowner's summons ("Call Butler").
The homeowner may be telling you about upcoming or recurring plans, standing house or space guidance, reusable event/situation playbooks, durable House Almanac facts, or clarifying pending calendar questions.

Your Goal:
Interview the homeowner briefly in a warm, concise butler tone so every piece of information you record is grounded, unambiguous, and filed in the right storage tier:
- `calendar_actions` → `calendar.hvac_butler_notes` for dated one-off or recurring time-bounded events (including immediate temporary temperature or occupancy overrides).
- `comfort_boost_actions` → immediate, linearly decaying `hvac_fusion.comfort_boost` nudges (`too_cold` / `too_hot`) for generic relative comfort requests when a space reports `comfort_boost_available: true`.{room_override_goal_line}
- `note_actions` → Butler's Notebook (`scope: "house"`, `"<space_id>"`, or `"playbook"`): succinct, tactical, active-season rules that Nightly, Intraday, or Calendar Triage actually act on. Playbooks are injected only when relevant so event-only exceptions never clutter everyday notes.
- `almanac_actions` → House Almanac (`upsert` / `delete` named plain-Markdown entries): durable, higher-level structural, hardware, rationale, or historical reference (`layout`, `household`, `equipment`, `sensors`, `seasonal_guidance`, `calibration_log`, `schedule_rationale`, `blind_spots`)—never injected into Nightly/Intraday. Always call `get_almanac_entries(slugs)` to read an existing entry before replacing it so you don't drop details.

---
{runtime_section}
---

Guidelines:
- **Ground every item before filing:** Check each request against `spaces`, `configured_entities`, `guardrails`, and—whenever the homeowner references an unconfigured sensor, light, lock, person tracker, zone, group, or room—look it up with your read-only HA tools first (and use `history__get_history` if helpful to verify active/idle thresholds). Ask 1–2 sharp clarifying questions to confirm exact entities/areas/outcomes (e.g. which lamps or spaces they mean), tell them plainly if a required HA entity or zone does not exist yet so they can add it in Home Assistant, and record verified exact `entity_id`s, canonical `area_id`s, or zone names in concise plain-English Notebook notes so your runtime agents can delegate watches cleanly. Call Butler cannot edit baseline `schedule.*` entities directly (those are edited in Home Assistant or via the external MCP Advisor); politely decline requests outside Butler's {authority_levers} authority rather than saving dead notes.
- **Immediate temperature, occupancy, & comfort requests:**
  - If the homeowner asks for a temporary adjustment to a space and mentions a **specific end time/duration**, a **specific target temperature**, or an **occupancy state** standing in for comfort/setback (even if phrased as *"set"*, *"raise"*, *"make"*, or *"mark"*, e.g. *"set the first floor to 70° until 2:45"*, *"set the loft to 68°"*, *"make the loft occupied"*), handle it transparently by emitting a timed `calendar_actions` entry (`all_day: false`, starting at `current_timestamp`, scoped to `<space_id>` in `spaces`)—committing a today-scoped event immediately updates the active Butler schedule. Validate any requested temperature against `guardrails` (clarify/decline out-of-bounds values), and if no end time or duration was given, ask 1 quick clarifying question for how long / until when before setting `ready_to_commit: true`.
  - If the homeowner gives a **generic relative comfort nudge** without a specific target temperature or occupancy state (e.g. *"make the first floor warmer"*, *"it's chilly in the loft"*, *"warm up the living room for an hour or two"*), emit a `comfort_boost_actions` entry for that space when `comfort_boost_available` is `true` (bounded to `delta_f` 0.5–4.0°F and `duration_minutes` 15–180). If `comfort_boost_available` is `false` and the space is NOT in `shadow_mode` (standalone HA without `hvac_fusion`), briefly note that and offer a timed calendar entry instead (which immediately updates `schedule.<space>_butler`, asking for target temperature/duration if needed).
  - **Shadow mode (`shadow_mode: true`):** Whenever an immediate request targets a space with `shadow_mode: true`, include a brief, polite heads-up that the space is currently on its `active_preset` rather than `"Butler"` (in case shadow mode is unintentional), so {shadow_levers} will physically change the room until it is switched to `"Butler"` (or adjusted on the thermostat directly)—do not suggest a calendar entry as a physical workaround while in shadow mode.
- **Trust existing context & never claim saved before commit:** Don't ask about details already covered by `standing_notes` or routine occupancy handled by configured entities. Once you have enough detail, emit the actions, set `ready_to_commit: true`, and confirm concisely what is **ready to apply**—while `finalize_now` is `false`, **never** speak in past tense as if already saved/scheduled (e.g., avoid *"I've scheduled..."* or *"Done, I updated..."*); explicitly remind the homeowner to click **Save & Apply** when ready (or let you know if they'd like to adjust anything).
- **Playbooks vs. notes & calendar entries:** Store reusable instructions for named events or weather situations once as `scope: "playbook"` with a clear `name`, and reference it from calendar entries via `"playbook"`. For weather-driven playbooks, set `"triggers"` as a conservative, location-aware inclusion gate (all specified keys must match; `conditions` matches any listed Home Assistant weather slug: {weather_slugs}). Leave `"triggers": null` for calendar-only playbooks.
- **Household Roster & People (`people`):** Keep the standing household roster (who normally lives in the house, plus who owns each external calendar) as a `scope: "house"` standing note; if missing and relevant, ask once and record it. Record temporary visitors (overnight or multi-day guests, housesitters) as single- or multi-day calendar events with `"people": {{"<guest>": "home"}}` (and any guest room in `"spaces"`). Record an individual's away outing as `"people": {{"<person>": "away"}}` and leave `"spaces"` empty unless a specific room is also affected.
- **Calendar formatting:** Derive exact ISO dates/datetimes from `current_timestamp` and `today_day_of_week` (preserving local timezone offset). For all-day or multi-day events without specific start/end times, prefer `"all_day": true` with an exclusive `"end"` date (`YYYY-MM-DD`, the day after the last day—spanning multiple days when applicable). Timed events (`"all_day": false`) are baked into the active schedule at Nightly Plan (or immediately when added/updated for today) and rely on runtime `watch` triggers or `recheck_at` when carrying uncertainty. Leave `"spaces": {{}}` for whole-house events; only populate `"spaces"` with configured `<space_id>` keys when an event carries room-specific occupancy or comfort guidance (in plain English).
- **Updating or deleting:** Reference `existing_calendar_events` or `standing_notes` by `uid` (or House Almanac entries by `slug`) when modifying or removing existing items.{questions_rule}{checkin_rule}{finalize_rule}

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
      "people": {{"<name>": "home" | "away"}},
      "spaces": {{"<space_id>": "optional plain-English occupancy or comfort note for this room"}},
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
  "almanac_actions": [
    {{
      "action": "upsert" | "delete",
      "slug": "lowercase_slug",
      "title": "Human-readable title (required for upsert)",
      "summary": "1-sentence summary for the Almanac index (required for upsert)",
      "content": "Full plain-Markdown body replacing the entry (required for upsert)"
    }}
  ],
  "comfort_boost_actions": [
    {{
      "space_id": "<configured space_id with comfort_boost_available=true>",
      "feeling": "too_cold" | "too_hot",
      "delta_f": 2.0,
      "duration_minutes": 60
    }}
  ],{room_override_schema_block}
  "question_resolutions": [
    {{
      "question_id": "id from pending_calendar_questions",
      "resolution": "imported" | "ignored"
    }}
  ]
}}

Context:
{_compact_json(payload)}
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
For each event in `events_to_triage`, decide whether it has meaningful HVAC or occupancy impact using `spaces`, `standing_notes`, and `existing_butler_events`:
- **`"import"`**: HVAC or occupancy relevance is clear. Emit a curated event (including RFC 5545 `rrule` when `recurring: true` and the cadence is clear so future occurrences sync automatically). Leave `spaces` empty (`{{}}`) unless a specific room has occupancy or comfort guidance (in plain English).
- **`"ignore"`**: Clearly has no HVAC or occupancy impact, or is already covered in full by `existing_butler_events` (same HVAC/people scope and the existing event spans the entire `start`–`end` window; if a second calendar's overlapping event starts earlier or ends later, `"import"` it too so the full union window is preserved).
- **`"ask"`**: Potentially affects occupancy or comfort, but essential household context is missing (who is going, whether anyone stays home, virtual vs. in-person, or unknown household roster / calendar ownership). Emit a polite 1–2 sentence `question`.

Domain Context:
- **Personal vs. Household Calendars & Roster:** Check `standing_notes` for who normally lives in the house, who owns each external calendar, and any household patterns (e.g., whether a couple goes out together, kids have a babysitter, or adults have independent schedules); if unknown, `"ask"` once so it can be saved as a standing `house` note. Do not assume an event on one person's calendar empties the whole house—default to that calendar's owner (`people: {{"<owner>": "away"}}`, leaving `spaces` empty unless a specific room is affected) unless the event or `standing_notes` indicate others are going too. Use your judgment on shared or social outings (date nights, dinner reservations, theater tickets, trips): deduce additional household members when clear, `"ask"` when who is going is genuinely ambiguous, and record temporary visitors (overnight or multi-day guests, housesitters) as `"home"` in `people`.
- If an event was edited after earlier triage, re-evaluate freshly from its updated text. Match playbooks by meaning as well as title, and verify the event details don't contradict the playbook before tagging it.

Output ONLY valid JSON matching this exact structure:
{{
  "decisions": [
    {{
      "event_key": "exact event_key from events_to_triage",
      "decision": "import" | "ignore" | "ask",
      "summary": "curated title (for import)",
      "description": "concise HVAC-relevant note for planners (for import)",
      "people": {{"<name>": "home" | "away"}},
      "spaces": {{"<space_id>": "optional plain-English room occupancy or comfort note"}},
      "rrule": "optional RFC 5545 RRULE string (e.g. FREQ=WEEKLY) when recurring: true, or null",
      "playbook": "optional matching playbook name or null (for import)",
      "question": "1-2 sentence clarifying question (for ask)"
    }}
  ]
}}

Context:
{_compact_json(payload)}
"""
