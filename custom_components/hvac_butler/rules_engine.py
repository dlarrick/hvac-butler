"""Pure-Python deterministic Occupancy Combiner Engine & Action Decision Engine.

Zero Home Assistant runtime dependencies so evaluation, escalation gating,
and starter rule templates remain fast, deterministic, and easily testable
(and extractable into a standalone Python library once the schema stabilizes).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import DAYS_OF_WEEK, MODE_OCCUPIED, MODE_UNOCCUPIED

MAX_PREDICATE_DEPTH = 3

RULE_KIND_OCCUPANCY = "occupancy"
RULE_KIND_ACTION = "action"
VALID_RULE_KINDS = frozenset({RULE_KIND_OCCUPANCY, RULE_KIND_ACTION})

VALID_RULE_SOURCES = frozenset({"starter", "user_approved", "ai_proposed"})
VALID_PROPOSAL_OPERATIONS = frozenset({"add", "update", "delete"})
VALID_REVIEW_VERDICTS = frozenset({"approve", "revise", "skipped"})
VALID_ACTIONS = frozenset({"conform_schedule", "comfort_boost", "no_op", "escalate_ai"})
VALID_SCHEDULES = frozenset({"occupied", "unoccupied", "planned"})
VALID_COMBINATORS = frozenset({"all", "any", "not"})
VALID_LEAF_PREDICATES = frozenset(
    {
        "entity",
        "area_entities",
        "time_window",
        "alarm",
        "calendar_event",
        "space_certainty",
        "space_thermal",
    }
)

INVALID_ENTITY_STATES = frozenset({"unknown", "unavailable", "none", ""})
_DAY_ALIASES: dict[str, set[str]] = {
    "mon": {"monday"},
    "tue": {"tuesday"},
    "wed": {"wednesday"},
    "thu": {"thursday"},
    "fri": {"friday"},
    "sat": {"saturday"},
    "sun": {"sunday"},
    "weekday": {"monday", "tuesday", "wednesday", "thursday", "friday"},
    "weekdays": {"monday", "tuesday", "wednesday", "thursday", "friday"},
    "weekend": {"saturday", "sunday"},
    "weekends": {"saturday", "sunday"},
}
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_SUN_EVENT_RE = re.compile(r"^(sunrise|sunset)(?:([+-])(\d+)([mh]))?$", re.IGNORECASE)

# Anti-spam / anti-boiling-the-frog escalation defaults
DEFAULT_CERTAINTY_DELTA = 25
DEFAULT_SPACE_TEMP_DELTA_F = 2.0
DEFAULT_OUTSIDE_TEMP_DELTA_F = 5.0


class RuleSchemaError(ValueError):
    """Raised when a rule definition violates the strict schema contract."""


def _clamp_certainty(value: int) -> int:
    return max(0, min(100, int(value)))


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_str_list(val: Any) -> list[str]:
    if isinstance(val, str):
        return [val.lower()]
    if isinstance(val, (list, tuple, set)):
        return [str(v).lower() for v in val]
    return []


# ---------------------------------------------------------------------------
# Boolean Predicate Tree Grammar
# ---------------------------------------------------------------------------
# Every rule's `when` clause is a JSON-serializable boolean expression tree
# where each node is a single-key dict, nested up to MAX_PREDICATE_DEPTH (3):
#
# Combinator nodes:
#   {"all": [<node>, ...]}   -- logical AND (all child nodes must be True)
#   {"any": [<node>, ...]}   -- logical OR  (at least one child node True)
#   {"not": <node>}          -- logical NOT (negates child node)
#
# Leaf predicate nodes (each wraps a typed parameter dict):
#   {"entity": {
#       "id": "binary_sensor.ecobee_ff",
#       "in"?: ["on"], "not_in"?: ["off"],
#       "above"?: 50, "below"?: 10,
#       "for_minutes"?: 5,
#       "changed_to"?: ["on"], "changed_from"?: ["off"], "within_minutes"?: 15
#   }}
#   {"area_entities": {
#       "area": "living_room", "domain": "light",
#       "any_in"?: ["on"], "all_in"?: ["off"], "none_in"?: ["on"],
#       "exclude"?: ["light.nightlight"], "for_minutes"?: 2
#   }}
#   {"time_window": {
#       "after": "sunset-30m",   # "HH:MM" or "sunrise"/"sunset" ± Nm/Nh
#       "before": "23:30",       # wraps across midnight when after > before
#       "days"?: ["weekday"]     # optional day names / "weekday" / "weekend"
#   }}
#   {"alarm": {
#       "in"?: ["armed_away"], "not_in"?: ["armed_away"],
#       "for_minutes"?: 2,
#       "changed_to"?: ["disarmed"], "changed_from"?: ["armed_away"],
#       "within_minutes"?: 15
#   }}
#   {"calendar_event": {
#       "active": true, "playbook"?: "Bad Movie Night", "title_contains"?: "movie"
#   }}
#   {"space_certainty": {        # Action Decision Engine only
#       "space_id": "$space",
#       "occupied_gte"?: 70, "occupied_lte"?: 30,
#       "unoccupied_gte"?: 85, "unoccupied_lte"?: 30
#   }}
#   {"space_thermal": {          # Action Decision Engine only
#       "space_id": "$space",
#       "temp_below_target_gte"?: 1.5, "temp_above_target_gte"?: 1.5,
#       "outside_temp_lte"?: 32.0, "outside_temp_gte"?: 85.0,
#       "current_mode_in"?: ["unoccupied"], "default_mode_in"?: ["unoccupied"],
#       "has_unoccupied_schedule"?: true
#   }}
# ---------------------------------------------------------------------------


def validate_predicate(pred: Any, depth: int = 0) -> None:
    """Strictly validate a boolean predicate tree (max nesting depth 3)."""
    if depth > MAX_PREDICATE_DEPTH:
        raise RuleSchemaError(
            f"Predicate nesting exceeds maximum depth of {MAX_PREDICATE_DEPTH}"
        )
    if not isinstance(pred, dict) or len(pred) != 1:
        raise RuleSchemaError("Each predicate node must be a dict with exactly one key")

    key, val = next(iter(pred.items()))
    if key in VALID_COMBINATORS:
        if key in ("all", "any"):
            if not isinstance(val, list) or not val:
                raise RuleSchemaError(f"'{key}' predicate must be a non-empty list")
            for child in val:
                validate_predicate(child, depth + 1)
        else:  # "not"
            validate_predicate(val, depth + 1)
        return

    if key not in VALID_LEAF_PREDICATES:
        raise RuleSchemaError(f"Unknown predicate type: '{key}'")
    if not isinstance(val, dict):
        raise RuleSchemaError(f"Leaf predicate '{key}' must be a dict")

    if key == "entity":
        if not isinstance(val.get("id"), str) or not val["id"].strip():
            raise RuleSchemaError("entity predicate requires non-empty 'id'")
    elif key == "area_entities":
        if not isinstance(val.get("area"), str) or not val["area"].strip():
            raise RuleSchemaError("area_entities predicate requires non-empty 'area'")
        if not isinstance(val.get("domain"), str) or not val["domain"].strip():
            raise RuleSchemaError("area_entities predicate requires non-empty 'domain'")
        if not any(k in val for k in ("any_in", "all_in", "none_in")):
            raise RuleSchemaError(
                "area_entities predicate requires one of 'any_in', 'all_in', 'none_in'"
            )
    elif key == "time_window":
        if "after" not in val or "before" not in val:
            raise RuleSchemaError("time_window predicate requires 'after' and 'before'")
        for bound in ("after", "before"):
            raw = str(val[bound]).strip()
            if not (_CLOCK_RE.match(raw) or _SUN_EVENT_RE.match(raw)):
                raise RuleSchemaError(f"Invalid time_window '{bound}' value: '{raw}'")
    elif key == "calendar_event":
        if "active" not in val or not isinstance(val["active"], bool):
            raise RuleSchemaError("calendar_event predicate requires boolean 'active'")
    elif key in ("space_certainty", "space_thermal") and (
        not isinstance(val.get("space_id"), str) or not val["space_id"].strip()
    ):
        raise RuleSchemaError(f"{key} predicate requires 'space_id'")


# ---------------------------------------------------------------------------
# Rule Dataclasses
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class OccupancyEffect:
    """Occupancy Combiner Engine adjustments emitted when an OccupancyRule matches."""

    add_occupied: int = 0
    add_unoccupied: int = 0
    min_occupied: int | None = None
    max_occupied: int | None = None
    min_unoccupied: int | None = None
    max_unoccupied: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.add_occupied:
            out["add_occupied"] = self.add_occupied
        if self.add_unoccupied:
            out["add_unoccupied"] = self.add_unoccupied
        if self.min_occupied is not None:
            out["min_occupied"] = self.min_occupied
        if self.max_occupied is not None:
            out["max_occupied"] = self.max_occupied
        if self.min_unoccupied is not None:
            out["min_unoccupied"] = self.min_unoccupied
        if self.max_unoccupied is not None:
            out["max_unoccupied"] = self.max_unoccupied
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OccupancyEffect:
        if not isinstance(data, dict) or not data:
            raise RuleSchemaError("OccupancyRule 'effect' must be a non-empty dict")
        allowed = {
            "add_occupied",
            "add_unoccupied",
            "min_occupied",
            "max_occupied",
            "min_unoccupied",
            "max_unoccupied",
        }
        unknown = set(data) - allowed
        if unknown:
            raise RuleSchemaError(f"Unknown OccupancyEffect fields: {sorted(unknown)}")

        def _check_int(name: str, low: int, high: int) -> int | None:
            if name not in data or data[name] is None:
                return None
            val = data[name]
            if isinstance(val, bool) or not isinstance(val, int):
                raise RuleSchemaError(f"Effect '{name}' must be an integer")
            if val < low or val > high:
                raise RuleSchemaError(f"Effect '{name}' must be in [{low}, {high}]")
            return val

        return cls(
            add_occupied=_check_int("add_occupied", -100, 100) or 0,
            add_unoccupied=_check_int("add_unoccupied", -100, 100) or 0,
            min_occupied=_check_int("min_occupied", 0, 100),
            max_occupied=_check_int("max_occupied", 0, 100),
            min_unoccupied=_check_int("min_unoccupied", 0, 100),
            max_unoccupied=_check_int("max_unoccupied", 0, 100),
        )


@dataclass(slots=True)
class OccupancyRule:
    """Occupancy Combiner Engine rule contributing to a space's certainty scores."""

    id: str
    name: str
    space_id: str
    when: dict[str, Any]
    effect: OccupancyEffect
    priority: int = 50
    enabled: bool = True
    source: str = "user_approved"
    description: str = ""
    last_triggered_at: str | None = None
    last_outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "space_id": self.space_id,
            "priority": self.priority,
            "enabled": self.enabled,
            "source": self.source,
            "when": self.when,
            "effect": self.effect.to_dict(),
        }
        if self.description:
            out["description"] = self.description
        if self.last_triggered_at is not None:
            out["last_triggered_at"] = self.last_triggered_at
        if self.last_outcome is not None:
            out["last_outcome"] = self.last_outcome
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OccupancyRule:
        if not isinstance(data, dict):
            raise RuleSchemaError("OccupancyRule must be a dict")
        rule_id = str(data.get("id") or "").strip()
        name = str(data.get("name") or "").strip()
        space_id = str(data.get("space_id") or "").strip()
        if not rule_id or not name or not space_id:
            raise RuleSchemaError("OccupancyRule requires 'id', 'name', and 'space_id'")
        source = str(data.get("source") or "user_approved")
        if source not in VALID_RULE_SOURCES:
            raise RuleSchemaError(f"Invalid rule source: '{source}'")
        priority = data.get("priority", 50)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise RuleSchemaError("OccupancyRule 'priority' must be an integer")
        when = data.get("when")
        validate_predicate(when)
        effect = OccupancyEffect.from_dict(data.get("effect"))
        return cls(
            id=rule_id,
            name=name,
            space_id=space_id,
            priority=priority,
            enabled=bool(data.get("enabled", True)),
            source=source,
            when=when,
            effect=effect,
            description=str(data.get("description") or ""),
            last_triggered_at=data.get("last_triggered_at"),
            last_outcome=data.get("last_outcome"),
        )


@dataclass(slots=True)
class ActionSpec:
    """Action Decision Engine bounded action payload."""

    spaces: list[str]
    action: str
    schedule: str | None = None
    offset_f: float = 0.0
    comfort_boost_if_below_target_f: float | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "spaces": list(self.spaces),
            "action": self.action,
        }
        if self.schedule is not None:
            out["schedule"] = self.schedule
        if self.offset_f:
            out["offset_f"] = self.offset_f
        if self.comfort_boost_if_below_target_f is not None:
            out["comfort_boost_if_below_target_f"] = (
                self.comfort_boost_if_below_target_f
            )
        if self.reason:
            out["reason"] = self.reason
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionSpec:
        if not isinstance(data, dict):
            raise RuleSchemaError("ActionRule 'then' must be a dict")
        raw_spaces = data.get("spaces")
        if not isinstance(raw_spaces, list) or not raw_spaces:
            raise RuleSchemaError("ActionRule 'then.spaces' must be a non-empty list")
        spaces = [str(s).strip() for s in raw_spaces if str(s).strip()]
        if not spaces:
            raise RuleSchemaError("ActionRule 'then.spaces' must contain space IDs")
        action = str(data.get("action") or "").strip()
        if action not in VALID_ACTIONS:
            raise RuleSchemaError(f"Invalid action: '{action}'")
        schedule = data.get("schedule")
        if action == "conform_schedule":
            if schedule not in VALID_SCHEDULES:
                raise RuleSchemaError(
                    f"conform_schedule requires 'schedule' in {sorted(VALID_SCHEDULES)}"
                )
        elif schedule is not None and schedule not in VALID_SCHEDULES:
            raise RuleSchemaError(f"Invalid schedule: '{schedule}'")

        offset_f = _parse_float(data.get("offset_f", 0.0))
        if offset_f is None:
            raise RuleSchemaError("ActionSpec 'offset_f' must be numeric")
        boost_thresh = (
            _parse_float(data.get("comfort_boost_if_below_target_f"))
            if data.get("comfort_boost_if_below_target_f") is not None
            else None
        )
        if (
            data.get("comfort_boost_if_below_target_f") is not None
            and boost_thresh is None
        ):
            raise RuleSchemaError(
                "ActionSpec 'comfort_boost_if_below_target_f' must be numeric"
            )
        return cls(
            spaces=spaces,
            action=action,
            schedule=schedule,
            offset_f=offset_f,
            comfort_boost_if_below_target_f=boost_thresh,
            reason=str(data.get("reason") or ""),
        )


@dataclass(slots=True)
class ActionRule:
    """Action Decision Engine rule emitting a bounded action for one or more spaces."""

    id: str
    name: str
    when: dict[str, Any]
    then: ActionSpec
    priority: int = 50
    enabled: bool = True
    source: str = "user_approved"
    description: str = ""
    last_triggered_at: str | None = None
    last_outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "priority": self.priority,
            "enabled": self.enabled,
            "source": self.source,
            "when": self.when,
            "then": self.then.to_dict(),
        }
        if self.description:
            out["description"] = self.description
        if self.last_triggered_at is not None:
            out["last_triggered_at"] = self.last_triggered_at
        if self.last_outcome is not None:
            out["last_outcome"] = self.last_outcome
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionRule:
        if not isinstance(data, dict):
            raise RuleSchemaError("ActionRule must be a dict")
        rule_id = str(data.get("id") or "").strip()
        name = str(data.get("name") or "").strip()
        if not rule_id or not name:
            raise RuleSchemaError("ActionRule requires 'id' and 'name'")
        source = str(data.get("source") or "user_approved")
        if source not in VALID_RULE_SOURCES:
            raise RuleSchemaError(f"Invalid rule source: '{source}'")
        priority = data.get("priority", 50)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise RuleSchemaError("ActionRule 'priority' must be an integer")
        when = data.get("when")
        validate_predicate(when)
        then = ActionSpec.from_dict(data.get("then"))
        return cls(
            id=rule_id,
            name=name,
            priority=priority,
            enabled=bool(data.get("enabled", True)),
            source=source,
            when=when,
            then=then,
            description=str(data.get("description") or ""),
            last_triggered_at=data.get("last_triggered_at"),
            last_outcome=data.get("last_outcome"),
        )


# ---------------------------------------------------------------------------
# Runtime Snapshot Inputs & Outputs
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class EntitySnapshot:
    """Point-in-time state and recency metadata for a single HA entity."""

    entity_id: str
    state: str
    for_minutes: float = 0.0
    last_changed_to: str | None = None
    last_changed_from: str | None = None
    changed_minutes_ago: float | None = None
    numeric_value: float | None = None

    def __post_init__(self) -> None:
        if self.numeric_value is None:
            self.numeric_value = _parse_float(self.state)
        if self.changed_minutes_ago is None:
            self.changed_minutes_ago = self.for_minutes
        if self.last_changed_to is None:
            self.last_changed_to = self.state


@dataclass(slots=True)
class CalendarEventSnapshot:
    """Active/tracked Butler calendar event visible to both rule engines."""

    event_id: str
    summary: str
    playbook: str | None = None
    spaces: list[str] = field(default_factory=list)
    active: bool = True


@dataclass(slots=True)
class SpaceThermalSnapshot:
    """Thermal and schedule-mode context for a single space."""

    space_id: str
    current_temp_f: float | None = None
    target_heat_f: float | None = None
    target_cool_f: float | None = None
    current_mode: str = "planned"  # "occupied" | "unoccupied" | "planned"
    default_mode: str = MODE_OCCUPIED
    has_unoccupied_schedule: bool = False
    schedule_block_key: str = ""

    @property
    def temp_below_target_f(self) -> float | None:
        if self.current_temp_f is None or self.target_heat_f is None:
            return None
        return max(0.0, self.target_heat_f - self.current_temp_f)

    @property
    def temp_above_target_f(self) -> float | None:
        if self.current_temp_f is None or self.target_cool_f is None:
            return None
        return max(0.0, self.current_temp_f - self.target_cool_f)


@dataclass(slots=True)
class EvaluationContext:
    """Complete pure-Python snapshot evaluated by both rule engines."""

    now: datetime
    sunrise: datetime | None = None
    sunset: datetime | None = None
    alarm: EntitySnapshot | None = None
    outside_temp_f: float | None = None
    entities: dict[str, EntitySnapshot] = field(default_factory=dict)
    # area_id -> { domain -> [entity_id, ...] }
    area_entities: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    calendar_events: list[CalendarEventSnapshot] = field(default_factory=list)
    spaces: dict[str, SpaceThermalSnapshot] = field(default_factory=dict)
    trigger_event: str = ""


@dataclass(slots=True)
class SpaceCertainty:
    """Occupancy Combiner Engine output for a single space."""

    space_id: str
    occupied: int
    unoccupied: int
    matched_rules: list[str] = field(default_factory=list)
    matched_rule_names: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_id": self.space_id,
            "occupied": self.occupied,
            "unoccupied": self.unoccupied,
            "matched_rules": list(self.matched_rules),
            "matched_rule_names": list(self.matched_rule_names),
        }


@dataclass(slots=True)
class SpaceActionDecision:
    """Action Decision Engine output for a single space."""

    space_id: str
    action: str  # "conform_schedule" | "comfort_boost" | "no_op" | "escalate_ai"
    schedule: str | None = None
    offset_f: float = 0.0
    request_comfort_boost: bool = False
    matched_rule_id: str | None = None
    matched_rule_name: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_id": self.space_id,
            "action": self.action,
            "schedule": self.schedule,
            "offset_f": self.offset_f,
            "request_comfort_boost": self.request_comfort_boost,
            "matched_rule_id": self.matched_rule_id,
            "matched_rule_name": self.matched_rule_name,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# Predicate Evaluation
# ---------------------------------------------------------------------------


def _resolve_time_anchor(raw: str, ctx: EvaluationContext) -> datetime | None:
    """Resolve 'HH:MM' or 'sunrise'/'sunset' ± offset onto ctx.now's calendar date.

    Examples:
        "23:30"       -> today at 23:30
        "sunset-30m"  -> 30 minutes before today's sunset
        "sunrise+1h"  -> 1 hour after today's sunrise
    """
    text = raw.strip()
    m_clock = _CLOCK_RE.match(text)
    if m_clock:
        hour = int(m_clock.group(1))
        minute = int(m_clock.group(2))
        if hour == 24 and minute == 0:
            return ctx.now.replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(days=1)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return ctx.now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    m_sun = _SUN_EVENT_RE.match(text)
    if m_sun:
        anchor_name = m_sun.group(1).lower()
        base = ctx.sunrise if anchor_name == "sunrise" else ctx.sunset
        if base is None:
            return None
        resolved = ctx.now.replace(
            hour=base.hour, minute=base.minute, second=base.second, microsecond=0
        )
        sign = m_sun.group(2)
        if sign:
            amount = int(m_sun.group(3))
            unit = m_sun.group(4).lower()
            delta = (
                timedelta(hours=amount) if unit == "h" else timedelta(minutes=amount)
            )
            resolved = resolved + delta if sign == "+" else resolved - delta
        return resolved
    return None


def _eval_entity_snapshot(snap: EntitySnapshot | None, spec: dict[str, Any]) -> bool:
    """Evaluate state, numeric, duration, and transition checks on an entity or alarm.

    Examples:
        {"id": "sensor.tv_power", "above": 40, "for_minutes": 3}
        {"in": ["armed_away"]}
        {"changed_to": ["disarmed"], "changed_from": ["armed_away"], "within_minutes": 15}
    """
    if snap is None:
        return False

    state_low = snap.state.lower()
    is_invalid = state_low in INVALID_ENTITY_STATES

    if "in" in spec:
        allowed = _normalize_str_list(spec["in"])
        if state_low not in allowed:
            return False
    elif is_invalid and any(k in spec for k in ("not_in", "above", "below")):
        # Fail closed on unavailable/unknown sensors for negations and thresholds
        return False

    if "not_in" in spec:
        disallowed = _normalize_str_list(spec["not_in"])
        if state_low in disallowed:
            return False

    if "above" in spec:
        thresh = _parse_float(spec["above"])
        if thresh is None or snap.numeric_value is None or snap.numeric_value <= thresh:
            return False

    if "below" in spec:
        thresh = _parse_float(spec["below"])
        if thresh is None or snap.numeric_value is None or snap.numeric_value >= thresh:
            return False

    if "for_minutes" in spec:
        req_min = _parse_float(spec["for_minutes"])
        if req_min is None or snap.for_minutes < req_min:
            return False

    if "changed_to" in spec:
        targets = _normalize_str_list(spec["changed_to"])
        actual = (snap.last_changed_to or "").lower()
        if actual not in targets:
            return False

    if "changed_from" in spec:
        sources = _normalize_str_list(spec["changed_from"])
        actual = (snap.last_changed_from or "").lower()
        if actual not in sources:
            return False

    if "within_minutes" in spec:
        max_min = _parse_float(spec["within_minutes"])
        if (
            max_min is None
            or snap.changed_minutes_ago is None
            or snap.changed_minutes_ago > max_min
        ):
            return False

    return True


def _eval_area_entities(spec: dict[str, Any], ctx: EvaluationContext) -> bool:
    """Evaluate a state condition across all non-excluded entities of a domain in an HA Area.

    Example:
        {"area": "living_room", "domain": "light", "any_in": ["on"],
         "exclude": ["light.living_room_nightlight"], "for_minutes": 2}
    """
    area = str(spec["area"]).strip()
    domain = str(spec["domain"]).strip().lower()
    exclude = {str(e).strip().lower() for e in (spec.get("exclude") or [])}
    req_for_min = _parse_float(spec["for_minutes"]) if "for_minutes" in spec else None

    candidate_ids = ctx.area_entities.get(area, {}).get(domain, [])
    snapshots: list[EntitySnapshot] = []
    for eid in candidate_ids:
        if eid.lower() in exclude:
            continue
        snap = ctx.entities.get(eid)
        if snap is None or snap.state.lower() in INVALID_ENTITY_STATES:
            continue
        snapshots.append(snap)

    if not snapshots:
        return False

    if "any_in" in spec:
        targets = _normalize_str_list(spec["any_in"])
        if not any(
            s.state.lower() in targets
            and (req_for_min is None or s.for_minutes >= req_for_min)
            for s in snapshots
        ):
            return False

    if "all_in" in spec:
        targets = _normalize_str_list(spec["all_in"])
        if not all(
            s.state.lower() in targets
            and (req_for_min is None or s.for_minutes >= req_for_min)
            for s in snapshots
        ):
            return False

    if "none_in" in spec:
        disallowed = _normalize_str_list(spec["none_in"])
        if not all(
            s.state.lower() not in disallowed
            and (req_for_min is None or s.for_minutes >= req_for_min)
            for s in snapshots
        ):
            return False

    return True


def _eval_time_window(spec: dict[str, Any], ctx: EvaluationContext) -> bool:
    """Evaluate whether ctx.now falls inside [after, before) on optional days.

    Examples:
        {"after": "sunset-30m", "before": "23:30"}
        {"after": "22:00", "before": "06:00", "days": ["weekday"]}
    """
    if spec.get("days"):
        allowed_days: set[str] = set()
        for d in spec["days"]:
            key = str(d).strip().lower()
            if key in _DAY_ALIASES:
                allowed_days.update(_DAY_ALIASES[key])
            else:
                allowed_days.add(key)
        today_name = DAYS_OF_WEEK[ctx.now.weekday()]
        if today_name not in allowed_days:
            return False

    after_dt = _resolve_time_anchor(str(spec["after"]), ctx)
    before_dt = _resolve_time_anchor(str(spec["before"]), ctx)
    if after_dt is None or before_dt is None:
        return False

    now = ctx.now
    if after_dt <= before_dt:
        return after_dt <= now < before_dt
    # Midnight wrap-around (e.g., 22:00 -> 06:00)
    return now >= after_dt or now < before_dt


def _eval_calendar_event(
    spec: dict[str, Any], ctx: EvaluationContext, current_space_id: str | None
) -> bool:
    """Check whether a matching Butler calendar event is currently active (or inactive).

    Example:
        {"active": True, "playbook": "Bad Movie Night"}
    """
    want_active = bool(spec["active"])
    playbook_filter = (
        str(spec["playbook"]).strip().lower() if spec.get("playbook") else None
    )
    title_filter = (
        str(spec["title_contains"]).strip().lower()
        if spec.get("title_contains")
        else None
    )

    matched_active = False
    for ev in ctx.calendar_events:
        if not ev.active:
            continue
        if current_space_id and ev.spaces and current_space_id not in ev.spaces:
            continue
        if playbook_filter and (ev.playbook or "").strip().lower() != playbook_filter:
            continue
        if title_filter and title_filter not in ev.summary.lower():
            continue
        matched_active = True
        break

    return matched_active if want_active else not matched_active


def _eval_space_certainty(
    spec: dict[str, Any],
    certainties: dict[str, SpaceCertainty] | None,
    current_space_id: str | None,
) -> bool:
    """Check Occupancy Combiner Engine certainty thresholds for a space.

    Example:
        {"space_id": "$space", "occupied_gte": 70, "unoccupied_lte": 30}
    """
    if certainties is None:
        return False
    target_space = str(spec["space_id"])
    if target_space == "$space":
        if not current_space_id:
            return False
        target_space = current_space_id

    cert = certainties.get(target_space)
    if cert is None:
        return False

    if "occupied_gte" in spec and cert.occupied < int(spec["occupied_gte"]):
        return False
    if "occupied_lte" in spec and cert.occupied > int(spec["occupied_lte"]):
        return False
    if "unoccupied_gte" in spec and cert.unoccupied < int(spec["unoccupied_gte"]):
        return False
    return not (
        "unoccupied_lte" in spec and cert.unoccupied > int(spec["unoccupied_lte"])
    )


def _eval_space_thermal(
    spec: dict[str, Any],
    ctx: EvaluationContext,
    current_space_id: str | None,
) -> bool:
    """Check space temperature drift, outdoor temp, or current/default schedule mode.

    Example:
        {"space_id": "$space", "current_mode_in": ["unoccupied"], "temp_below_target_gte": 1.5}
    """
    target_space = str(spec["space_id"])
    if target_space == "$space":
        if not current_space_id:
            return False
        target_space = current_space_id

    thermal = ctx.spaces.get(target_space)
    if thermal is None:
        return False

    if "temp_below_target_gte" in spec:
        thresh = _parse_float(spec["temp_below_target_gte"])
        if (
            thresh is None
            or thermal.temp_below_target_f is None
            or thermal.temp_below_target_f < thresh
        ):
            return False

    if "temp_above_target_gte" in spec:
        thresh = _parse_float(spec["temp_above_target_gte"])
        if (
            thresh is None
            or thermal.temp_above_target_f is None
            or thermal.temp_above_target_f < thresh
        ):
            return False

    if "outside_temp_lte" in spec:
        thresh = _parse_float(spec["outside_temp_lte"])
        if thresh is None or ctx.outside_temp_f is None or ctx.outside_temp_f > thresh:
            return False

    if "outside_temp_gte" in spec:
        thresh = _parse_float(spec["outside_temp_gte"])
        if thresh is None or ctx.outside_temp_f is None or ctx.outside_temp_f < thresh:
            return False

    if (
        "current_mode_in" in spec
        and thermal.current_mode.lower()
        not in _normalize_str_list(spec["current_mode_in"])
    ):
        return False

    if (
        "default_mode_in" in spec
        and thermal.default_mode.lower()
        not in _normalize_str_list(spec["default_mode_in"])
    ):
        return False

    return not (
        "has_unoccupied_schedule" in spec
        and thermal.has_unoccupied_schedule is not bool(spec["has_unoccupied_schedule"])
    )


def evaluate_predicate(
    pred: dict[str, Any],
    ctx: EvaluationContext,
    *,
    current_space_id: str | None = None,
    certainties: dict[str, SpaceCertainty] | None = None,
) -> bool:
    """Recursively evaluate a validated boolean predicate tree against ctx.

    Example:
        {"all": [
            {"time_window": {"after": "sunset-30m", "before": "23:30"}},
            {"area_entities": {"area": "living_room", "domain": "light", "any_in": ["on"]}}
        ]}
    """
    key, val = next(iter(pred.items()))
    if key == "all":
        return all(
            evaluate_predicate(
                child,
                ctx,
                current_space_id=current_space_id,
                certainties=certainties,
            )
            for child in val
        )
    if key == "any":
        return any(
            evaluate_predicate(
                child,
                ctx,
                current_space_id=current_space_id,
                certainties=certainties,
            )
            for child in val
        )
    if key == "not":
        return not evaluate_predicate(
            val,
            ctx,
            current_space_id=current_space_id,
            certainties=certainties,
        )

    if key == "entity":
        return _eval_entity_snapshot(ctx.entities.get(val["id"]), val)
    if key == "area_entities":
        return _eval_area_entities(val, ctx)
    if key == "time_window":
        return _eval_time_window(val, ctx)
    if key == "alarm":
        return _eval_entity_snapshot(ctx.alarm, val)
    if key == "calendar_event":
        return _eval_calendar_event(val, ctx, current_space_id)
    if key == "space_certainty":
        return _eval_space_certainty(val, certainties, current_space_id)
    if key == "space_thermal":
        return _eval_space_thermal(val, ctx, current_space_id)
    return False


# ---------------------------------------------------------------------------
# Occupancy Combiner Engine
# ---------------------------------------------------------------------------


def evaluate_occupancy(
    rules: list[OccupancyRule],
    ctx: EvaluationContext,
) -> dict[str, SpaceCertainty]:
    """Run the Occupancy Combiner Engine to score each space's occupancy evidence.

    Each space produces two independent 0..100 certainty scores:
    `(certainty_occupied, certainty_unoccupied)`. Tracking both axes separately
    distinguishes unknown/ambiguous `(low, low)` from contradictory evidence
    `(high, high)` (e.g., all phones away while TV is on -> AI escalation).

    Evaluation per space:
    1. Initialize `certainty_occupied = 0` and `certainty_unoccupied = 0`.
    2. Match all enabled rules targeting the space (or '$space'/'*').
    3. Apply additive effects (`add_occupied`, `add_unoccupied`) in ascending
       priority order, clamping each score to [0, 100].
    4. Apply floor/cap effects (`min_*`, `max_*`) in ascending priority order so
       the highest-priority rule (e.g., priority-100 `armed_away`) always wins.
    """
    results: dict[str, SpaceCertainty] = {}
    enabled_rules = [r for r in rules if r.enabled]

    for space_id in ctx.spaces:
        applicable = [
            r for r in enabled_rules if r.space_id in (space_id, "$space", "*")
        ]
        # Sort ascending by priority (tie-break by id for determinism)
        applicable.sort(key=lambda r: (r.priority, r.id))

        matched: list[OccupancyRule] = [
            r
            for r in applicable
            if evaluate_predicate(r.when, ctx, current_space_id=space_id)
        ]

        occ = 0
        unocc = 0

        # Phase 1: Additive effects
        for rule in matched:
            if rule.effect.add_occupied:
                occ = _clamp_certainty(occ + rule.effect.add_occupied)
            if rule.effect.add_unoccupied:
                unocc = _clamp_certainty(unocc + rule.effect.add_unoccupied)

        # Phase 2: Floor/cap effects (highest priority runs last and wins)
        for rule in matched:
            eff = rule.effect
            if eff.min_occupied is not None:
                occ = max(occ, eff.min_occupied)
            if eff.max_occupied is not None:
                occ = min(occ, eff.max_occupied)
            if eff.min_unoccupied is not None:
                unocc = max(unocc, eff.min_unoccupied)
            if eff.max_unoccupied is not None:
                unocc = min(unocc, eff.max_unoccupied)
            occ = _clamp_certainty(occ)
            unocc = _clamp_certainty(unocc)

        results[space_id] = SpaceCertainty(
            space_id=space_id,
            occupied=occ,
            unoccupied=unocc,
            matched_rules=[r.id for r in matched],
            matched_rule_names=[r.name for r in matched],
        )

    return results


# ---------------------------------------------------------------------------
# Action Decision Engine
# ---------------------------------------------------------------------------


def evaluate_actions(
    rules: list[ActionRule],
    ctx: EvaluationContext,
    certainties: dict[str, SpaceCertainty],
) -> dict[str, SpaceActionDecision]:
    """Run the Action Decision Engine ordered by priority descending; first match wins."""
    enabled_rules = sorted(
        (r for r in rules if r.enabled),
        key=lambda r: (-r.priority, r.id),
    )

    decisions: dict[str, SpaceActionDecision] = {}
    for space_id in ctx.spaces:
        matched_decision: SpaceActionDecision | None = None
        for rule in enabled_rules:
            targets_space = "$space" in rule.then.spaces or space_id in rule.then.spaces
            if not targets_space:
                continue
            if not evaluate_predicate(
                rule.when,
                ctx,
                current_space_id=space_id,
                certainties=certainties,
            ):
                continue

            request_boost = False
            if (
                rule.then.action == "conform_schedule"
                and rule.then.comfort_boost_if_below_target_f is not None
            ):
                thermal = ctx.spaces.get(space_id)
                if (
                    thermal is not None
                    and thermal.temp_below_target_f is not None
                    and thermal.temp_below_target_f
                    >= rule.then.comfort_boost_if_below_target_f
                ):
                    request_boost = True

            matched_decision = SpaceActionDecision(
                space_id=space_id,
                action=rule.then.action,
                schedule=rule.then.schedule,
                offset_f=rule.then.offset_f,
                request_comfort_boost=request_boost,
                matched_rule_id=rule.id,
                matched_rule_name=rule.name,
                reason=rule.then.reason or rule.name,
            )
            break

        if matched_decision is None:
            matched_decision = SpaceActionDecision(
                space_id=space_id,
                action="escalate_ai",
                matched_rule_id=None,
                matched_rule_name="fallback_escalate_ai",
                reason="No deterministic action rule matched",
            )
        decisions[space_id] = matched_decision

    return decisions


# ---------------------------------------------------------------------------
# Anti-Spam & Anti-Boiling-the-Frog Escalation Guard
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class SpaceAISnapshot:
    """Per-space state anchored at the last Intraday AI evaluation."""

    certainty_occupied: int
    certainty_unoccupied: int
    space_temp_f: float | None
    active_calendar_ids: tuple[str, ...] = ()
    schedule_block_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "certainty_occupied": self.certainty_occupied,
            "certainty_unoccupied": self.certainty_unoccupied,
            "space_temp_f": self.space_temp_f,
            "active_calendar_ids": list(self.active_calendar_ids),
            "schedule_block_key": self.schedule_block_key,
        }


@dataclass(slots=True)
class LastAISnapshot:
    """Whole-house + per-space fingerprint recorded on each Intraday AI invocation."""

    alarm_state: str
    outside_temp_f: float | None
    spaces: dict[str, SpaceAISnapshot] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "alarm_state": self.alarm_state,
            "outside_temp_f": self.outside_temp_f,
            "spaces": {sid: s.to_dict() for sid, s in self.spaces.items()},
        }


@dataclass(slots=True)
class EscalationCheckResult:
    """Outcome of comparing the current snapshot against LastAISnapshot."""

    should_escalate: bool
    reasons: list[str] = field(default_factory=list)


def build_ai_snapshot(
    ctx: EvaluationContext,
    certainties: dict[str, SpaceCertainty],
) -> LastAISnapshot:
    """Construct a LastAISnapshot from the current context and Occupancy Combiner output."""
    alarm_state = ctx.alarm.state.lower() if ctx.alarm is not None else "none"
    space_snaps: dict[str, SpaceAISnapshot] = {}

    for space_id, thermal in ctx.spaces.items():
        cert = certainties.get(space_id)
        active_cal_ids = tuple(
            sorted(
                ev.event_id
                for ev in ctx.calendar_events
                if ev.active and (not ev.spaces or space_id in ev.spaces)
            )
        )
        space_snaps[space_id] = SpaceAISnapshot(
            certainty_occupied=cert.occupied if cert else 0,
            certainty_unoccupied=cert.unoccupied if cert else 0,
            space_temp_f=thermal.current_temp_f,
            active_calendar_ids=active_cal_ids,
            schedule_block_key=thermal.schedule_block_key,
        )

    return LastAISnapshot(
        alarm_state=alarm_state,
        outside_temp_f=ctx.outside_temp_f,
        spaces=space_snaps,
    )


def should_escalate_ai(
    current: LastAISnapshot,
    last: LastAISnapshot | None,
    *,
    target_space_ids: list[str] | None = None,
    certainty_delta: int = DEFAULT_CERTAINTY_DELTA,
    space_temp_delta_f: float = DEFAULT_SPACE_TEMP_DELTA_F,
    outside_temp_delta_f: float = DEFAULT_OUTSIDE_TEMP_DELTA_F,
) -> EscalationCheckResult:
    """Return whether an escalate_ai outcome differs substantially from last AI call."""
    if last is None:
        return EscalationCheckResult(True, ["initial_ai_evaluation"])

    reasons: list[str] = []

    if current.alarm_state != last.alarm_state:
        reasons.append(f"alarm_changed:{last.alarm_state}->{current.alarm_state}")

    if (
        current.outside_temp_f is not None
        and last.outside_temp_f is not None
        and abs(current.outside_temp_f - last.outside_temp_f) >= outside_temp_delta_f
    ):
        reasons.append(
            f"outside_temp_drift:{last.outside_temp_f:.1f}->{current.outside_temp_f:.1f}"
        )

    check_spaces = (
        target_space_ids
        if target_space_ids is not None
        else list(current.spaces.keys())
    )
    for space_id in check_spaces:
        cur_s = current.spaces.get(space_id)
        prev_s = last.spaces.get(space_id)
        if cur_s is None:
            continue
        if prev_s is None:
            reasons.append(f"{space_id}:new_space")
            continue
        if cur_s.active_calendar_ids != prev_s.active_calendar_ids:
            reasons.append(f"{space_id}:calendar_boundary")
        if cur_s.schedule_block_key != prev_s.schedule_block_key:
            reasons.append(f"{space_id}:schedule_block_changed")
        if abs(cur_s.certainty_occupied - prev_s.certainty_occupied) >= certainty_delta:
            reasons.append(
                f"{space_id}:occupied_certainty_shift:"
                f"{prev_s.certainty_occupied}->{cur_s.certainty_occupied}"
            )
        if (
            abs(cur_s.certainty_unoccupied - prev_s.certainty_unoccupied)
            >= certainty_delta
        ):
            reasons.append(
                f"{space_id}:unoccupied_certainty_shift:"
                f"{prev_s.certainty_unoccupied}->{cur_s.certainty_unoccupied}"
            )
        if (
            cur_s.space_temp_f is not None
            and prev_s.space_temp_f is not None
            and abs(cur_s.space_temp_f - prev_s.space_temp_f) >= space_temp_delta_f
        ):
            reasons.append(
                f"{space_id}:temp_drift:"
                f"{prev_s.space_temp_f:.1f}->{cur_s.space_temp_f:.1f}"
            )

    return EscalationCheckResult(bool(reasons), reasons)


# ---------------------------------------------------------------------------
# Tunable Starter Rule Toolbox
# ---------------------------------------------------------------------------
# Calibrated rule templates for the Occupancy Combiner Engine and Action
# Decision Engine. Butler or initial onboarding can instantiate templates from
# this toolbox as needed (for example, on first setup or during a House Tour);
# once instantiated into RulesStore, every rule is an ordinary entry that the
# homeowner or Butler can inspect, tune, or delete.


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def build_starter_rules(
    spaces_config: dict[str, dict[str, Any]],
    alarm_entity: str | None = None,
    sensor_kinds: dict[str, str] | None = None,
) -> tuple[list[OccupancyRule], list[ActionRule]]:
    """Build editable starter rule templates for the given spaces and alarm.

    `sensor_kinds` optionally maps entity_id to one of:
    'occupancy_slow' (default for binary_sensor), 'motion_pir',
    'presence_mmwave', or 'supplemental' (default for light/switch/media_player).
    """
    occ_rules: list[OccupancyRule] = []
    kinds = sensor_kinds or {}

    if alarm_entity:
        # Priority 100: armed_away overrides everything across all spaces
        occ_rules.append(
            OccupancyRule(
                id="starter_alarm_armed_away",
                name="Alarm armed away marks all spaces unoccupied",
                space_id="$space",
                priority=100,
                source="starter",
                description="Whole-house armed_away overrides interior sensor state.",
                when={"alarm": {"in": ["armed_away"]}},
                effect=OccupancyEffect(min_unoccupied=95, max_occupied=5),
            )
        )
        # Alarm arrival lag: disarming from armed_away restores normally-occupied spaces
        for space_id, scfg in spaces_config.items():
            if scfg.get("default_mode", MODE_OCCUPIED) == MODE_OCCUPIED:
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{_slug(space_id)}_alarm_arrival",
                        name=f"Alarm disarmed restores {space_id} baseline",
                        space_id=space_id,
                        priority=80,
                        source="starter",
                        description=(
                            "Prevents pre-arrival interior sensor vacancy from holding "
                            "normally-occupied spaces back when arriving home."
                        ),
                        when={
                            "alarm": {
                                "changed_to": ["disarmed", "armed_home"],
                                "changed_from": ["armed_away"],
                                "within_minutes": 15,
                            }
                        },
                        effect=OccupancyEffect(min_occupied=75, max_unoccupied=25),
                    )
                )

    for space_id, scfg in spaces_config.items():
        sensors = list(scfg.get("presence_sensors") or [])
        for eid in sensors:
            domain = eid.split(".", 1)[0].lower() if "." in eid else ""
            default_kind = (
                "supplemental"
                if domain in ("light", "switch", "media_player")
                else "occupancy_slow"
            )
            kind = kinds.get(eid, default_kind)
            eslug = _slug(eid)
            sslug = _slug(space_id)

            if kind == "supplemental":
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_active",
                        name=f"{eid} active indicates {space_id} occupied",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={
                            "entity": {
                                "id": eid,
                                "in": ["on", "playing"],
                                "for_minutes": 1,
                            }
                        },
                        effect=OccupancyEffect(add_occupied=60),
                    )
                )
            elif kind == "presence_mmwave":
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_on",
                        name=f"mmWave {eid} detects presence in {space_id}",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["on"], "for_minutes": 1}},
                        effect=OccupancyEffect(add_occupied=85),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_off",
                        name=f"mmWave {eid} clear in {space_id}",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["off"], "for_minutes": 10}},
                        effect=OccupancyEffect(add_unoccupied=85),
                    )
                )
            elif kind == "motion_pir":
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_motion",
                        name=f"PIR {eid} recent motion in {space_id}",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={
                            "any": [
                                {"entity": {"id": eid, "in": ["on"]}},
                                {
                                    "entity": {
                                        "id": eid,
                                        "changed_to": ["on"],
                                        "within_minutes": 5,
                                    }
                                },
                            ]
                        },
                        effect=OccupancyEffect(add_occupied=50),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_sustained",
                        name=f"PIR {eid} sustained motion in {space_id}",
                        space_id=space_id,
                        priority=45,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["on"], "for_minutes": 10}},
                        effect=OccupancyEffect(add_occupied=35),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_clear_15m",
                        name=f"PIR {eid} quiet 15m in {space_id}",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["off"], "for_minutes": 15}},
                        effect=OccupancyEffect(add_unoccupied=60),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_clear_30m",
                        name=f"PIR {eid} quiet 30m in {space_id}",
                        space_id=space_id,
                        priority=45,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["off"], "for_minutes": 30}},
                        effect=OccupancyEffect(add_unoccupied=25),
                    )
                )
            else:
                # occupancy_slow (Ecobee-calibrated: 1-2m on, ~30m latch)
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_on_initial",
                        name=f"{eid} occupied in {space_id}",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["on"]}},
                        effect=OccupancyEffect(add_occupied=50),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_on_sustained",
                        name=f"{eid} sustained occupied (>=35m) in {space_id}",
                        space_id=space_id,
                        priority=45,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["on"], "for_minutes": 35}},
                        effect=OccupancyEffect(add_occupied=35),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_off_5m",
                        name=f"{eid} clear >=5m in {space_id}",
                        space_id=space_id,
                        priority=40,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["off"], "for_minutes": 5}},
                        effect=OccupancyEffect(add_unoccupied=60),
                    )
                )
                occ_rules.append(
                    OccupancyRule(
                        id=f"starter_{sslug}_{eslug}_off_20m",
                        name=f"{eid} clear >=20m in {space_id}",
                        space_id=space_id,
                        priority=45,
                        source="starter",
                        when={"entity": {"id": eid, "in": ["off"], "for_minutes": 20}},
                        effect=OccupancyEffect(add_unoccupied=25),
                    )
                )

    # Action Decision Engine starter rules (evaluated priority descending)
    action_rules: list[ActionRule] = [
        ActionRule(
            id="starter_escalate_contradiction",
            name="Escalate high/high occupancy contradiction to AI",
            priority=100,
            source="starter",
            description=(
                "When strong occupied and unoccupied signals conflict, let the AI "
                "agent resolve the contradiction."
            ),
            when={
                "space_certainty": {
                    "space_id": "$space",
                    "occupied_gte": 60,
                    "unoccupied_gte": 60,
                }
            },
            then=ActionSpec(
                spaces=["$space"],
                action="escalate_ai",
                reason="Contradictory occupied and unoccupied signals",
            ),
        ),
        ActionRule(
            id="starter_shift_unoccupied_high_certainty",
            name="Shift to unoccupied schedule on high vacancy certainty",
            priority=90,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "unoccupied_gte": 85,
                            "occupied_lte": 30,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "has_unoccupied_schedule": True,
                            "current_mode_in": ["occupied", "planned"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="conform_schedule",
                schedule="unoccupied",
                reason="High unoccupied certainty",
            ),
        ),
        ActionRule(
            id="starter_restore_occupied_high_certainty",
            name="Restore occupied schedule on high occupancy certainty",
            priority=80,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "occupied_gte": 70,
                            "unoccupied_lte": 30,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "current_mode_in": ["unoccupied"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="conform_schedule",
                schedule="occupied",
                comfort_boost_if_below_target_f=1.5,
                reason="High occupied certainty",
            ),
        ),
        ActionRule(
            id="starter_two_stage_arrival_boost",
            name="Issue Stage-1 comfort boost on normally-unoccupied space arrival",
            priority=70,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "occupied_gte": 45,
                            "occupied_lte": 69,
                            "unoccupied_lte": 30,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "default_mode_in": [MODE_UNOCCUPIED],
                            "has_unoccupied_schedule": True,
                            "current_mode_in": ["unoccupied"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="comfort_boost",
                reason="Medium occupancy certainty (Stage-1 arrival)",
            ),
        ),
        ActionRule(
            id="starter_hold_occupied",
            name="Hold steady when already occupied with high certainty",
            priority=60,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "occupied_gte": 70,
                            "unoccupied_lte": 30,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "current_mode_in": ["occupied", "planned"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="no_op",
                reason="Already following occupied/planned schedule",
            ),
        ),
        ActionRule(
            id="starter_hold_unoccupied",
            name="Hold steady when already unoccupied with high vacancy certainty",
            priority=55,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "unoccupied_gte": 85,
                            "occupied_lte": 30,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "current_mode_in": ["unoccupied"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="no_op",
                reason="Already following unoccupied schedule",
            ),
        ),
        ActionRule(
            id="starter_revert_planned_ambiguous",
            name="Revert to planned schedule when certainty is ambiguous",
            priority=40,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "occupied_lte": 69,
                            "unoccupied_lte": 84,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "current_mode_in": ["occupied", "unoccupied"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="conform_schedule",
                schedule="planned",
                reason="Reverting to planned schedule (gravitational center)",
            ),
        ),
        ActionRule(
            id="starter_hold_planned_ambiguous",
            name="Hold planned schedule when certainty is ambiguous",
            priority=30,
            source="starter",
            when={
                "all": [
                    {
                        "space_certainty": {
                            "space_id": "$space",
                            "occupied_lte": 69,
                            "unoccupied_lte": 84,
                        }
                    },
                    {
                        "space_thermal": {
                            "space_id": "$space",
                            "current_mode_in": ["planned"],
                        }
                    },
                ]
            },
            then=ActionSpec(
                spaces=["$space"],
                action="no_op",
                reason="Holding planned schedule",
            ),
        ),
    ]

    return occ_rules, action_rules
