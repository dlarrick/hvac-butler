"""Constants for the HVAC Butler integration."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN

DOMAIN = "hvac_butler"
DEFAULT_NAME = "HVAC Butler"

# Config keys — Global
CONF_AI_TASK_ENTITY = "ai_task_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_ALARM_ENTITY = "alarm_entity"
CONF_CALENDARS = "calendars"
CONF_HOUSE_NOTES = "house_notes"
CONF_SPACES = "spaces"

# Config keys — Guardrails
CONF_MIN_HEAT_TEMP = "min_heat_temp"
CONF_MAX_HEAT_TEMP = "max_heat_temp"
CONF_MIN_COOL_TEMP = "min_cool_temp"
CONF_MAX_COOL_TEMP = "max_cool_temp"
CONF_MAX_AI_DELTA_F = "max_ai_delta_f"

# Config keys — Per-Space
CONF_CLIMATE_ENTITY = "climate_entity"
CONF_BUTLER_SCHEDULE = "butler_schedule"
CONF_OCCUPIED_SCHEDULE = "occupied_schedule"
CONF_UNOCCUPIED_SCHEDULE = "unoccupied_schedule"
CONF_DEFAULT_MODE = "default_mode"
CONF_PRESENCE_SENSORS = "presence_sensors"
CONF_SPACE_NOTES = "space_notes"


class SpaceDefaultMode(StrEnum):
    """Typical daily occupancy baseline for a configured space."""

    OCCUPIED = "occupied"
    UNOCCUPIED = "unoccupied"


MODE_OCCUPIED = SpaceDefaultMode.OCCUPIED.value
MODE_UNOCCUPIED = SpaceDefaultMode.UNOCCUPIED.value


class ButlerStatus(StrEnum):
    """Runtime status values reported by the coordinator and status sensor."""

    IDLE = "idle"
    PLANNING = "planning"
    REVISING = "revising"
    OK = "ok"
    FALLBACK = "fallback"
    ERROR = "error"


class JournalKind(StrEnum):
    """Canonical activity journal entry types."""

    PLAN = "plan"
    INTRADAY = "intraday"


class TriggerType(StrEnum):
    """Canonical planner and intraday wakeup trigger types."""

    PRESENCE_CHANGE = "presence_change"
    ALARM_CHANGE = "alarm_change"
    CALENDAR_EVENT = "calendar_event"
    NOTEBOOK_UPDATED = "notebook_updated"
    MANUAL_INTRADAY = "manual_intraday"
    MANUAL_PLAN = "manual_plan"
    SCHEDULED_PLAN = "scheduled_plan"


class CrudAction(StrEnum):
    """Canonical add/update/delete action verbs for calendar and notebook stores."""

    ADD = "add"
    UPDATE = "update"
    DELETE = "delete"


class TriageDecision(StrEnum):
    """External calendar AI triage decisions."""

    IMPORT = "import"
    IGNORE = "ignore"
    ASK = "ask"


class CalendarBoundaryPhase(StrEnum):
    """Phase tags for calendar-driven intraday triggers."""

    START = "start"
    END = "end"
    MULTIPLE = "multiple"
    UPDATED = "updated"
    DELETED = "deleted"


# Canonical Home Assistant state groupings
AWAY_ALARM_STATES: frozenset[str] = frozenset(
    {
        AlarmControlPanelState.ARMED_AWAY,
        AlarmControlPanelState.ARMED_VACATION,
    }
)
HOME_ALARM_STATES: frozenset[str] = frozenset(
    {
        AlarmControlPanelState.DISARMED,
        AlarmControlPanelState.ARMED_HOME,
    }
)
ALARM_TRIGGER_STATES: frozenset[str] = AWAY_ALARM_STATES | HOME_ALARM_STATES
INVALID_ENTITY_STATES: frozenset[str] = frozenset(
    {STATE_UNKNOWN, STATE_UNAVAILABLE, "none", ""}
)
ACTIVE_PRESENCE_STATES: frozenset[str] = frozenset({STATE_ON, MediaPlayerState.PLAYING})

# Baked-in operational defaults (intentionally not exposed as UI knobs in MVP)
NIGHTLY_PLAN_HOUR = 21
NIGHTLY_PLAN_MINUTE = 0
BUTLER_PRESET_NAME = "Butler"
MIN_DEADBAND_F = 3.0
HEATING_REGIME_OUTDOOR_THRESHOLD_F = 60.0

DEFAULT_MIN_HEAT_TEMP = 50.0
DEFAULT_MAX_HEAT_TEMP = 76.0
DEFAULT_MIN_COOL_TEMP = 68.0
DEFAULT_MAX_COOL_TEMP = 85.0
DEFAULT_MAX_AI_DELTA_F = 4.0

PRESENCE_ON_DEBOUNCE_MINUTES = 3
PRESENCE_OFF_DEBOUNCE_MINUTES = 15
INTRADAY_COOLDOWN_MINUTES = 5
INTRADAY_COOLDOWN_PERIOD = timedelta(minutes=INTRADAY_COOLDOWN_MINUTES)

# Runtime resilience & AI outage monitoring
PLAN_MAX_AGE = timedelta(hours=30)
AI_OUTAGE_REPAIR_THRESHOLD = timedelta(hours=6)
AI_OUTAGE_ISSUE_ID = "ai_outage"

# External calendar scanning & proactive Q&A defaults
BUTLER_CALENDAR_ENTITY_ID = "calendar.hvac_butler_notes"
EXTERNAL_CALENDAR_NEAR_SCAN_MINUTES = 5
EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS = 7
EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS = 15
EXTERNAL_CALENDAR_URGENT_HOURS = 48

# Days of week in HA schedule order (Monday = 0 .. Sunday = 6)
DAYS_OF_WEEK: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
