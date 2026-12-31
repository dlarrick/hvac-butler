"""Deterministic 'Trust, but Verify' guardrails for AI-generated climate plans."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Any

from homeassistant.components.climate import HVACMode

from .const import (
    BUTLER_OVERRIDE_ID_PREFIX,
    DEFAULT_MAX_AI_DELTA_F,
    DEFAULT_MAX_COOL_TEMP,
    DEFAULT_MAX_HEAT_TEMP,
    DEFAULT_MIN_COOL_TEMP,
    DEFAULT_MIN_HEAT_TEMP,
    HEATING_REGIME_OUTDOOR_THRESHOLD_F,
    MAX_BUTLER_ROOM_OVERRIDE_DURATION_MINUTES,
    MIN_DEADBAND_F,
    ComfortBoostFeeling,
    RoomOccupancyOverride,
    RoomOverrideAction,
    RoomSelector,
)
from .schedule_utils import ScheduleBlock, parse_ha_blocks, slice_blocks_to_window
from .store_utils import serialize_dataclass


@dataclass(slots=True)
class GuardrailConfig:
    """Hard safety bounds and deviation limits applied to every AI plan."""

    min_heat_temp: float = DEFAULT_MIN_HEAT_TEMP
    max_heat_temp: float = DEFAULT_MAX_HEAT_TEMP
    min_cool_temp: float = DEFAULT_MIN_COOL_TEMP
    max_cool_temp: float = DEFAULT_MAX_COOL_TEMP
    min_deadband: float = MIN_DEADBAND_F
    max_ai_delta_f: float = DEFAULT_MAX_AI_DELTA_F

    def to_dict(self) -> dict[str, Any]:
        """Serialize guardrail safety bounds to a JSON-safe dict."""
        return serialize_dataclass(self)


@dataclass(slots=True)
class ValidationResult:
    """Output of guardrail validation for a space's time window."""

    blocks: list[ScheduleBlock]
    used_fallback: bool = False
    warnings: list[str] | None = None
    fallback_reason: str | None = None


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def _find_baseline_reference(
    block: ScheduleBlock, baseline_blocks: list[ScheduleBlock]
) -> ScheduleBlock | None:
    """Return the baseline block with the largest time overlap against `block`."""
    best: ScheduleBlock | None = None
    best_overlap = 0
    for base in baseline_blocks:
        overlap = min(block.end_min, base.end_min) - max(
            block.start_min, base.start_min
        )
        if overlap > best_overlap:
            best_overlap = overlap
            best = base
    return best


def _coerce_supported_mode(
    mode: str,
    baseline_ref: ScheduleBlock | None,
    supported_hvac_modes: set[str] | None,
    outdoor_temp_f: float | None,
    warnings: list[str],
) -> str:
    """Ensure the block's hvac_mode is supported by the target climate entity."""
    if not supported_hvac_modes or mode in supported_hvac_modes:
        return mode

    # Prefer the overlapping baseline block's mode if supported
    if baseline_ref and baseline_ref.hvac_mode in supported_hvac_modes:
        warnings.append(
            f"Coerced unsupported mode '{mode}' -> '{baseline_ref.hvac_mode}' (baseline)"
        )
        return baseline_ref.hvac_mode

    # Pick sensible fallback from supported modes based on regime
    is_heating_regime = (
        outdoor_temp_f is None or outdoor_temp_f < HEATING_REGIME_OUTDOOR_THRESHOLD_F
    )
    preference = (
        (HVACMode.HEAT_COOL, HVACMode.HEAT, HVACMode.COOL, HVACMode.OFF)
        if is_heating_regime
        else (HVACMode.HEAT_COOL, HVACMode.COOL, HVACMode.HEAT, HVACMode.OFF)
    )
    for candidate in preference:
        if candidate in supported_hvac_modes:
            warnings.append(f"Coerced unsupported mode '{mode}' -> '{candidate}'")
            return candidate
    return mode


def _compute_setpoint_envelope(
    reference_blocks: list[ScheduleBlock],
    max_ai_delta_f: float,
) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    """Compute allowed (heat_bounds, cool_bounds) from all configured setpoints ± delta."""
    heat_vals = [
        b.heat_to
        for b in reference_blocks
        if b.hvac_mode != HVACMode.OFF and b.heat_to is not None
    ]
    cool_vals = [
        b.cool_to
        for b in reference_blocks
        if b.hvac_mode != HVACMode.OFF and b.cool_to is not None
    ]
    heat_bounds = (
        (min(heat_vals) - max_ai_delta_f, max(heat_vals) + max_ai_delta_f)
        if heat_vals
        else None
    )
    cool_bounds = (
        (min(cool_vals) - max_ai_delta_f, max(cool_vals) + max_ai_delta_f)
        if cool_vals
        else None
    )
    return heat_bounds, cool_bounds


def _enforce_block_bounds(
    block: ScheduleBlock,
    baseline_ref: ScheduleBlock | None,
    config: GuardrailConfig,
    outdoor_temp_f: float | None,
    warnings: list[str],
    supported_hvac_modes: set[str] | None = None,
    heat_envelope: tuple[float, float] | None = None,
    cool_envelope: tuple[float, float] | None = None,
) -> ScheduleBlock:
    """Clamp delta vs space schedule envelope, enforce hard bounds, and apply directed deadband."""
    mode = _coerce_supported_mode(
        block.hvac_mode, baseline_ref, supported_hvac_modes, outdoor_temp_f, warnings
    )
    if mode == HVACMode.OFF:
        return ScheduleBlock(
            start_min=block.start_min,
            end_min=block.end_min,
            hvac_mode=HVACMode.OFF,
            heat_to=None,
            cool_to=None,
        )

    heat = block.heat_to
    cool = block.cool_to

    # Fill missing setpoint from baseline if needed
    if mode in (HVACMode.HEAT_COOL, HVACMode.HEAT) and heat is None:
        heat = (
            baseline_ref.heat_to
            if baseline_ref and baseline_ref.heat_to is not None
            else config.min_heat_temp
        )
    if mode in (HVACMode.HEAT_COOL, HVACMode.COOL) and cool is None:
        cool = (
            baseline_ref.cool_to
            if baseline_ref and baseline_ref.cool_to is not None
            else config.max_cool_temp
        )

    # Strip unused setpoint on single-mode entities
    if mode == HVACMode.HEAT:
        cool = None
    elif mode == HVACMode.COOL:
        heat = None

    # 1. Clamp deviation vs space's configured schedule envelope within +/- max_ai_delta_f
    if heat is not None and heat_envelope is not None:
        clamped_h = _clamp(heat, heat_envelope[0], heat_envelope[1])
        if clamped_h != heat:
            warnings.append(
                f"Clamped heat_to {heat:.1f} -> {clamped_h:.1f} (delta limit ±{config.max_ai_delta_f:.1f})"
            )
            heat = clamped_h
    if cool is not None and cool_envelope is not None:
        clamped_c = _clamp(cool, cool_envelope[0], cool_envelope[1])
        if clamped_c != cool:
            warnings.append(
                f"Clamped cool_to {cool:.1f} -> {clamped_c:.1f} (delta limit ±{config.max_ai_delta_f:.1f})"
            )
            cool = clamped_c

    # 2. Clamp to hard safety bounds
    if heat is not None:
        clamped_h = _clamp(heat, config.min_heat_temp, config.max_heat_temp)
        if clamped_h != heat:
            warnings.append(
                f"Clamped heat_to {heat:.1f} -> {clamped_h:.1f} (hard bounds)"
            )
            heat = clamped_h
    if cool is not None:
        clamped_c = _clamp(cool, config.min_cool_temp, config.max_cool_temp)
        if clamped_c != cool:
            warnings.append(
                f"Clamped cool_to {cool:.1f} -> {clamped_c:.1f} (hard bounds)"
            )
            cool = clamped_c

    # 3. Directed deadband enforcement for heat_cool
    if mode == HVACMode.HEAT_COOL and heat is not None and cool is not None:
        if cool - heat < config.min_deadband:
            is_heating_regime = (
                outdoor_temp_f is None
                or outdoor_temp_f < HEATING_REGIME_OUTDOOR_THRESHOLD_F
            )
            if is_heating_regime:
                # Cold outside: preserve AI heat_to, push cool_to upward
                cool = min(config.max_cool_temp, heat + config.min_deadband)
                if cool - heat < config.min_deadband:
                    heat = max(config.min_heat_temp, cool - config.min_deadband)
            else:
                # Warm outside: preserve AI cool_to, push heat_to downward
                heat = max(config.min_heat_temp, cool - config.min_deadband)
                if cool - heat < config.min_deadband:
                    cool = min(config.max_cool_temp, heat + config.min_deadband)
            warnings.append(
                f"Enforced {config.min_deadband:.1f}°F deadband -> heat={heat:.1f}, cool={cool:.1f}"
            )

    return ScheduleBlock(
        start_min=block.start_min,
        end_min=block.end_min,
        hvac_mode=mode,
        heat_to=round(heat, 1) if heat is not None else None,
        cool_to=round(cool, 1) if cool is not None else None,
    )


def validate_and_clamp_blocks(
    ai_raw_blocks: list[dict[str, Any]] | None,
    baseline_blocks: list[ScheduleBlock],
    window_start_min: int,
    window_end_min: int,
    config: GuardrailConfig,
    outdoor_temp_f: float | None = None,
    supported_hvac_modes: set[str] | None = None,
    reference_blocks: list[ScheduleBlock] | None = None,
) -> ValidationResult:
    """Validate AI-proposed schedule blocks; fall back cleanly to baseline on structural error."""
    baseline_window = slice_blocks_to_window(
        baseline_blocks, window_start_min, window_end_min
    )

    if not ai_raw_blocks:
        return ValidationResult(
            blocks=baseline_window,
            used_fallback=True,
            fallback_reason="AI returned empty or missing schedule blocks",
        )

    try:
        parsed = parse_ha_blocks(ai_raw_blocks)
    except (ValueError, KeyError, TypeError) as err:
        return ValidationResult(
            blocks=baseline_window,
            used_fallback=True,
            fallback_reason=f"Malformed AI schedule block: {err}",
        )

    # Structural check: exact contiguous coverage of [window_start_min, window_end_min] with no overlaps or gaps
    if parsed[0].start_min != window_start_min:
        return ValidationResult(
            blocks=baseline_window,
            used_fallback=True,
            fallback_reason=(
                f"AI blocks start at {parsed[0].start_min}m, expected {window_start_min}m"
            ),
        )
    if parsed[-1].end_min != window_end_min:
        return ValidationResult(
            blocks=baseline_window,
            used_fallback=True,
            fallback_reason=(
                f"AI blocks end at {parsed[-1].end_min}m, expected {window_end_min}m"
            ),
        )
    for prev, curr in itertools.pairwise(parsed):
        if curr.start_min < prev.end_min:
            return ValidationResult(
                blocks=baseline_window,
                used_fallback=True,
                fallback_reason=(
                    f"Overlapping AI blocks at {prev.end_min}m / {curr.start_min}m"
                ),
            )
        if curr.start_min > prev.end_min:
            return ValidationResult(
                blocks=baseline_window,
                used_fallback=True,
                fallback_reason=(
                    f"Gap in AI blocks between {prev.end_min}m and {curr.start_min}m"
                ),
            )

    envelope_source = (
        reference_blocks if reference_blocks is not None else baseline_blocks
    )
    heat_envelope, cool_envelope = _compute_setpoint_envelope(
        envelope_source, config.max_ai_delta_f
    )

    warnings: list[str] = []
    clamped: list[ScheduleBlock] = []
    for blk in parsed:
        ref = _find_baseline_reference(blk, baseline_window)
        clamped.append(
            _enforce_block_bounds(
                blk,
                ref,
                config,
                outdoor_temp_f,
                warnings,
                supported_hvac_modes,
                heat_envelope=heat_envelope,
                cool_envelope=cool_envelope,
            )
        )

    return ValidationResult(
        blocks=clamped,
        used_fallback=False,
        warnings=warnings or None,
    )


def validate_comfort_boost(raw_boost: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate and clamp an optional AI comfort_boost proposal."""
    if not raw_boost or not isinstance(raw_boost, dict):
        return None
    feeling = str(raw_boost.get("feeling", "")).lower()
    if feeling not in (ComfortBoostFeeling.TOO_COLD, ComfortBoostFeeling.TOO_HOT):
        return None
    raw_delta = raw_boost.get("delta_f", 2.0)
    raw_duration = raw_boost.get("duration_minutes", 60)
    if isinstance(raw_delta, bool) or isinstance(raw_duration, bool):
        return None
    try:
        delta_f = float(raw_delta)
        duration_f = float(raw_duration)
    except (ValueError, TypeError):
        return None
    if not (math.isfinite(delta_f) and math.isfinite(duration_f)):
        return None
    duration = int(duration_f)
    return {
        "feeling": feeling,
        "delta_f": round(_clamp(abs(delta_f), 0.5, 4.0), 1),
        "duration_minutes": int(_clamp(duration, 15, 180)),
        "decay": True,
    }


_FLOATING_ROOM_SELECTORS = frozenset(s.value for s in RoomSelector)
_OCCUPANCY_STATE_SELECTORS = frozenset(
    {RoomSelector.OCCUPIED.value, RoomSelector.UNOCCUPIED.value}
)


def is_valid_butler_override_id(raw_id: Any) -> str | None:
    """Validate a strict Butler-namespaced `override_id` (`butler:<non-empty-slug>`).

    No auto-prefixing or auto-generation: callers either omit `override_id` on `set`
    (anonymous TTL-only override) or supply an explicit `butler:<slug>` string.
    """
    if not isinstance(raw_id, str):
        return None
    cleaned = raw_id.strip()
    if len(cleaned) > 80 or not cleaned.startswith(BUTLER_OVERRIDE_ID_PREFIX):
        return None
    suffix = cleaned[len(BUTLER_OVERRIDE_ID_PREFIX) :].strip()
    if not suffix:
        return None
    return cleaned


def validate_room_override_action(
    raw_action: dict[str, Any] | None,
    *,
    valid_room_ids: set[str] | None = None,
    standby_room_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Validate and clamp a single Butler room override directive (`set` or `clear`)."""
    if not raw_action or not isinstance(raw_action, dict):
        return None
    verb = str(raw_action.get("action") or "").strip().lower()
    if verb == RoomOverrideAction.CLEAR.value:
        oid = is_valid_butler_override_id(raw_action.get("override_id"))
        if oid is None:
            return None
        return {"action": RoomOverrideAction.CLEAR.value, "override_id": oid}

    if verb != RoomOverrideAction.SET.value:
        return None

    raw_rooms = raw_action.get("rooms")
    if isinstance(raw_rooms, str):
        raw_rooms = [raw_rooms]
    if not isinstance(raw_rooms, list) or not raw_rooms:
        return None
    rooms: list[str] = []
    for item in raw_rooms:
        if not isinstance(item, str) or not item.strip():
            return None
        tok = item.strip()
        norm = tok.lower() if tok.lower() in _FLOATING_ROOM_SELECTORS else tok
        if (
            valid_room_ids is not None
            and norm not in _FLOATING_ROOM_SELECTORS
            and norm not in valid_room_ids
        ):
            return None
        if norm not in rooms:
            rooms.append(norm)
    if not rooms:
        return None

    occ: str | None = None
    raw_occ = raw_action.get("occupancy")
    if raw_occ is not None:
        occ_str = str(raw_occ).strip().lower()
        if occ_str not in {o.value for o in RoomOccupancyOverride}:
            return None
        if any(r in _OCCUPANCY_STATE_SELECTORS for r in rooms):
            return None
        occ = occ_str

    weight: float | None = None
    raw_weight = raw_action.get("weight")
    if raw_weight is not None:
        if isinstance(raw_weight, bool):
            return None
        try:
            w_val = float(raw_weight)
        except (ValueError, TypeError):
            return None
        if not math.isfinite(w_val):
            return None
        weight = round(_clamp(w_val, 0.0, 5.0), 2)

    targets_standby = RoomSelector.STANDBY.value in rooms or (
        standby_room_ids is not None and any(r in standby_room_ids for r in rooms)
    )
    if occ is None and weight is None and not targets_standby:
        return None

    raw_dur = raw_action.get("duration_minutes")
    if raw_dur is None or isinstance(raw_dur, bool):
        return None
    try:
        dur_val = float(raw_dur)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(dur_val) or dur_val <= 0:
        return None
    duration_minutes = int(
        _clamp(round(dur_val), 15, MAX_BUTLER_ROOM_OVERRIDE_DURATION_MINUTES)
    )

    oid: str | None = None
    raw_oid = raw_action.get("override_id")
    if raw_oid is not None:
        oid = is_valid_butler_override_id(raw_oid)
        if oid is None:
            return None

    out: dict[str, Any] = {
        "action": RoomOverrideAction.SET.value,
        "rooms": rooms,
        "duration_minutes": duration_minutes,
    }
    if oid is not None:
        out["override_id"] = oid
        out["replace"] = True
    if occ is not None:
        out["occupancy"] = occ
    if weight is not None:
        out["weight"] = weight
    raw_reason = raw_action.get("reason")
    if isinstance(raw_reason, str) and raw_reason.strip():
        out["reason"] = raw_reason.strip()[:160]
    return out
