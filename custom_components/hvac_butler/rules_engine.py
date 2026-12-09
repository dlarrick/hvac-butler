"""Pure-Python deterministic Occupancy Combiner Engine & Action Decision Engine.

Zero Home Assistant runtime dependencies so evaluation, escalation gating,
and starter rule templates remain fast, deterministic, and easily testable
(and extractable into a standalone Python library once the schema stabilizes).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

from .const import DAYS_OF_WEEK, MODE_OCCUPIED

MAX_PREDICATE_DEPTH = 3

RULE_KIND_OCCUPANCY = "occupancy"
RULE_KIND_ACTION = "action"
VALID_RULE_KINDS = frozenset({RULE_KIND_OCCUPANCY, RULE_KIND_ACTION})


class ScheduleMode(StrEnum):
    """Canonical schedule mode tracked per space by the Action Decision Engine."""

    OCCUPIED = "occupied"
    UNOCCUPIED = "unoccupied"
    PLANNED = "planned"


VALID_RULE_SOURCES = frozenset({"starter", "user_approved", "ai_proposed"})
VALID_PROPOSAL_OPERATIONS = frozenset({"add", "update", "delete"})
VALID_REVIEW_VERDICTS = frozenset({"approve", "revise", "skipped"})
VALID_ACTIONS = frozenset({"conform_schedule", "comfort_boost", "no_op", "escalate_ai"})
VALID_SCHEDULES = frozenset({m.value for m in ScheduleMode})
VALID_COMBINATORS = frozenset({"all", "any", "not"})

# Single source of truth for leaf predicate schemas (consumed by both
# validate_predicate() and rules_linter.py to guarantee schema parity).
LEAF_PREDICATE_SPECS: dict[str, dict[str, frozenset[str]]] = {
    "entity": {
        "allowed": frozenset(
            {
                "id",
                "in",
                "not_in",
                "above",
                "below",
                "for_minutes",
                "changed_to",
                "changed_from",
                "within_minutes",
            }
        ),
        "condition_keys": frozenset(
            {
                "in",
                "not_in",
                "above",
                "below",
                "changed_to",
                "changed_from",
                "within_minutes",
            }
        ),
        "numeric": frozenset({"above", "below", "for_minutes", "within_minutes"}),
        "int": frozenset(),
        "bool": frozenset(),
    },
    "area_entities": {
        "allowed": frozenset(
            {"area", "domain", "any_in", "all_in", "none_in", "exclude", "for_minutes"}
        ),
        "condition_keys": frozenset({"any_in", "all_in", "none_in"}),
        "numeric": frozenset({"for_minutes"}),
        "int": frozenset(),
        "bool": frozenset(),
    },
    "time_window": {
        "allowed": frozenset({"after", "before", "days"}),
        "condition_keys": frozenset({"after", "before"}),
        "numeric": frozenset(),
        "int": frozenset(),
        "bool": frozenset(),
    },
    "alarm": {
        "allowed": frozenset(
            {
                "in",
                "not_in",
                "for_minutes",
                "changed_to",
                "changed_from",
                "within_minutes",
            }
        ),
        "condition_keys": frozenset(
            {
                "in",
                "not_in",
                "for_minutes",
                "changed_to",
                "changed_from",
                "within_minutes",
            }
        ),
        "numeric": frozenset({"for_minutes", "within_minutes"}),
        "int": frozenset(),
        "bool": frozenset(),
    },
    "calendar_event": {
        "allowed": frozenset(
            {"active", "playbook", "title_contains", "has_occupancy_effects"}
        ),
        "condition_keys": frozenset({"active"}),
        "numeric": frozenset(),
        "int": frozenset(),
        "bool": frozenset({"active", "has_occupancy_effects"}),
    },
    "space_certainty": {
        "allowed": frozenset(
            {
                "space_id",
                "occupied_gte",
                "occupied_lte",
                "unoccupied_gte",
                "unoccupied_lte",
            }
        ),
        "condition_keys": frozenset(
            {"occupied_gte", "occupied_lte", "unoccupied_gte", "unoccupied_lte"}
        ),
        "numeric": frozenset(),
        "int": frozenset(
            {"occupied_gte", "occupied_lte", "unoccupied_gte", "unoccupied_lte"}
        ),
        "bool": frozenset(),
    },
    "space_thermal": {
        "allowed": frozenset(
            {
                "space_id",
                "temp_below_target_gte",
                "temp_above_target_gte",
                "outside_temp_lte",
                "outside_temp_gte",
                "current_mode_in",
                "default_mode_in",
                "has_unoccupied_schedule",
            }
        ),
        "condition_keys": frozenset(
            {
                "temp_below_target_gte",
                "temp_above_target_gte",
                "outside_temp_lte",
                "outside_temp_gte",
                "current_mode_in",
                "default_mode_in",
                "has_unoccupied_schedule",
            }
        ),
        "numeric": frozenset(
            {
                "temp_below_target_gte",
                "temp_above_target_gte",
                "outside_temp_lte",
                "outside_temp_gte",
            }
        ),
        "int": frozenset(),
        "bool": frozenset({"has_unoccupied_schedule"}),
    },
}
VALID_LEAF_PREDICATES = frozenset(LEAF_PREDICATE_SPECS.keys())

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
#       "active": true, "playbook"?: "Movie Night",
#       "title_contains"?: "movie", "has_occupancy_effects"?: false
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

    spec = LEAF_PREDICATE_SPECS[key]
    unknown_keys = set(val.keys()) - spec["allowed"]
    if unknown_keys:
        raise RuleSchemaError(
            f"Unknown keys in '{key}' predicate: {sorted(unknown_keys)}"
        )
    if not any(k in val for k in spec["condition_keys"]):
        raise RuleSchemaError(
            f"Leaf predicate '{key}' must specify at least one condition key"
        )
    for num_k in spec["numeric"]:
        if num_k in val and _parse_float(val[num_k]) is None:
            raise RuleSchemaError(f"'{key}.{num_k}' must be numeric")
    for int_k in spec["int"]:
        if int_k in val and (
            isinstance(val[int_k], bool) or not isinstance(val[int_k], int)
        ):
            raise RuleSchemaError(f"'{key}.{int_k}' must be an integer")
    for bool_k in spec["bool"]:
        if bool_k in val and not isinstance(val[bool_k], bool):
            raise RuleSchemaError(f"'{key}.{bool_k}' must be a boolean")

    if key == "entity":
        if not isinstance(val.get("id"), str) or not val["id"].strip():
            raise RuleSchemaError("entity predicate requires non-empty 'id'")
    elif key == "area_entities":
        if not isinstance(val.get("area"), str) or not val["area"].strip():
            raise RuleSchemaError("area_entities predicate requires non-empty 'area'")
        if not isinstance(val.get("domain"), str) or not val["domain"].strip():
            raise RuleSchemaError("area_entities predicate requires non-empty 'domain'")
        if "exclude" in val and (
            not isinstance(val["exclude"], list)
            or not all(isinstance(e, str) and e.strip() for e in val["exclude"])
        ):
            raise RuleSchemaError(
                "area_entities 'exclude' must be a list of entity_id strings"
            )
    elif key == "time_window":
        if "after" not in val or "before" not in val:
            raise RuleSchemaError("time_window predicate requires 'after' and 'before'")
        if "days" in val:
            valid_day_tokens = set(DAYS_OF_WEEK) | set(_DAY_ALIASES.keys())
            if not isinstance(val["days"], list) or not all(
                isinstance(d, str) and d.strip().lower() in valid_day_tokens
                for d in val["days"]
            ):
                raise RuleSchemaError(
                    "time_window 'days' must be a list of valid day names or weekday/weekend"
                )
        for bound in ("after", "before"):
            raw = str(val[bound]).strip()
            m_clock = _CLOCK_RE.match(raw)
            if m_clock:
                hh, mm = int(m_clock.group(1)), int(m_clock.group(2))
                if not ((0 <= hh <= 23 and 0 <= mm <= 59) or (hh == 24 and mm == 0)):
                    raise RuleSchemaError(
                        f"Out-of-range time_window '{bound}' clock value: '{raw}'"
                    )
            elif not _SUN_EVENT_RE.match(raw):
                raise RuleSchemaError(f"Invalid time_window '{bound}' value: '{raw}'")
    elif key == "calendar_event":
        if "active" not in val:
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

        eff = cls(
            add_occupied=_check_int("add_occupied", -100, 100) or 0,
            add_unoccupied=_check_int("add_unoccupied", -100, 100) or 0,
            min_occupied=_check_int("min_occupied", 0, 100),
            max_occupied=_check_int("max_occupied", 0, 100),
            min_unoccupied=_check_int("min_unoccupied", 0, 100),
            max_unoccupied=_check_int("max_unoccupied", 0, 100),
        )
        if not eff.to_dict():
            raise RuleSchemaError(
                "OccupancyRule 'effect' must specify at least one non-zero adjustment or bound"
            )
        return eff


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
    """Point-in-time state and rolling recent-transition metadata for an HA entity."""

    entity_id: str
    state: str
    for_minutes: float = 0.0
    last_changed_to: str | None = None
    last_changed_from: str | None = None
    changed_minutes_ago: float | None = None
    numeric_value: float | None = None
    # Rolling history of recent transitions: (from_state, to_state, minutes_ago)
    recent_transitions: tuple[tuple[str, str, float], ...] = ()
    # Continuous minutes spent satisfying numeric thresholds: {("above"|"below", thresh): minutes}
    threshold_for_minutes: dict[tuple[str, float], float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.numeric_value is None:
            self.numeric_value = _parse_float(self.state)
        if self.changed_minutes_ago is None:
            self.changed_minutes_ago = self.for_minutes
        if self.last_changed_to is None:
            self.last_changed_to = self.state


@dataclass(slots=True)
class CalendarEventSnapshot:
    """Active/tracked Butler calendar event visible to both rule engines.

    `occupancy_effects` optionally maps a `space_id` (or `"$space"` / `"*"` for
    all spaces) to a truthful `OccupancyEffect` applied natively by the
    Occupancy Combiner Engine at priority 90 while the event is active.
    """

    event_id: str
    summary: str
    playbook: str | None = None
    spaces: list[str] = field(default_factory=list)
    active: bool = True
    occupancy_effects: dict[str, OccupancyEffect] = field(default_factory=dict)

    def effect_for_space(self, space_id: str | None) -> OccupancyEffect | None:
        """Return the OccupancyEffect targeting `space_id`, if any."""
        if not self.occupancy_effects:
            return None
        if space_id and space_id in self.occupancy_effects:
            return self.occupancy_effects[space_id]
        for wildcard in ("$space", "*"):
            if wildcard in self.occupancy_effects:
                return self.occupancy_effects[wildcard]
        return None


@dataclass(slots=True)
class SpaceThermalSnapshot:
    """Thermal and schedule-mode context for a single space."""

    space_id: str
    current_temp_f: float | None = None
    target_heat_f: float | None = None
    target_cool_f: float | None = None
    current_mode: str = ScheduleMode.PLANNED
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
        # Normalize time-of-day back onto ctx.now's calendar date so sun offsets
        # crossing midnight (e.g., sunset+4h = 00:30) trigger wrap-around cleanly.
        return ctx.now.replace(
            hour=resolved.hour,
            minute=resolved.minute,
            second=resolved.second,
            microsecond=0,
        )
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
    elif is_invalid:
        # Fail closed on unavailable/unknown sensors unless explicitly matched via 'in'
        return False

    if "not_in" in spec:
        disallowed = _normalize_str_list(spec["not_in"])
        if state_low in disallowed:
            return False

    above_thresh: float | None = None
    if "above" in spec:
        above_thresh = _parse_float(spec["above"])
        if (
            above_thresh is None
            or snap.numeric_value is None
            or snap.numeric_value <= above_thresh
        ):
            return False

    below_thresh: float | None = None
    if "below" in spec:
        below_thresh = _parse_float(spec["below"])
        if (
            below_thresh is None
            or snap.numeric_value is None
            or snap.numeric_value >= below_thresh
        ):
            return False

    if "for_minutes" in spec:
        req_min = _parse_float(spec["for_minutes"])
        if req_min is None:
            return False
        # For numeric threshold rules, prefer continuous threshold duration so minor
        # sensor wobble (e.g. 110.2W -> 111.5W) never resets for_minutes.
        effective_for = snap.for_minutes
        if (
            above_thresh is not None
            and ("above", above_thresh) in snap.threshold_for_minutes
        ):
            effective_for = snap.threshold_for_minutes[("above", above_thresh)]
        elif (
            below_thresh is not None
            and ("below", below_thresh) in snap.threshold_for_minutes
        ):
            effective_for = snap.threshold_for_minutes[("below", below_thresh)]
        if effective_for < req_min:
            return False

    if any(k in spec for k in ("changed_to", "changed_from", "within_minutes")):
        targets = (
            _normalize_str_list(spec["changed_to"]) if "changed_to" in spec else None
        )
        sources = (
            _normalize_str_list(spec["changed_from"])
            if "changed_from" in spec
            else None
        )
        max_min = (
            _parse_float(spec["within_minutes"]) if "within_minutes" in spec else None
        )
        if "within_minutes" in spec and max_min is None:
            return False

        candidates: list[tuple[str, str, float | None]] = (
            [(f.lower(), t.lower(), mins) for f, t, mins in snap.recent_transitions]
            if snap.recent_transitions
            else [
                (
                    (snap.last_changed_from or "").lower(),
                    (snap.last_changed_to or "").lower(),
                    snap.changed_minutes_ago,
                )
            ]
        )

        def _matches_transition(from_s: str, to_s: str, mins_ago: float | None) -> bool:
            if targets is not None and to_s not in targets:
                return False
            if sources is not None and from_s not in sources:
                return False
            return not (
                max_min is not None and (mins_ago is None or mins_ago > max_min)
            )

        if not any(_matches_transition(f, t, m) for f, t, m in candidates):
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
    after_dt = _resolve_time_anchor(str(spec["after"]), ctx)
    before_dt = _resolve_time_anchor(str(spec["before"]), ctx)
    if after_dt is None or before_dt is None:
        return False

    now = ctx.now
    if after_dt <= before_dt:
        if not (after_dt <= now < before_dt):
            return False
        effective_weekday = now.weekday()
    else:
        # Midnight wrap-around (e.g., 22:00 -> 06:00): post-midnight belongs to previous day
        if now >= after_dt:
            effective_weekday = now.weekday()
        elif now < before_dt:
            effective_weekday = (now.weekday() - 1) % 7
        else:
            return False

    if spec.get("days"):
        allowed_days: set[str] = set()
        for d in spec["days"]:
            key = str(d).strip().lower()
            if key in _DAY_ALIASES:
                allowed_days.update(_DAY_ALIASES[key])
            else:
                allowed_days.add(key)
        if DAYS_OF_WEEK[effective_weekday] not in allowed_days:
            return False

    return True


def _eval_calendar_event(
    spec: dict[str, Any], ctx: EvaluationContext, current_space_id: str | None
) -> bool:
    """Check whether a matching Butler calendar event is currently active (or inactive).

    Examples:
        {"active": True, "playbook": "Movie Night"}
        {"active": True, "has_occupancy_effects": False}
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
    has_effects_filter = (
        bool(spec["has_occupancy_effects"]) if "has_occupancy_effects" in spec else None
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
        if has_effects_filter is not None:
            has_eff = ev.effect_for_space(current_space_id) is not None
            if has_eff is not has_effects_filter:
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
    if target_space in ("$space", "*"):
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
    if target_space in ("$space", "*"):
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
        eid = str(val["id"]).strip()
        snap = ctx.entities.get(eid) or ctx.entities.get(eid.lower())
        return _eval_entity_snapshot(snap, val)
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

        # Match enabled OccupancyRules plus any active calendar event occupancy_effects
        matched_items: list[tuple[int, str, str, OccupancyEffect]] = [
            (r.priority, r.id, r.name, r.effect)
            for r in applicable
            if evaluate_predicate(r.when, ctx, current_space_id=space_id)
        ]
        for ev in ctx.calendar_events:
            if not ev.active:
                continue
            if ev.spaces and space_id not in ev.spaces:
                continue
            cal_eff = ev.effect_for_space(space_id)
            if cal_eff is not None:
                matched_items.append(
                    (90, f"calendar:{ev.event_id}", f"Calendar: {ev.summary}", cal_eff)
                )

        matched_items.sort(key=lambda item: (item[0], item[1]))

        occ = 0
        unocc = 0

        # Phase 1: Additive effects
        for _prio, _rid, _rname, eff in matched_items:
            if eff.add_occupied:
                occ = _clamp_certainty(occ + eff.add_occupied)
            if eff.add_unoccupied:
                unocc = _clamp_certainty(unocc + eff.add_unoccupied)

        # Phase 2: Floor/cap effects (highest priority runs last and wins)
        for _prio, _rid, _rname, eff in matched_items:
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
            matched_rules=[item[1] for item in matched_items],
            matched_rule_names=[item[2] for item in matched_items],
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
            targets_space = (
                "$space" in rule.then.spaces
                or "*" in rule.then.spaces
                or space_id in rule.then.spaces
            )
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
# Tunable Starter Rule Toolbox (Declarative JSON Catalog + Instantiator)
# ---------------------------------------------------------------------------
# Rule templates live in `rule_templates.json` in the exact JSON schema Butler
# emits, using `{var}` placeholders for instantiation (`$space` remains a
# runtime wildcard). Butler or onboarding can instantiate templates on demand;
# once saved in RulesStore, every rule is an ordinary editable/deletable entry.

_EXACT_PLACEHOLDER_RE = re.compile(r"^\{([a-zA-Z0-9_]+)\}$")
_INLINE_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


@lru_cache(maxsize=1)
def load_rule_templates() -> dict[str, Any]:
    """Load the declarative rule template catalog from `rule_templates.json`."""
    path = Path(__file__).with_name("rule_templates.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _render_template(node: Any, variables: dict[str, Any]) -> Any:
    """Recursively substitute `{var}` placeholders while preserving non-string types."""
    if isinstance(node, str):
        exact = _EXACT_PLACEHOLDER_RE.match(node)
        if exact and exact.group(1) in variables:
            val = variables[exact.group(1)]
            return list(val) if isinstance(val, list) else val
        return _INLINE_PLACEHOLDER_RE.sub(
            lambda m: (
                str(variables[m.group(1)]) if m.group(1) in variables else m.group(0)
            ),
            node,
        )
    if isinstance(node, list):
        return [_render_template(item, variables) for item in node]
    if isinstance(node, dict):
        return {k: _render_template(v, variables) for k, v in node.items()}
    return node


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def build_starter_rules(
    spaces_config: dict[str, dict[str, Any]],
    alarm_entity: str | None = None,
    sensor_kinds: dict[str, str | None] | None = None,
    *,
    alarm_supported_states: set[str] | None = None,
    person_entities: list[str] | None = None,
) -> tuple[list[OccupancyRule], list[ActionRule]]:
    """Instantiate starter rules from `rule_templates.json` for spaces, alarm & persons."""
    catalog = load_rule_templates()
    occ_starters: dict[str, list[dict[str, Any]]] = catalog["occupancy_starters"]
    occ_rules: list[OccupancyRule] = []
    kinds = sensor_kinds or {}

    if alarm_entity:
        away_states = ["armed_away"]
        if alarm_supported_states and "armed_vacation" in alarm_supported_states:
            away_states.append("armed_vacation")
        arrival_states = ["disarmed"]
        if alarm_supported_states is None or "armed_home" in alarm_supported_states:
            arrival_states.append("armed_home")

        for tpl in occ_starters["alarm_armed_away"]:
            occ_rules.append(
                OccupancyRule.from_dict(
                    _render_template(tpl, {"away_states": away_states})
                )
            )
        for space_id, scfg in spaces_config.items():
            if scfg.get("default_mode", MODE_OCCUPIED) == MODE_OCCUPIED:
                for tpl in occ_starters["alarm_arrival_bridge"]:
                    occ_rules.append(
                        OccupancyRule.from_dict(
                            _render_template(
                                tpl,
                                {
                                    "space_id": space_id,
                                    "space_slug": _slug(space_id),
                                    "away_states": away_states,
                                    "arrival_states": arrival_states,
                                },
                            )
                        )
                    )

    clean_persons = [p.strip() for p in (person_entities or []) if p and p.strip()]
    if clean_persons:
        occ_rules.append(
            OccupancyRule.from_dict(
                {
                    "id": "starter_all_persons_away",
                    "name": "All household members away marks all spaces unoccupied",
                    "space_id": "$space",
                    "priority": 95,
                    "source": "starter",
                    "description": "Whole-house vacancy when every tracked person is not_home >= 10m.",
                    "when": {
                        "all": [
                            {
                                "entity": {
                                    "id": pid,
                                    "in": ["not_home"],
                                    "for_minutes": 10,
                                }
                            }
                            for pid in clean_persons
                        ]
                    },
                    "effect": {"min_unoccupied": 90, "max_occupied": 10},
                }
            )
        )
        for space_id, scfg in spaces_config.items():
            if scfg.get("default_mode", MODE_OCCUPIED) == MODE_OCCUPIED:
                occ_rules.append(
                    OccupancyRule.from_dict(
                        {
                            "id": f"starter_{_slug(space_id)}_person_arrival",
                            "name": f"Household member arrival restores {space_id} (15m bridge)",
                            "space_id": space_id,
                            "priority": 80,
                            "source": "starter",
                            "description": (
                                "15-minute arrival bridge when any household member "
                                "arrives home (from not_home or any named HA Zone)."
                            ),
                            "when": {
                                "any": [
                                    {
                                        "entity": {
                                            "id": pid,
                                            "changed_to": ["home"],
                                            "within_minutes": 15,
                                        }
                                    }
                                    for pid in clean_persons
                                ]
                            },
                            "effect": {"min_occupied": 75, "max_unoccupied": 25},
                        }
                    )
                )

    for space_id, scfg in spaces_config.items():
        sslug = _slug(space_id)
        for eid in scfg.get("presence_sensors") or []:
            domain = eid.split(".", 1)[0].lower() if "." in eid else ""
            if domain == "light":
                continue

            if eid in kinds:
                kind = kinds[eid]
                if not kind:
                    continue
            else:
                if domain == "binary_sensor":
                    kind = "occupancy_slow"
                elif domain in ("media_player", "switch"):
                    kind = domain
                else:
                    continue

            if kind == "supplemental":
                kind = "media_player" if domain == "media_player" else "switch"

            tpl_list = occ_starters.get(kind, occ_starters["occupancy_slow"])
            vars_map = {
                "space_id": space_id,
                "space_slug": sslug,
                "entity_id": eid,
                "entity_slug": _slug(eid),
            }
            for tpl in tpl_list:
                occ_rules.append(
                    OccupancyRule.from_dict(_render_template(tpl, vars_map))
                )

    action_rules: list[ActionRule] = []
    for tpl in catalog["action_starters"]:
        raw_act = json.loads(json.dumps(tpl))
        if (
            alarm_entity
            and raw_act.get("id") == "starter_escalate_active_calendar_event"
        ):
            raw_act["when"] = {
                "all": [
                    raw_act["when"],
                    {"not": {"alarm": {"in": away_states}}},
                ]
            }
        action_rules.append(ActionRule.from_dict(raw_act))
    return occ_rules, action_rules


# ---------------------------------------------------------------------------
# Optional Toolkit Template Instantiators (Not Auto-Activated)
# ---------------------------------------------------------------------------


def build_room_activity_rule(
    space_id: str,
    *,
    area: str | None = None,
    domain: str = "light",
    entity_id: str | None = None,
    above: float | None = None,
    after: str | None = "sunset-30m",
    before: str | None = "23:30",
    exclude: list[str] | None = None,
    for_minutes: int = 2,
    priority: int = 50,
) -> OccupancyRule:
    """Instantiate a level-sensitive room activity rule from `optional_toolkits`."""
    toolkits = load_rule_templates()["optional_toolkits"]
    if area:
        raw = _render_template(
            toolkits["room_area_activity"],
            {
                "space_id": space_id,
                "space_slug": _slug(space_id),
                "area": area,
                "area_slug": _slug(area),
                "domain": domain,
                "active_states": ["playing"] if domain == "media_player" else ["on"],
                "after": after or "00:00",
                "before": before or "24:00",
                "for_minutes": for_minutes,
                "priority": priority,
            },
        )
        if exclude:
            raw["when"]["all"][1]["area_entities"]["exclude"] = list(exclude)
        if not (after or before):
            raw["when"] = raw["when"]["all"][1]
        return OccupancyRule.from_dict(raw)

    if entity_id:
        if above is not None:
            raw = _render_template(
                toolkits["room_power_load_activity"],
                {
                    "space_id": space_id,
                    "space_slug": _slug(space_id),
                    "entity_id": entity_id,
                    "entity_slug": _slug(entity_id),
                    "above": above,
                    "for_minutes": for_minutes,
                    "priority": priority,
                },
            )
        else:
            raw = _render_template(
                toolkits["room_entity_activity"],
                {
                    "space_id": space_id,
                    "space_slug": _slug(space_id),
                    "entity_id": entity_id,
                    "entity_slug": _slug(entity_id),
                    "active_states": (
                        ["playing"] if entity_id.startswith("media_player.") else ["on"]
                    ),
                    "for_minutes": for_minutes,
                    "priority": priority,
                },
            )
        if after or before:
            raw["when"] = {
                "all": [
                    {
                        "time_window": {
                            "after": after or "00:00",
                            "before": before or "24:00",
                        }
                    },
                    raw["when"],
                ]
            }
        return OccupancyRule.from_dict(raw)

    raise RuleSchemaError("build_room_activity_rule requires 'area' or 'entity_id'")


def build_room_lights_off_leaving_rule(
    space_id: str,
    area: str,
    *,
    exclude: list[str] | None = None,
    motion_entity_id: str | None = None,
    for_minutes: int = 5,
    priority: int = 50,
) -> OccupancyRule:
    """Instantiate a lights-off departure rule from `optional_toolkits`."""
    tpl = load_rule_templates()["optional_toolkits"]["room_lights_off_leaving"]
    raw = _render_template(
        tpl,
        {
            "space_id": space_id,
            "space_slug": _slug(space_id),
            "area": area,
            "area_slug": _slug(area),
            "for_minutes": for_minutes,
            "priority": priority,
        },
    )
    if exclude:
        raw["when"]["area_entities"]["exclude"] = list(exclude)
    if motion_entity_id:
        raw["when"] = {
            "all": [
                raw["when"],
                {
                    "entity": {
                        "id": motion_entity_id,
                        "in": ["off"],
                        "for_minutes": for_minutes,
                    }
                },
            ]
        }
    return OccupancyRule.from_dict(raw)


def build_garage_arrival_rule(
    space_id: str,
    cover_entity_id: str,
    *,
    within_minutes: int = 5,
    priority: int = 105,
) -> OccupancyRule:
    """Instantiate a pre-disarm garage arrival rule from `optional_toolkits`."""
    tpl = load_rule_templates()["optional_toolkits"]["garage_arrival"]
    raw = _render_template(
        tpl,
        {
            "space_id": space_id,
            "space_slug": _slug(space_id),
            "entity_id": cover_entity_id,
            "entity_slug": _slug(cover_entity_id),
            "within_minutes": within_minutes,
            "priority": priority,
        },
    )
    return OccupancyRule.from_dict(raw)
