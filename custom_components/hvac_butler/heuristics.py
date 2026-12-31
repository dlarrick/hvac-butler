"""Pure-Python deterministic heuristic fallback planners for HVAC Butler.

Strictly non-AI outage fallback: NEVER feeds into or filters context for the AI.
Invoked only when the cloud/local AI task is unavailable, rate-limited, or errors
out so basic alarm, occupancy, and extreme-weather behaviors keep running safely.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from homeassistant.components.climate import HVACMode
from homeassistant.const import STATE_OFF, STATE_ON

from .const import (
    AWAY_ALARM_STATES,
    HOME_ALARM_STATES,
    INVALID_ENTITY_STATES,
    MODE_OCCUPIED,
    SEVERE_WINTRY_CONDITIONS,
    STORM_WEATHER_CONDITIONS,
    ForecastPeriod,
    SensorProfileKind,
    TriggerType,
)
from .guardrails import GuardrailConfig
from .prompts import IntradayPlanContext, NightlyPlanContext
from .schedule_utils import ScheduleBlock
from .watch_engine import classify_entity_archetype, is_entity_active


def _extract_weather_metrics(
    weather_summary: dict[str, Any],
) -> tuple[float | None, float | None, float | None, float | None, set[str]]:
    """Collapse summary weather buckets into coarse outage-fallback extremes.

    Guesses worst-case overnight low, daytime min/max temperature, peak wind,
    and active weather condition slugs from whatever forecast granularity is
    present (hourly periods -> daily forecast -> current observation).
    """
    periods = weather_summary.get("periods") or {}
    daily = weather_summary.get("tomorrow_daily") or {}
    current = weather_summary.get("current") or {}

    overnight = periods.get(ForecastPeriod.OVERNIGHT) or {}
    overnight_min: float | None = overnight.get("temp_min")
    if overnight_min is None and daily.get("temp_low") is not None:
        overnight_min = float(daily["temp_low"])

    day_mins: list[float] = []
    day_maxs: list[float] = []
    winds: list[float] = []
    conditions: set[str] = set()

    for period_name in (
        ForecastPeriod.MORNING,
        ForecastPeriod.MIDDAY,
        ForecastPeriod.EVENING,
    ):
        p = periods.get(period_name) or {}
        if p.get("temp_min") is not None:
            day_mins.append(float(p["temp_min"]))
        if p.get("temp_max") is not None:
            day_maxs.append(float(p["temp_max"]))
        if p.get("wind_max") is not None:
            winds.append(float(p["wind_max"]))
        for cond in p.get("conditions") or []:
            conditions.add(str(cond).lower())

    if overnight.get("wind_max") is not None:
        winds.append(float(overnight["wind_max"]))
    for cond in overnight.get("conditions") or []:
        conditions.add(str(cond).lower())

    if daily.get("temp_low") is not None and not day_mins:
        day_mins.append(float(daily["temp_low"]))
    if daily.get("temp_high") is not None and not day_maxs:
        day_maxs.append(float(daily["temp_high"]))
    if daily.get("wind_speed") is not None:
        winds.append(float(daily["wind_speed"]))
    if daily.get("condition"):
        conditions.add(str(daily["condition"]).lower())

    if current.get("temperature") is not None:
        if not day_mins:
            day_mins.append(float(current["temperature"]))
        if not day_maxs:
            day_maxs.append(float(current["temperature"]))
    if current.get("wind_speed") is not None:
        winds.append(float(current["wind_speed"]))
    if current.get("condition"):
        conditions.add(str(current["condition"]).lower())

    day_min = min(day_mins) if day_mins else None
    day_max = max(day_maxs) if day_maxs else None
    wind_max = max(winds) if winds else None
    return overnight_min, day_min, day_max, wind_max, conditions


def _shift_morning_warmup_earlier(
    blocks: list[ScheduleBlock], shift_min: int
) -> tuple[list[ScheduleBlock], int]:
    """Guess the morning wake-up transition and shift it earlier for cold mornings.

    Heuristic guess: treats the first >=2°F heating step-up between 04:00 and
    10:00 as the household's morning recovery boundary and pulls it earlier by
    up to `shift_min` (leaving at least 15m in the prior block).
    """
    out = [replace(b) for b in blocks]
    for idx in range(1, len(out)):
        prev = out[idx - 1]
        curr = out[idx]
        if not (240 <= curr.start_min <= 600):
            continue
        if (
            prev.heat_to is not None
            and curr.heat_to is not None
            and curr.heat_to - prev.heat_to >= 2.0
        ):
            new_start = max(prev.start_min + 15, curr.start_min - shift_min)
            actual_shift = curr.start_min - new_start
            if actual_shift > 0:
                prev.end_min = new_start
                curr.start_min = new_start
                return out, actual_shift
            break
    return out, 0


def _shift_precool_earlier(
    blocks: list[ScheduleBlock], shift_min: int
) -> tuple[list[ScheduleBlock], int]:
    """Guess the daytime cooling start and shift it earlier on hot days.

    Heuristic guess: treats the first >=2°F cooling step-down between 06:00 and
    18:00 as the daytime cooling transition and pulls it earlier by up to
    `shift_min` to pre-cool before peak afternoon load.
    """
    out = [replace(b) for b in blocks]
    for idx in range(1, len(out)):
        prev = out[idx - 1]
        curr = out[idx]
        if not (360 <= curr.start_min <= 1080):
            continue
        if (
            prev.cool_to is not None
            and curr.cool_to is not None
            and prev.cool_to - curr.cool_to >= 2.0
        ):
            new_start = max(prev.start_min + 15, curr.start_min - shift_min)
            actual_shift = curr.start_min - new_start
            if actual_shift > 0:
                prev.end_min = new_start
                curr.start_min = new_start
                return out, actual_shift
            break
    return out, 0


def _apply_occupied_heat_offset(
    blocks: list[ScheduleBlock], delta_f: float
) -> tuple[list[ScheduleBlock], bool]:
    """Guess which heating blocks are occupied daytime comfort vs. sleep setbacks.

    Heuristic guess: assumes any active heating block within 1°F of the day's
    highest `heat_to` setpoint is an occupied comfort block (and cooler blocks
    are sleep/away setbacks), adding `+delta_f` only to that upper tier.
    """
    heat_vals = [
        b.heat_to
        for b in blocks
        if b.hvac_mode != HVACMode.OFF and b.heat_to is not None
    ]
    if not heat_vals:
        return [replace(b) for b in blocks], False
    occupied_floor = max(heat_vals) - 1.0
    changed = False
    out: list[ScheduleBlock] = []
    for blk in blocks:
        copy = replace(blk)
        if (
            copy.hvac_mode in (HVACMode.HEAT_COOL, HVACMode.HEAT)
            and copy.heat_to is not None
            and copy.heat_to >= occupied_floor
        ):
            copy.heat_to = round(copy.heat_to + delta_f, 1)
            changed = True
        out.append(copy)
    return out, changed


def build_heuristic_nightly_plan(
    context: NightlyPlanContext,
    guardrails: GuardrailConfig,
) -> dict[str, Any]:
    """Outage-only nightly schedule fallback using hardcoded weather thresholds.

    Guesses three conservative adjustments on normally-occupied spaces (ignoring
    calendar/notebook prose since no AI is available):
    - Overnight low <=20°F (<=5°F): pull guessed morning warm-up 30m (45m) earlier.
    - Daytime low <=35°F with >=20 mph wind or storm: add +1°F (+2°F if severe)
      to guessed occupied heating blocks for draft/radiant chill.
    - Daytime high >=90°F: pull guessed pre-cooling 30m earlier.
    Normally-unoccupied spaces stay on their unoccupied baseline unchanged.
    """
    overnight_min, day_min, day_max, wind_max, conditions = _extract_weather_metrics(
        context.weather_summary
    )
    current = context.weather_summary.get("current") or {}
    curr_temp = (
        float(current["temperature"])
        if current.get("temperature") is not None
        else None
    )
    curr_wind = (
        float(current["wind_speed"]) if current.get("wind_speed") is not None else None
    )
    curr_cond = str(current.get("condition") or "").lower()

    cold_and_windy_tomorrow = (
        day_min is not None
        and day_min <= 35.0
        and (
            (wind_max is not None and wind_max >= 20.0)
            or bool(conditions & STORM_WEATHER_CONDITIONS)
        )
    )
    chill_delta_f = 0.0
    if cold_and_windy_tomorrow:
        severe = (wind_max is not None and wind_max >= 28.0) or (
            day_min is not None
            and day_min <= 25.0
            and bool(conditions & SEVERE_WINTRY_CONDITIONS)
        )
        chill_delta_f = min(guardrails.max_ai_delta_f, 2.0 if severe else 1.0)

    cold_and_windy_tonight = (
        curr_temp is not None
        and curr_temp <= 35.0
        and (
            (curr_wind is not None and curr_wind >= 20.0)
            or curr_cond in STORM_WEATHER_CONDITIONS
        )
    )

    spaces_out: dict[str, Any] = {}
    for space in context.spaces:
        use_unocc = space.default_mode != MODE_OCCUPIED and bool(
            space.unoccupied_tonight or space.unoccupied_tomorrow
        )
        tonight_base = space.unoccupied_tonight if use_unocc else space.occupied_tonight
        tomorrow_base = (
            space.unoccupied_tomorrow if use_unocc else space.occupied_tomorrow
        )

        if use_unocc:
            spaces_out[space.space_id] = {
                "tonight_remaining": [b.to_ha_dict() for b in tonight_base],
                "tomorrow": [b.to_ha_dict() for b in tomorrow_base],
                "daily_plan_summary": "Maintained unoccupied baseline (heuristic fallback).",
            }
            continue

        modes = set(space.supported_hvac_modes)
        can_heat = bool(modes & {HVACMode.HEAT, HVACMode.HEAT_COOL})
        can_cool = bool(modes & {HVACMode.COOL, HVACMode.HEAT_COOL})

        tonight_blocks = [replace(b) for b in tonight_base]
        tomorrow_blocks = [replace(b) for b in tomorrow_base]
        reasons: list[str] = []

        # 1. Early morning recovery shift on frigid overnight lows
        if can_heat and overnight_min is not None and overnight_min <= 20.0:
            shift_target = 45 if overnight_min <= 5.0 else 30
            tomorrow_blocks, shifted = _shift_morning_warmup_earlier(
                tomorrow_blocks, shift_target
            )
            if shifted > 0:
                reasons.append(
                    f"shifted morning warm-up {shifted}m earlier for {overnight_min:.0f}°F overnight low"
                )

        # 2. Wind / storm operative chill offset on occupied blocks
        if can_heat and chill_delta_f > 0.0:
            tomorrow_blocks, boosted_tom = _apply_occupied_heat_offset(
                tomorrow_blocks, chill_delta_f
            )
            if boosted_tom:
                reasons.append(
                    f"added +{chill_delta_f:.0f}°F operative heat offset for cold/windy weather"
                )
        if can_heat and cold_and_windy_tonight:
            tonight_delta = min(
                guardrails.max_ai_delta_f,
                min(chill_delta_f, 1.0) if chill_delta_f > 0.0 else 1.0,
            )
            if tonight_delta > 0.0:
                tonight_blocks, boosted_tonight = _apply_occupied_heat_offset(
                    tonight_blocks, tonight_delta
                )
                if boosted_tonight and not (can_heat and chill_delta_f > 0.0):
                    reasons.append(
                        f"added +{tonight_delta:.0f}°F tonight operative heat offset for cold/windy conditions"
                    )

        # 3. Hot-weather pre-cooling shift
        if can_cool and day_max is not None and day_max >= 90.0:
            tomorrow_blocks, shifted_cool = _shift_precool_earlier(tomorrow_blocks, 30)
            if shifted_cool > 0:
                reasons.append(
                    f"started pre-cooling {shifted_cool}m earlier for {day_max:.0f}°F high"
                )

        if reasons:
            summary = f"Heuristic fallback: {'; '.join(reasons)}."
        else:
            summary = "Maintained baseline schedule (heuristic fallback)."

        spaces_out[space.space_id] = {
            "tonight_remaining": [b.to_ha_dict() for b in tonight_blocks],
            "tomorrow": [b.to_ha_dict() for b in tomorrow_blocks],
            "daily_plan_summary": summary,
        }

    return {"spaces": spaces_out}


def _needs_unoccupied_shift(
    current_blocks: list[ScheduleBlock],
    unoccupied_blocks: list[ScheduleBlock],
) -> bool:
    """Guess whether shifting to `unoccupied_blocks` would actually save energy.

    Heuristic guess: compares each active current block against the highest heat
    and lowest cool setpoint in `unoccupied_blocks` (+0.5°F margin) so an already
    set-back schedule is not pointlessly overwritten.
    """
    if not unoccupied_blocks or current_blocks == unoccupied_blocks:
        return False
    unocc_max_heat = max(
        (b.heat_to for b in unoccupied_blocks if b.heat_to is not None),
        default=None,
    )
    unocc_min_cool = min(
        (b.cool_to for b in unoccupied_blocks if b.cool_to is not None),
        default=None,
    )
    for blk in current_blocks:
        if blk.hvac_mode == HVACMode.OFF:
            continue
        if (
            blk.heat_to is not None
            and unocc_max_heat is not None
            and blk.heat_to > unocc_max_heat + 0.5
        ):
            return True
        if (
            blk.cool_to is not None
            and unocc_min_cool is not None
            and blk.cool_to < unocc_min_cool - 0.5
        ):
            return True
    return False


def build_heuristic_intraday_revision(
    context: IntradayPlanContext,
    guardrails: GuardrailConfig,
) -> dict[str, Any]:
    """Outage-only intraday fallback guessing occupancy intent without AI context.

    Ignores calendar notes, standing notebook guidance, and playbooks (which
    require an LLM). Guesses schedule mode purely from hard signals in order:
    1. Alarm armed away/vacation -> switch to unoccupied schedule.
    2. Alarm transitioning away -> home/disarmed -> restore `default_mode` baseline.
    3. Watch/presence/manual triggers -> guess occupied vs. vacant from dual-axis
       certainty thresholds (55/75 biased by `default_mode`) or raw live sensors
       when certainty is absent, never issuing `comfort_boost`.
    """
    del guardrails  # Clamping and deadband enforcement are handled by guardrails.py
    trig = context.trigger_event or {}
    trig_type = str(trig.get("type", "")).lower()
    trig_from = str(trig.get("from", "")).lower()
    trig_to = str(trig.get("to", trig.get("state", ""))).lower()
    alarm = str(context.current_alarm_state or "").lower()

    spaces_out: dict[str, Any] = {}
    for space in context.spaces:
        has_unocc = bool(space.unoccupied_remaining)
        curr = space.current_butler_remaining
        occ = space.occupied_remaining
        unocc = space.unoccupied_remaining

        has_sensors = bool(space.presence_sensors)
        any_on = any(
            is_entity_active(
                eid,
                str(v.get("state", "")),
                str(v.get("device_class") or "") or None,
            )
            for eid, v in space.presence_sensors.items()
        )
        vacancy_capable = [
            eid
            for eid, v in space.presence_sensors.items()
            if classify_entity_archetype(
                eid,
                str(v.get("device_class") or "") or None,
                str(v.get("profile") or "") or None,
            )
            in (
                SensorProfileKind.OCCUPANCY_SLOW,
                SensorProfileKind.MOTION_PIR,
                SensorProfileKind.PRESENCE_MMWAVE,
            )
        ]
        all_vacancy_off = (
            bool(vacancy_capable)
            and all(
                str(space.presence_sensors[eid].get("state", "")).strip().lower()
                == STATE_OFF
                and str(space.presence_sensors[eid].get("state", "")).strip().lower()
                not in INVALID_ENTITY_STATES
                for eid in vacancy_capable
            )
            and not any_on
        )

        updates: list[dict[str, Any]] | None = None
        explanation = "Maintained current schedule (heuristic fallback)."

        # 1. Alarm armed_away / armed_vacation (transition or steady state) -> unoccupied
        if alarm in AWAY_ALARM_STATES or (
            trig_type == TriggerType.ALARM_CHANGE and trig_to in AWAY_ALARM_STATES
        ):
            if has_unocc and curr != unocc:
                updates = [b.to_ha_dict() for b in unocc]
                explanation = (
                    "Alarm armed away; shifted to unoccupied schedule "
                    "(heuristic fallback)."
                )
            else:
                explanation = (
                    "Already on unoccupied schedule while armed away "
                    "(heuristic fallback)."
                )

        # 2. Alarm away -> disarmed / armed_home -> restore default_mode baseline
        elif (
            trig_type == TriggerType.ALARM_CHANGE
            and trig_from in AWAY_ALARM_STATES
            and trig_to in HOME_ALARM_STATES
        ):
            target = (
                occ if (space.default_mode == MODE_OCCUPIED or not has_unocc) else unocc
            )
            if curr != target:
                updates = [b.to_ha_dict() for b in target]
                explanation = (
                    f"Alarm disarmed from away; restored {space.default_mode} "
                    "schedule (heuristic fallback)."
                )
            else:
                explanation = (
                    f"Alarm disarmed; already on {space.default_mode} schedule "
                    "(heuristic fallback)."
                )

        # 3. Watch triggers, presence signals & manual checks (certainty + live sensors)
        elif trig_type in (
            TriggerType.WATCH_TRIGGERED,
            TriggerType.PRESENCE_CHANGE,
            TriggerType.MANUAL_INTRADAY,
        ):
            cert = space.occupancy_certainty
            cert_occ = int(cert.get("occupied", 0)) if isinstance(cert, dict) else 0
            cert_unocc = int(cert.get("unoccupied", 0)) if isinstance(cert, dict) else 0

            occ_threshold = 55 if space.default_mode == MODE_OCCUPIED else 75
            unocc_threshold = 55 if trig_type == TriggerType.WATCH_TRIGGERED else 75

            occupied_signal = (
                (cert is not None and cert_occ >= occ_threshold)
                or (cert is None and any_on)
                or (cert is None and not has_sensors and trig_to == STATE_ON)
            )
            vacant_signal = (
                (cert is not None and cert_unocc >= unocc_threshold and cert_occ < 50)
                or (cert is None and all_vacancy_off)
                or (cert is None and not has_sensors and trig_to == STATE_OFF)
            )

            if occupied_signal:
                if (has_unocc and curr == unocc) or not curr:
                    updates = [b.to_ha_dict() for b in occ]
                    explanation = (
                        "Presence detected; switched to occupied schedule "
                        "(heuristic fallback)."
                    )
                else:
                    explanation = (
                        "Presence active; preserved current occupied/planned schedule "
                        "(heuristic fallback)."
                    )
            elif vacant_signal:
                if has_unocc and _needs_unoccupied_shift(curr, unocc):
                    updates = [b.to_ha_dict() for b in unocc]
                    explanation = (
                        "Sustained vacancy detected; shifted to unoccupied schedule "
                        "(heuristic fallback)."
                    )
                else:
                    explanation = (
                        "Space vacant; already at setback/unoccupied level "
                        "(heuristic fallback)."
                    )

        spaces_out[space.space_id] = {
            "schedule_updates": updates,
            "comfort_boost": None,
            "intraday_explanation": explanation,
        }

    return {"spaces": spaces_out}
