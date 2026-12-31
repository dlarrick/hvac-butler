"""Constants for the HVAC Butler integration."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from typing import Any

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.components.climate import HVACMode
from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerState,
)
from homeassistant.components.weather.const import (
    ATTR_CONDITION_CLEAR_NIGHT,
    ATTR_CONDITION_CLOUDY,
    ATTR_CONDITION_EXCEPTIONAL,
    ATTR_CONDITION_FOG,
    ATTR_CONDITION_HAIL,
    ATTR_CONDITION_LIGHTNING,
    ATTR_CONDITION_LIGHTNING_RAINY,
    ATTR_CONDITION_PARTLYCLOUDY,
    ATTR_CONDITION_POURING,
    ATTR_CONDITION_RAINY,
    ATTR_CONDITION_SNOWY,
    ATTR_CONDITION_SNOWY_RAINY,
    ATTR_CONDITION_SUNNY,
    ATTR_CONDITION_WINDY,
    ATTR_CONDITION_WINDY_VARIANT,
)
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN, Platform

DOMAIN = "hvac_butler"
HVAC_FUSION_DOMAIN = "hvac_fusion"
DEFAULT_NAME = "HVAC Butler"
EVENT_BUTLER_UPDATED = f"{DOMAIN}_updated"
CONFIG_BACKUP_SCHEMA_VERSION = 1


def is_hvac_fusion_installed(hass: Any) -> bool:
    """Return True if Tier 2 `hvac_fusion` is installed/registered in Home Assistant."""
    components = getattr(getattr(hass, "config", None), "components", None) or ()
    if HVAC_FUSION_DOMAIN in components:
        return True
    services = getattr(hass, "services", None)
    has_service = getattr(services, "has_service", None)
    if callable(has_service):
        return bool(
            has_service(HVAC_FUSION_DOMAIN, "comfort_boost")
            or has_service(HVAC_FUSION_DOMAIN, "register_space_preset")
        )
    return False


# Config keys — Global
CONF_AI_TASK_ENTITY = "ai_task_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_WEATHER_FALLBACK_ENTITIES = "weather_fallback_entities"
CONF_ALARM_ENTITY = "alarm_entity"
CONF_CALENDARS = "calendars"
CONF_SPACES = "spaces"
CONF_ADVISOR_BASE_URL = "advisor_base_url"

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

    WATCH_TRIGGERED = "watch_triggered"
    PRESENCE_CHANGE = "presence_change"
    ALARM_CHANGE = "alarm_change"
    CALENDAR_EVENT = "calendar_event"
    NOTEBOOK_UPDATED = "notebook_updated"
    BASELINE_SCHEDULE_CHANGED = "baseline_schedule_changed"
    MANUAL_INTRADAY = "manual_intraday"
    MANUAL_PLAN = "manual_plan"
    SCHEDULED_PLAN = "scheduled_plan"
    WEATHER_RECOVERED = "weather_recovered"
    CALL_BUTLER = "call_butler"


class CrudAction(StrEnum):
    """Canonical add/update/delete action verbs for calendar and notebook stores."""

    ADD = "add"
    UPDATE = "update"
    DELETE = "delete"


class AlmanacAction(StrEnum):
    """Canonical entry-level action verbs for the co-managed House Almanac."""

    UPSERT = "upsert"
    DELETE = "delete"


class AlmanacActor(StrEnum):
    """Attribution tags for who last updated a House Almanac entry."""

    MCP = "mcp"
    CALL_BUTLER = "call_butler"
    SYSTEM = "system"


class EventKind(StrEnum):
    """Classifier for Butler calendar entries."""

    HVAC = "hvac"
    ADVISOR_CHECKIN = "advisor_checkin"


class BriefingMode(StrEnum):
    """Entry mode for Call Butler conversations (controls initial prompt weight)."""

    GENERAL = "general"
    QUESTIONS = "questions"


class AdvisorGuideSource(StrEnum):
    """Origin of a loaded Advisor guide or index."""

    REMOTE = "remote"
    CACHED = "cached"
    BUNDLED = "bundled"


class RetryKind(StrEnum):
    """Classifier for AI task retry causes recorded in telemetry."""

    VALIDATION = "validation"
    PARSE = "parse"
    ERROR = "error"


class ScheduleOrigin(StrEnum):
    """Backing storage origin of a Home Assistant schedule.* entity."""

    STORAGE = "storage"
    YAML = "yaml"
    UNKNOWN = "unknown"


class PresenceHistoryRole(StrEnum):
    """Role labels for entities exposed via scoped presence state history."""

    PRESENCE_SENSOR = "presence_sensor"
    PERSON = "person"
    ALARM = "alarm"
    CLIMATE = "climate"


class ScheduleRole(StrEnum):
    """Role labels for native schedule.* bindings on configured spaces."""

    OCCUPIED = "occupied"
    UNOCCUPIED = "unoccupied"
    BUTLER = "butler"


class TelemetryContext(StrEnum):
    """Canonical top-level context labels for rolling prompt/tool telemetry."""

    NIGHTLY = "nightly"
    CALENDAR_TRIAGE = "calendar_triage"
    UNKNOWN = "unknown"


# Canonical read-only lookup tool names (shared by butler_llm_api & telemetry)
TOOL_GET_ALMANAC_ENTRIES = "get_almanac_entries"
TOOL_GET_SETUP_HELP = "get_setup_help"
TOOL_SEARCH = "search__search"
TOOL_RENDER_TEMPLATE = "homeassistant__render_template"
TOOL_GET_HISTORY = "history__get_history"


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


class PersonPresenceStatus(StrEnum):
    """Expected person-level presence status on a calendar event."""

    HOME = "home"
    AWAY = "away"


class ExternalEventState(StrEnum):
    """Tracking state for an external calendar event occurrence."""

    IMPORTED = "imported"
    IGNORED = "ignored"
    NEEDS_CLARIFICATION = "needs_clarification"


class SensorProfileKind(StrEnum):
    """Hardware sensor archetypes with distinct timing and evidence semantics."""

    OCCUPANCY_SLOW = "occupancy_slow"
    MOTION_PIR = "motion_pir"
    PRESENCE_MMWAVE = "presence_mmwave"
    SUPPLEMENTAL = "supplemental"


class NotebookScope(StrEnum):
    """Built-in scopes for Butler's Notebook entries (space IDs are dynamic)."""

    HOUSE = "house"
    PLAYBOOK = "playbook"


class BriefingEntityCategory(StrEnum):
    """Entity categories exposed in Call Butler's live entity inventory."""

    WEATHER = "weather"
    ALARM = "alarm"
    CALENDAR = "calendar"
    CLIMATE = "climate"
    PRESENCE = "presence"


class ComfortBoostFeeling(StrEnum):
    """Valid comfort_boost thermal feeling directions."""

    TOO_COLD = "too_cold"
    TOO_HOT = "too_hot"


class RoomSelector(StrEnum):
    """Dynamic (floating) room selectors supported by hvac_fusion.set_room_override."""

    ALL = "all"
    STANDBY = "standby"
    COLDEST = "coldest"
    OCCUPIED = "occupied"
    UNOCCUPIED = "unoccupied"


class RoomOccupancyOverride(StrEnum):
    """Forced room occupancy states supported by hvac_fusion.set_room_override."""

    OCCUPIED = "occupied"
    UNOCCUPIED = "unoccupied"
    NEUTRAL = "neutral"


class RoomOverrideAction(StrEnum):
    """Action verbs for Butler progressive-enhancement room_override directives."""

    SET = "set"
    CLEAR = "clear"


BUTLER_OVERRIDE_ID_PREFIX = "butler:"
HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE = "set_room_override"
HVAC_FUSION_SERVICE_CLEAR_ROOM_OVERRIDE = "clear_room_override"
MAX_BUTLER_ROOM_OVERRIDE_DURATION_MINUTES = 720


class ChatRole(StrEnum):
    """Valid conversational roles for Call Butler briefing transcripts."""

    USER = "user"
    ASSISTANT = "assistant"


class BriefingSessionStatus(StrEnum):
    """Lifecycle status of a recorded Call Butler conversation."""

    OPEN = "open"
    COMMITTED = "committed"


class ForecastPeriod(StrEnum):
    """Time-of-day buckets used to summarize hourly weather forecasts."""

    OVERNIGHT = "overnight"
    MORNING = "morning"
    MIDDAY = "midday"
    EVENING = "evening"


class ForecastType(StrEnum):
    """Home Assistant weather.get_forecasts request types."""

    HOURLY = "hourly"
    DAILY = "daily"


class WeatherSource(StrEnum):
    """Provenance of the currently active weather/forecast provider."""

    PENDING = "pending"
    PRIMARY = "primary"
    FALLBACK = "fallback"
    UNAVAILABLE = "unavailable"


class WeatherStatus(StrEnum):
    """Health classification for weather data passed into planner prompts."""

    OK = "ok"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class HealthIssueKind(StrEnum):
    """Canonical Repair Issue categories monitored by HealthMonitor."""

    ENTITIES_UNAVAILABLE = "entities_unavailable"
    MISSING_SCHEDULES = "missing_schedules"
    STUCK_EDIT_LOCK = "stuck_edit_lock"


class EntityHealthFault(StrEnum):
    """Classification of an unhealthy monitored entity."""

    MISSING = "missing"
    UNAVAILABLE = "unavailable"


class SpaceMenuAction(StrEnum):
    """Action values used in the Options Flow spaces menu."""

    ADD = "add"
    BACK = "back"
    EDIT_PREFIX = "edit_"


SPACE_MENU_ADD_LABEL = "+ Add space"
SPACE_MENU_BACK_LABEL = "← Back to main menu"


class WatchTriggerKind(StrEnum):
    """Supported ephemeral watch trigger types."""

    ENTITY = "entity"
    AREA = "area"
    NUMERIC = "numeric"
    CERTAINTY = "certainty"
    ALL_OF = "all_of"


class AreaCondition(StrEnum):
    """Aggregate state conditions for HA Area watch triggers."""

    ANY_ON = "any_on"
    ALL_OFF = "all_off"


class CertaintyAxis(StrEnum):
    """Dual-axis occupancy certainty dimensions."""

    OCCUPIED = "occupied"
    UNOCCUPIED = "unoccupied"


class WatchWakeReason(StrEnum):
    """Why an ephemeral space watch decided to wake (or renew)."""

    TRIGGER = "trigger"
    RECHECK_AT = "recheck_at"
    LEASE_EXPIRED = "lease_expired"


class CertaintySourceKind(StrEnum):
    """Non-sensor evidence source kinds for dual-axis certainty scoring."""

    ALARM = "alarm"


BUTLER_LOOKUP_API_ID = f"{DOMAIN}_lookup"
BUTLER_BRIEFING_LOOKUP_API_ID = f"{DOMAIN}_briefing_lookup"
BUTLER_LOOKUP_API_NAME = "HVAC Butler Home Assistant Lookup"


# Canonical Home Assistant state & condition groupings
DEFAULT_HVAC_MODES: tuple[str, ...] = (
    HVACMode.HEAT_COOL,
    HVACMode.HEAT,
    HVACMode.COOL,
    HVACMode.OFF,
)
VALID_HVAC_MODES: frozenset[str] = frozenset(DEFAULT_HVAC_MODES)

HA_WEATHER_CONDITIONS: tuple[str, ...] = (
    ATTR_CONDITION_CLEAR_NIGHT,
    ATTR_CONDITION_CLOUDY,
    ATTR_CONDITION_EXCEPTIONAL,
    ATTR_CONDITION_FOG,
    ATTR_CONDITION_HAIL,
    ATTR_CONDITION_LIGHTNING,
    ATTR_CONDITION_LIGHTNING_RAINY,
    ATTR_CONDITION_PARTLYCLOUDY,
    ATTR_CONDITION_POURING,
    ATTR_CONDITION_RAINY,
    ATTR_CONDITION_SNOWY,
    ATTR_CONDITION_SNOWY_RAINY,
    ATTR_CONDITION_SUNNY,
    ATTR_CONDITION_WINDY,
    ATTR_CONDITION_WINDY_VARIANT,
)
STORM_WEATHER_CONDITIONS: frozenset[str] = frozenset(
    {
        ATTR_CONDITION_SNOWY,
        ATTR_CONDITION_SNOWY_RAINY,
        ATTR_CONDITION_HAIL,
        ATTR_CONDITION_LIGHTNING,
        ATTR_CONDITION_LIGHTNING_RAINY,
        ATTR_CONDITION_POURING,
        ATTR_CONDITION_WINDY,
        ATTR_CONDITION_WINDY_VARIANT,
        ATTR_CONDITION_EXCEPTIONAL,
    }
)
SEVERE_WINTRY_CONDITIONS: frozenset[str] = frozenset(
    {ATTR_CONDITION_SNOWY, ATTR_CONDITION_SNOWY_RAINY, ATTR_CONDITION_EXCEPTIONAL}
)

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
TV_LIKE_MEDIA_PLAYER_DEVICE_CLASSES: frozenset[str] = frozenset(
    {
        MediaPlayerDeviceClass.TV,
        MediaPlayerDeviceClass.PROJECTOR,
    }
)
MEDIA_PLAYER_PLAYING_STATES: tuple[str, ...] = (
    MediaPlayerState.PLAYING,
    MediaPlayerState.BUFFERING,
)
MEDIA_PLAYER_TV_ACTIVE_STATES: tuple[str, ...] = (
    MediaPlayerState.PLAYING,
    MediaPlayerState.BUFFERING,
    MediaPlayerState.ON,
)
SUPPLEMENTAL_PRESENCE_DOMAINS: frozenset[str] = frozenset(
    {
        Platform.LIGHT,
        Platform.SWITCH,
        Platform.MEDIA_PLAYER,
    }
)
WATCHABLE_AREA_DOMAINS: frozenset[str] = frozenset(
    {
        Platform.LIGHT,
        Platform.SWITCH,
        Platform.MEDIA_PLAYER,
        Platform.BINARY_SENSOR,
    }
)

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

# Runtime resilience & AI / weather outage monitoring
PLAN_MAX_AGE = timedelta(hours=30)
AI_OUTAGE_REPAIR_THRESHOLD = timedelta(hours=6)
AI_OUTAGE_ISSUE_ID = "ai_outage"
WEATHER_OUTAGE_REPAIR_THRESHOLD = timedelta(minutes=30)
WEATHER_OUTAGE_ISSUE_ID = "weather_outage"
WEATHER_RECOVERY_DEBOUNCE = timedelta(seconds=10)

# Proactive entity/schedule/lock health Repair Issue thresholds
HEALTH_STARTUP_GRACE = timedelta(minutes=10)
HEALTH_MISSING_ENTITY_THRESHOLD = timedelta(minutes=30)
HEALTH_UNAVAILABLE_ENTITY_THRESHOLD = timedelta(hours=6)
HEALTH_MISSING_SCHEDULE_THRESHOLD = timedelta(minutes=30)
HEALTH_STUCK_LOCK_THRESHOLD = timedelta(minutes=30)
HEALTH_ENTITIES_ISSUE_ID = HealthIssueKind.ENTITIES_UNAVAILABLE.value
HEALTH_MISSING_SCHEDULES_ISSUE_ID = HealthIssueKind.MISSING_SCHEDULES.value
HEALTH_STUCK_EDIT_LOCK_ISSUE_ID = HealthIssueKind.STUCK_EDIT_LOCK.value
NOTEBOOK_ENTITY_DOMAINS: tuple[str, ...] = (
    Platform.BINARY_SENSOR.value,
    Platform.SENSOR.value,
    "person",
    Platform.DEVICE_TRACKER.value,
    Platform.LIGHT.value,
    Platform.SWITCH.value,
    Platform.MEDIA_PLAYER.value,
    Platform.CLIMATE.value,
    Platform.CALENDAR.value,
    Platform.ALARM_CONTROL_PANEL.value,
    "input_boolean",
    "input_number",
    "input_select",
    "schedule",
    Platform.COVER.value,
    Platform.FAN.value,
    Platform.LOCK.value,
)

# Ephemeral watch engine & signal hygiene defaults
DEFAULT_WATCH_TTL = timedelta(hours=4)
MAX_WATCH_TTL = timedelta(hours=12)
MIN_WATCH_RECHECK = timedelta(minutes=1)
MAX_WATCH_TRIGGERS = 10
MAX_ALL_OF_LEAVES = 4
MAX_WATCH_FOR_MINUTES = 720
CERTAINTY_CONTRADICTION_THRESHOLD = 50
UNAVAILABLE_GRACE_PERIOD = timedelta(hours=1)
STATE_CHANGE_COALESCE_PERIOD = timedelta(seconds=5)
TIMER_COALESCE_WINDOW_SECONDS = 300
REGISTRY_REFRESH_DEBOUNCE = timedelta(seconds=2)
RECENT_TRANSITIONS_WINDOW = timedelta(minutes=60)
MAX_RECENT_TRANSITIONS = 12
AI_FAILED_RETRY_LEASE = timedelta(minutes=15)
RECENT_ENDED_EVENT_GRACE = timedelta(minutes=45)
STARTUP_WATCH_SETTLE_DELAY = timedelta(seconds=10)
STARTUP_WATCH_MAX_WAIT = timedelta(seconds=90)
BASELINE_SCHEDULE_POLL_INTERVAL = timedelta(minutes=5)
TEMP_DRIFT_INDOOR_F = 2.0
TEMP_DRIFT_OUTDOOR_F = 12.0
PLANNED_RECOVERY_GRACE_MINUTES = 90
MAX_REFERENCED_ENTITIES = 20
QUESTIONS_CALENDAR_WINDOW_DAYS = 14

# External calendar scanning & proactive Q&A defaults
BUTLER_CALENDAR_ENTITY_ID = "calendar.hvac_butler_notes"
EXTERNAL_CALENDAR_NEAR_SCAN_MINUTES = 5
EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS = 7
EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS = 15
EXTERNAL_CALENDAR_URGENT_HOURS = 48

# Tier-4 External AI + HA MCP Advisor & Calendar Check-In defaults
DEFAULT_ADVISOR_BASE_URL = "https://dlarrick.github.io/hvac-profiles/advisor/v1/"
ADVISOR_CHECKIN_NOTIFICATION_ID = f"{DOMAIN}_advisor_checkin"
QUESTIONS_NOTIFICATION_ID = f"{DOMAIN}_questions"
INITIAL_CHECKIN_DELAY_DAYS = 3
TELEMETRY_RETENTION_DAYS = 90
TELEMETRY_RECENT_WINDOW_DAYS = 30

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
