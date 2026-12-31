"""HVAC Butler coordinator managing nightly planning and intraday event revisions."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.components.climate import HVACMode
from homeassistant.components.persistent_notification import (
    DOMAIN as PERSISTENT_NOTIFICATION_DOMAIN,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_NAME,
    EVENT_HOMEASSISTANT_STARTED,
    Platform,
)
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .ai_validation import (
    extract_json_object,
    is_fingerprint_materially_unchanged,
    is_tool_unsupported_error,
    parse_finite_float,
    serialize_day_blocks,
    serialize_week_schedule,
    validate_briefing_emission,
    validate_spaces_watches,
    validate_triage_emission,
)
from .almanac_store import HouseAlmanacStore
from .briefing_service import (
    async_brief_butler as _brief_butler_impl,
)
from .briefing_service import (
    async_commit_briefing as _commit_briefing_impl,
)
from .briefing_service import (
    async_delete_calendar_event as _delete_calendar_event_impl,
)
from .briefing_service import (
    async_scan_external_calendars as _scan_external_calendars_impl,
)
from .briefing_service import (
    async_sync_urgent_notification as _sync_urgent_notification_impl,
)
from .briefing_service import (
    build_briefing_inventory as _build_briefing_inventory_impl,
)
from .butler_llm_api import ButlerLookupAPI, entity_exists
from .calendar_store import ButlerCalendarEvent, ButlerCalendarStore
from .const import (
    ADVISOR_CHECKIN_NOTIFICATION_ID,
    AI_OUTAGE_ISSUE_ID,
    AI_OUTAGE_REPAIR_THRESHOLD,
    ALARM_TRIGGER_STATES,
    BASELINE_SCHEDULE_POLL_INTERVAL,
    BUTLER_PRESET_NAME,
    CERTAINTY_CONTRADICTION_THRESHOLD,
    CONF_AI_TASK_ENTITY,
    CONF_ALARM_ENTITY,
    CONF_BUTLER_SCHEDULE,
    CONF_CALENDARS,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_MAX_AI_DELTA_F,
    CONF_MAX_COOL_TEMP,
    CONF_MAX_HEAT_TEMP,
    CONF_MIN_COOL_TEMP,
    CONF_MIN_HEAT_TEMP,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    DAYS_OF_WEEK,
    DEFAULT_HVAC_MODES,
    DEFAULT_MAX_AI_DELTA_F,
    DEFAULT_MAX_COOL_TEMP,
    DEFAULT_MAX_HEAT_TEMP,
    DEFAULT_MIN_COOL_TEMP,
    DEFAULT_MIN_HEAT_TEMP,
    DEFAULT_NAME,
    DOMAIN,
    EVENT_BUTLER_UPDATED,
    EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_NEAR_SCAN_MINUTES,
    HVAC_FUSION_DOMAIN,
    HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE,
    INTRADAY_COOLDOWN_PERIOD,
    INVALID_ENTITY_STATES,
    MAX_REFERENCED_ENTITIES,
    MIN_DEADBAND_F,
    MODE_OCCUPIED,
    NIGHTLY_PLAN_HOUR,
    NIGHTLY_PLAN_MINUTE,
    PLAN_MAX_AGE,
    PLANNED_RECOVERY_GRACE_MINUTES,
    STARTUP_WATCH_MAX_WAIT,
    STARTUP_WATCH_SETTLE_DELAY,
    TIMER_COALESCE_WINDOW_SECONDS,
    BriefingMode,
    ButlerStatus,
    CalendarBoundaryPhase,
    JournalKind,
    RetryKind,
    TriggerType,
    WatchWakeReason,
    is_hvac_fusion_installed,
)
from .external_calendars import ExternalCalendarStore, get_own_calendar_entity_ids
from .guardrails import GuardrailConfig
from .health_monitor import HealthMonitor, extract_entity_ids_from_texts
from .journal import HvacButlerJournal
from .notebook_store import ButlerNotebookStore
from .planner_runner import (
    async_run_intraday_revision as _run_intraday_revision_impl,
)
from .planner_runner import (
    async_run_nightly_plan_locked as _run_nightly_plan_locked_impl,
)
from .schedule_store import (
    async_ensure_butler_schedule,
    async_read_schedule,
    async_write_butler_schedule,
)
from .schedule_utils import ScheduleBlock
from .telemetry import ButlerTelemetryStore
from .watch_engine import SpaceWatch
from .watch_manager import (
    SpaceWatchConfig,
    WatchManager,
    WatchStore,
    WatchWakeEvent,
)
from .weather_runtime import WeatherRuntime

_LOGGER = logging.getLogger(__name__)

try:
    from homeassistant.components import ai_task as ha_ai_task
    from homeassistant.components.ai_task.const import (
        DATA_COMPONENT as _AI_TASK_DATA_COMPONENT,
    )
    from homeassistant.components.ai_task.const import (
        DATA_PREFERENCES as _AI_TASK_DATA_PREFERENCES,
    )

    _AI_TASK_SUPPORTS_LLM_API = (
        "llm_api" in inspect.signature(ha_ai_task.async_generate_data).parameters
    )
except (
    ImportError,
    AttributeError,
    ValueError,
):  # pragma: no cover - lightweight test env without hassil
    ha_ai_task = None  # type: ignore[assignment]
    _AI_TASK_DATA_COMPONENT = None  # type: ignore[assignment]
    _AI_TASK_DATA_PREFERENCES = None  # type: ignore[assignment]
    _AI_TASK_SUPPORTS_LLM_API = False

AI_RETRY_DELAYS_SECONDS: tuple[float, ...] = (5.0, 15.0)
_JSON_RETRY_REMINDERS: tuple[str, ...] = (
    (
        "\n\nIMPORTANT: Your previous response could not be parsed as valid JSON. "
        "Be sure to emit ONLY a single properly formatted JSON object matching the exact output structure specified above."
    ),
    (
        "\n\nCRITICAL: Your previous responses were not valid JSON. "
        "Be certain your entire response is raw, syntactically valid JSON conforming strictly to the Output schema in the prompt above "
        "(double-quoted keys/strings, no trailing commas, no markdown or commentary outside the JSON object)."
    ),
)


async def async_unregister_fusion_presets(
    hass: HomeAssistant, climate_entities: list[str]
) -> None:
    """Unregister the dynamic 'Butler' preset from hvac_fusion climate entities."""
    if not climate_entities or not hass.services.has_service(
        HVAC_FUSION_DOMAIN, "unregister_space_preset"
    ):
        return
    for climate_eid in climate_entities:
        await hass.services.async_call(
            HVAC_FUSION_DOMAIN,
            "unregister_space_preset",
            {
                ATTR_ENTITY_ID: climate_eid,
                "preset_name": BUTLER_PRESET_NAME,
            },
            blocking=True,
        )


def derive_space_id_and_name(
    hass: HomeAssistant, climate_entity_id: str
) -> tuple[str, str]:
    """Derive canonical (space_id, friendly_name) from a target climate entity."""
    state = hass.states.get(climate_entity_id)
    if state is not None:
        space_id = state.attributes.get("space_id")
        friendly = state.attributes.get("friendly_name")
        if space_id:
            name = str(friendly or space_id).removesuffix(" Space").strip()
            return slugify(str(space_id)), name or str(space_id)
        if friendly:
            clean = str(friendly).removesuffix(" Space").strip()
            return slugify(clean), clean

    raw_slug = climate_entity_id.removeprefix("climate.").removesuffix("_space")
    return slugify(raw_slug), raw_slug.replace("_", " ").title()


_extract_json_object = extract_json_object


class HvacButlerCoordinator:
    """Central runtime coordinator for HVAC Butler."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, config: dict[str, Any]
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.config = config

        # Runtime observability state
        self.status: str = ButlerStatus.IDLE
        self.last_nightly_run: str | None = None
        self.last_intraday_run: str | None = None
        self.last_error: str | None = None
        self.last_trigger: dict[str, Any] | None = None

        self.daily_plan_headline: str = "No nightly plan yet"
        self.daily_plan_summary: str = "No nightly plan generated yet."
        self.space_daily_summaries: dict[str, str] = {}
        self.intraday_headline: str = "No intraday revisions yet"
        self.intraday_explanation: str = "No intraday revisions yet."
        self.space_intraday_explanations: dict[str, str] = {}

        # Resolved butler schedule entity_ids keyed by space_id
        self.butler_schedules: dict[str, str] = {}
        self._registered_fusion_climates: list[str] = []

        # Listeners, watch manager, anti-spam fingerprints, and observer callbacks
        self._unloaded: bool = False
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._watch_save_task: asyncio.Task[Any] | None = None
        self._watch_save_dirty: bool = False
        self._unsub_listeners: list[Callable[[], None]] = []
        self._deferred_cancels: dict[str, Callable[[], None]] = {}
        self._last_wake_watch_by_space: dict[str, SpaceWatch] = {}
        self._last_wake_event_seq_by_space: dict[str, int | None] = {}
        self._last_intraday_by_space: dict[str, datetime] = {}
        self._causal_seq: int = 0
        self._last_causal_event: tuple[Event, int] | None = None
        self._last_ai_prompt_seq_by_space: dict[str, int] = {}
        self._last_ai_fingerprint_by_space: dict[str, dict[str, Any]] = {}
        self._baseline_schedule_fingerprints: dict[str, tuple[Any, ...]] = {}
        self._pending_baseline_fingerprints: dict[str, tuple[Any, ...]] = {}
        self._dirty_baseline_spaces: set[str] = set()
        self._baseline_poll_lock = asyncio.Lock()
        self._entity_listeners: list[Callable[[], None]] = []
        self._calendar_boundary_cancel: Callable[[], None] | None = None
        self._calendar_boundary_token: int = 0
        self._next_calendar_boundary_utc: datetime | None = None
        self._schedule_write_lock = asyncio.Lock()
        self._planning_lock = asyncio.Lock()
        self._startup_unsubs: list[Callable[[], None]] = []
        self._startup_cap_cancel: Callable[[], None] | None = None
        self._startup_settle_cancel: Callable[[], None] | None = None
        self._ai_outage_started_utc: datetime | None = None
        self._ai_outage_issue_active: bool = False
        self._ai_issue_verified_clear: bool = False
        self._weather_runtime = WeatherRuntime(
            hass,
            entry_id=entry_id,
            get_config=lambda: self.config,
            is_unloaded=lambda: self._unloaded,
            on_recovery_ready=self._on_weather_recovery_ready,
            call_later_fn=lambda h, delay, cb: async_call_later(h, delay, cb),
            utc_now_fn=lambda: datetime.now(UTC),
        )
        self.journal = HvacButlerJournal(hass)
        self.calendar_store = ButlerCalendarStore(hass)
        self.notebook_store = ButlerNotebookStore(hass)
        self.almanac_store = HouseAlmanacStore(hass)
        self.external_calendars = ExternalCalendarStore(hass)
        self.telemetry = ButlerTelemetryStore(hass)
        self._health_monitor = HealthMonitor(
            hass,
            entry_id=entry_id,
            get_config=lambda: self.config,
            get_notebook_notes=lambda: list(self.notebook_store.notes),
            is_unloaded=lambda: self._unloaded,
            utc_now_fn=lambda: datetime.now(UTC),
        )
        self._lookup_api = ButlerLookupAPI(
            hass,
            include_history=False,
            on_tool_call=self.telemetry.record_tool_call,
        )
        self._briefing_lookup_api = ButlerLookupAPI(
            hass,
            include_history=True,
            almanac_store=self.almanac_store,
            on_tool_call=self.telemetry.record_tool_call,
        )
        self.watch_store = WatchStore(hass)
        self.watch_manager = WatchManager(
            hass,
            self._handle_watch_wake,
            get_alarm_state=self._get_current_alarm_state,
            get_alarm_last_changed=self._get_current_alarm_last_changed,
            on_watch_persisted=self._handle_watch_persisted,
            next_causal_seq=self._next_causal_seq,
        )
        self._calendar_scan_lock = asyncio.Lock()
        self._startup_scan_cancel: Callable[[], None] | None = None

    @property
    def guardrails(self) -> GuardrailConfig:
        """Build GuardrailConfig from active options."""
        return GuardrailConfig(
            min_heat_temp=float(
                self.config.get(CONF_MIN_HEAT_TEMP, DEFAULT_MIN_HEAT_TEMP)
            ),
            max_heat_temp=float(
                self.config.get(CONF_MAX_HEAT_TEMP, DEFAULT_MAX_HEAT_TEMP)
            ),
            min_cool_temp=float(
                self.config.get(CONF_MIN_COOL_TEMP, DEFAULT_MIN_COOL_TEMP)
            ),
            max_cool_temp=float(
                self.config.get(CONF_MAX_COOL_TEMP, DEFAULT_MAX_COOL_TEMP)
            ),
            min_deadband=MIN_DEADBAND_F,
            max_ai_delta_f=float(
                self.config.get(CONF_MAX_AI_DELTA_F, DEFAULT_MAX_AI_DELTA_F)
            ),
        )

    @property
    def spaces(self) -> list[dict[str, Any]]:
        """Return configured spaces."""
        return list(self.config.get(CONF_SPACES, []))

    @property
    def configured_calendars(self) -> list[str]:
        """Return configured read-only external calendar entity IDs (excluding Butler's own)."""
        own_calendars = get_own_calendar_entity_ids(self.hass)
        return [
            str(c).strip()
            for c in (self.config.get(CONF_CALENDARS) or [])
            if c and str(c).strip() not in own_calendars
        ]

    @property
    def configured_weather_entities(self) -> list[str]:
        """Return deduplicated ordered list of configured weather.* entities."""
        return self._weather_runtime.configured_entities

    @property
    def _weather_degraded(self) -> bool:
        return self._weather_runtime.degraded

    @_weather_degraded.setter
    def _weather_degraded(self, value: bool) -> None:
        self._weather_runtime.degraded = value

    @property
    def _weather_outage_started_utc(self) -> datetime | None:
        return self._weather_runtime.outage_started_utc

    @_weather_outage_started_utc.setter
    def _weather_outage_started_utc(self, value: datetime | None) -> None:
        self._weather_runtime.outage_started_utc = value

    def build_device_info(self, *, name: str | None = None) -> DeviceInfo:
        """Build shared Home Assistant DeviceInfo for all Butler entity platforms."""
        device_name = (
            name or str(self.config.get(CONF_NAME) or DEFAULT_NAME) or DEFAULT_NAME
        )
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry_id)},
            name=device_name,
            manufacturer="HVAC Butler",
            model="Contextual Climate Supervisor",
        )

    async def async_sync_persistent_notification(
        self,
        notification_id: str,
        *,
        title: str | None = None,
        message: str | None = None,
    ) -> None:
        """Create/update a persistent notification when `message` is given, or dismiss otherwise."""
        if message:
            if self.hass.services.has_service(PERSISTENT_NOTIFICATION_DOMAIN, "create"):
                await self.hass.services.async_call(
                    PERSISTENT_NOTIFICATION_DOMAIN,
                    "create",
                    {
                        "notification_id": notification_id,
                        "title": title or DEFAULT_NAME,
                        "message": message,
                    },
                    blocking=False,
                )
        elif self.hass.services.has_service(PERSISTENT_NOTIFICATION_DOMAIN, "dismiss"):
            await self.hass.services.async_call(
                PERSISTENT_NOTIFICATION_DOMAIN,
                "dismiss",
                {"notification_id": notification_id},
                blocking=False,
            )

    def _on_weather_recovery_ready(self) -> None:
        """Spawn catch-up replan + intraday reconciliation when weather recovers."""
        self._spawn_task(
            self.async_replan_and_reconcile(
                trigger_event={
                    "type": TriggerType.WEATHER_RECOVERED.value,
                    "summary": "Weather forecast recovered",
                },
                weather_recovered=True,
            )
        )

    def get_pending_questions_payload(self) -> list[dict[str, Any]]:
        """Return serialized pending external calendar questions sorted soonest-first."""
        return [
            rec.to_question_dict()
            for rec in self.external_calendars.get_pending_questions(dt_util.now())
        ]

    def register_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Register an entity state update callback."""
        self._entity_listeners.append(cb)

        def _remove() -> None:
            if cb in self._entity_listeners:
                self._entity_listeners.remove(cb)

        return _remove

    def _notify_entities(self) -> None:
        for cb in list(self._entity_listeners):
            cb()
        self.hass.bus.async_fire(
            EVENT_BUTLER_UPDATED,
            {
                "status": self.status,
                "last_nightly_run": self.last_nightly_run,
                "last_intraday_run": self.last_intraday_run,
            },
        )

    def notify_state_changed(self) -> None:
        """Public helper for entity platforms to broadcast coordinator state updates."""
        self._notify_entities()

    def _spawn_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any] | None:
        """Spawn a tracked background task unless the coordinator is unloaded."""
        if self._unloaded:
            coro.close()
            return None
        task = self.hass.async_create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _get_valid_latest_plan_spaces(self, now_utc: datetime) -> dict[str, Any]:
        """Return latest nightly plan's spaces dict only if within active planning horizon."""
        latest_plan = self.journal.get_latest_plan()
        if not isinstance(latest_plan, dict):
            return {}
        raw_ts = latest_plan.get("timestamp")
        if not isinstance(raw_ts, str) or not raw_ts:
            return {}
        parsed_ts = dt_util.parse_datetime(raw_ts)
        if parsed_ts is None:
            return {}
        if parsed_ts.tzinfo is None:
            parsed_ts = parsed_ts.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
        if (now_utc - dt_util.as_utc(parsed_ts)) > PLAN_MAX_AGE:
            return {}
        spaces = latest_plan.get("spaces")
        return spaces if isinstance(spaces, dict) else {}

    def get_ai_outage_status(self) -> dict[str, Any]:
        """Return current continuous AI outage tracking state for diagnostics."""
        issue_active = (
            self._ai_outage_issue_active
            or ir.async_get(self.hass).async_get_issue(DOMAIN, AI_OUTAGE_ISSUE_ID)
            is not None
        )
        return {
            "active": self._ai_outage_started_utc is not None or issue_active,
            "started_at_utc": (
                self._ai_outage_started_utc.isoformat()
                if self._ai_outage_started_utc is not None
                else None
            ),
            "repair_issue_raised": issue_active,
        }

    def _record_ai_success(self) -> None:
        """Clear any active continuous AI outage state and HA Repair Issue."""
        had_outage = self._ai_outage_started_utc is not None
        self._ai_outage_started_utc = None
        if (
            had_outage
            or self._ai_outage_issue_active
            or not self._ai_issue_verified_clear
        ):
            ir.async_delete_issue(self.hass, DOMAIN, AI_OUTAGE_ISSUE_ID)
            self._ai_outage_issue_active = False
            self._ai_issue_verified_clear = True

    def _record_ai_failure(self, err: Exception) -> None:
        """Track continuous AI outage duration and raise an HA Repair Issue past threshold."""
        now_utc = datetime.now(UTC)
        if self._ai_outage_started_utc is None:
            self._ai_outage_started_utc = now_utc
        elapsed = now_utc - self._ai_outage_started_utc
        if elapsed >= AI_OUTAGE_REPAIR_THRESHOLD and not self._unloaded:
            raw_msg = str(err).strip()
            short_err = raw_msg.splitlines()[0][:200] if raw_msg else type(err).__name__
            hours = max(1, int(elapsed.total_seconds() // 3600))
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                AI_OUTAGE_ISSUE_ID,
                config_entry_id=self.entry_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=AI_OUTAGE_ISSUE_ID,
                translation_placeholders={
                    "hours": str(hours),
                    "error": short_err,
                },
            )
            self._ai_outage_issue_active = True
            self._ai_issue_verified_clear = False

    def get_weather_status(self) -> dict[str, Any]:
        """Return current weather failover & outage tracking state for diagnostics."""
        return self._weather_runtime.get_status()

    def get_health_status(self) -> dict[str, Any]:
        """Return proactive entity/schedule/lock Repair Issue monitoring status."""
        return self._health_monitor.get_status()

    def check_health(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Run proactive dependency health check and sync HA Repair Issues."""
        return self._health_monitor.check_health(now_utc=now_utc)

    def _disarm_weather_recovery_listener(self) -> None:
        """Cancel any armed one-shot weather recovery listener and debounce timer."""
        self._weather_runtime.disarm_recovery_listener()

    def _arm_weather_recovery_listener(self) -> None:
        """Arm a one-shot listener to re-run the nightly plan when weather recovers."""
        self._weather_runtime.arm_recovery_listener()

    def _is_calendar_boundary_covered(
        self, ev: ButlerCalendarEvent, boundary_utc: datetime, now_utc: datetime
    ) -> bool:
        """Return True if a valid non-heuristic AI run already incorporated this event version."""
        entries = self.journal.entries
        if not entries:
            return False

        configured_spaces = set(self._get_spaces_by_id().keys())
        ev_spaces = ev.affected_space_ids()
        required_spaces = set(ev_spaces) if ev_spaces is not None else configured_spaces
        ev_mod_utc = ev.last_modified_utc()
        boundary_local = dt_util.as_local(boundary_utc)
        if (
            boundary_local.hour == 0
            and boundary_local.minute == 0
            and boundary_local.second == 0
            and boundary_local.microsecond == 0
        ):
            effective_date = (boundary_local - timedelta(microseconds=1)).date()
        else:
            effective_date = boundary_local.date()

        for entry in entries:
            kind = entry.get("kind")
            if kind not in (JournalKind.PLAN, JournalKind.INTRADAY):
                continue
            if (
                entry.get("heuristic") is True
                or entry.get("status") == ButlerStatus.ERROR
            ):
                continue
            raw_ts = entry.get("timestamp")
            if not isinstance(raw_ts, str) or not raw_ts:
                continue
            parsed_ts = dt_util.parse_datetime(raw_ts)
            if parsed_ts is None:
                continue
            if parsed_ts.tzinfo is None:
                parsed_ts = parsed_ts.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
            entry_utc = dt_util.as_utc(parsed_ts)
            if (now_utc - entry_utc) > PLAN_MAX_AGE or entry_utc > boundary_utc:
                continue
            if ev_mod_utc is not None and entry_utc < ev_mod_utc:
                continue

            entry_local = dt_util.as_local(entry_utc)
            if kind == JournalKind.PLAN:
                covered_dates = {
                    entry_local.date(),
                    (entry_local + timedelta(days=1)).date(),
                }
            else:
                covered_dates = {entry_local.date()}
            if effective_date not in covered_dates:
                continue

            entry_spaces = entry.get("spaces")
            if not isinstance(entry_spaces, dict):
                continue
            if kind == JournalKind.INTRADAY:
                # A no-op run woken by an unrelated sensor never reasoned about this
                # event; only runs triggered by calendar/notebook changes, or that
                # actually changed a required space's schedule, count as covering.
                trig = entry.get("trigger")
                trig_type = trig.get("type") if isinstance(trig, dict) else None
                reasoned_about_events = trig_type in (
                    TriggerType.CALENDAR_EVENT,
                    TriggerType.NOTEBOOK_UPDATED,
                ) or any(
                    isinstance(entry_spaces.get(sid), dict)
                    and entry_spaces[sid].get("changed")
                    for sid in (required_spaces or entry_spaces.keys())
                )
                if not reasoned_about_events:
                    continue
            if required_spaces:
                if not required_spaces.issubset(entry_spaces.keys()):
                    continue
                if any(
                    isinstance(entry_spaces[sid], dict)
                    and entry_spaces[sid].get("fallback")
                    for sid in required_spaces
                ):
                    continue
            return True
        return False

    def _get_uncovered_future_boundaries(
        self, after_utc: datetime, *, reference_now_utc: datetime | None = None
    ) -> list[tuple[datetime, str, ButlerCalendarEvent]]:
        """Return future timed boundaries not already covered by an active valid plan."""
        now_ref = reference_now_utc or datetime.now(UTC)
        return [
            (ts_utc, phase, ev)
            for ts_utc, phase, ev in self.calendar_store.get_future_boundaries(
                after_utc
            )
            if not self._is_calendar_boundary_covered(ev, ts_utc, now_ref)
        ]

    def reschedule_calendar_boundary(self, *, after: datetime | None = None) -> None:
        """Schedule a single point-in-time trigger for the next uncovered timed calendar boundary."""
        if self._calendar_boundary_cancel is not None:
            self._calendar_boundary_cancel()
            self._calendar_boundary_cancel = None
        self._calendar_boundary_token += 1
        self._next_calendar_boundary_utc = None

        if self._unloaded:
            return

        now_utc = datetime.now(UTC)
        uncovered = self._get_uncovered_future_boundaries(
            after or now_utc, reference_now_utc=now_utc
        )
        if not uncovered:
            return
        boundary_utc = uncovered[0][0]
        boundary_items = [
            (phase, ev) for ts_utc, phase, ev in uncovered if ts_utc == boundary_utc
        ]
        token = self._calendar_boundary_token
        self._next_calendar_boundary_utc = boundary_utc

        @callback
        def _on_boundary(
            _now: datetime,
            _bdt_utc: datetime = boundary_utc,
            _items: list[tuple[str, ButlerCalendarEvent]] = boundary_items,
            _tok: int = token,
        ) -> None:
            if self._unloaded or self._calendar_boundary_token != _tok:
                return
            self._calendar_boundary_cancel = None
            self._calendar_boundary_token += 1
            self._next_calendar_boundary_utc = None

            eval_utc = max(datetime.now(UTC), _bdt_utc)
            window_end_utc = eval_utc + timedelta(seconds=TIMER_COALESCE_WINDOW_SECONDS)
            extra_cal = [
                (phase, ev)
                for ts_utc, phase, ev in self._get_uncovered_future_boundaries(
                    _bdt_utc, reference_now_utc=eval_utc
                )
                if ts_utc <= window_end_utc
            ]
            all_cal_items = [*_items, *extra_cal]
            swept_rechecks = self.watch_manager.sweep_due_rechecks(
                window_end_utc, now_utc=eval_utc
            )
            self._dispatch_batched_timer_intraday(
                recheck_wakes=swept_rechecks,
                calendar_items=all_cal_items,
            )
            self.reschedule_calendar_boundary(after=window_end_utc)
            self._notify_entities()

        self._calendar_boundary_cancel = async_track_point_in_time(
            self.hass, _on_boundary, boundary_utc
        )

    def _get_location_context(self) -> dict[str, Any]:
        """Return compact location metadata from Home Assistant config."""
        location_context: dict[str, Any] = {}
        ha_cfg = getattr(self.hass, "config", None)
        if ha_cfg is not None:
            lat = getattr(ha_cfg, "latitude", None)
            lon = getattr(ha_cfg, "longitude", None)
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                location_context["latitude"] = round(float(lat), 1)
                location_context["longitude"] = round(float(lon), 1)
            elev = getattr(ha_cfg, "elevation", None)
            if isinstance(elev, (int, float)):
                location_context["elevation_m"] = round(float(elev))
            tz = getattr(ha_cfg, "time_zone", None)
            if tz:
                location_context["time_zone"] = str(tz)
        return location_context

    def get_space_name_map(self) -> dict[str, str]:
        """Return ordered {space_id: friendly_name} map for all configured spaces."""
        names: dict[str, str] = {}
        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            names[space_id] = space_name
        return names

    def _build_briefing_inventory(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Build fresh space summaries and uniform live entity inventory for Call Butler."""
        return _build_briefing_inventory_impl(
            self, derive_space_fn=derive_space_id_and_name
        )

    @staticmethod
    def _get_plan_period_start(now_local: datetime) -> datetime:
        """Return the start of the active planning period (yesterday's 21:00 plan)."""
        return (now_local - timedelta(days=1)).replace(
            hour=NIGHTLY_PLAN_HOUR,
            minute=NIGHTLY_PLAN_MINUTE,
            second=0,
            microsecond=0,
        )

    def _calendar_snapshot(
        self, start_dt: datetime, end_dt: datetime
    ) -> list[dict[str, Any]]:
        """Return a comparable snapshot of calendar occurrences overlapping [start_dt, end_dt)."""
        return [
            ev.to_prompt_dict()
            for ev in self.calendar_store.get_events_in_range(start_dt, end_dt)
        ]

    async def async_replan_and_reconcile(
        self,
        *,
        trigger_event: dict[str, Any],
        weather_recovered: bool = False,
    ) -> None:
        """Re-run the live-aware macro-planner in a single call with trigger & active context."""
        async with self._planning_lock:
            if self._unloaded:
                return
            if weather_recovered and not self._weather_degraded:
                return
            if weather_recovered:
                self._disarm_weather_recovery_listener()
            await self._async_run_nightly_plan_locked(
                manual=False,
                weather_recovered=weather_recovered,
                trigger_event=trigger_event,
            )

    async def async_delete_calendar_event(
        self,
        uid: str,
        *,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> bool:
        """Delete a Butler calendar event and re-plan+reconcile if it touched the active planning period."""
        return await _delete_calendar_event_impl(
            self,
            uid,
            recurrence_id=recurrence_id,
            recurrence_range=recurrence_range,
            now_local_fn=dt_util.now,
        )

    async def async_brief_butler(
        self,
        messages: list[dict[str, str]],
        *,
        finalize: bool = False,
        user_name: str | None = None,
        session_id: str | None = None,
        mode: BriefingMode = BriefingMode.GENERAL,
    ) -> dict[str, Any]:
        """Run one conversational briefing turn via ai_task.generate_data."""
        return await _brief_butler_impl(
            self,
            messages,
            finalize=finalize,
            user_name=user_name,
            session_id=session_id,
            mode=mode,
            now_local_fn=dt_util.now,
        )

    async def async_commit_briefing(
        self,
        messages: list[dict[str, str]],
        proposed_actions: list[dict[str, Any]] | None = None,
        proposed_note_actions: list[dict[str, Any]] | None = None,
        proposed_question_resolutions: list[dict[str, Any]] | None = None,
        proposed_almanac_actions: list[dict[str, Any]] | None = None,
        proposed_comfort_boost_actions: list[dict[str, Any]] | None = None,
        proposed_room_override_actions: list[dict[str, Any]] | None = None,
        *,
        user_name: str | None = None,
        session_id: str | None = None,
        mode: BriefingMode = BriefingMode.GENERAL,
    ) -> dict[str, Any]:
        """Finalize and commit calendar, standing notebook, Almanac, comfort boost, room override & question actions."""
        return await _commit_briefing_impl(
            self,
            messages,
            proposed_actions,
            proposed_note_actions,
            proposed_question_resolutions,
            proposed_almanac_actions,
            proposed_comfort_boost_actions,
            proposed_room_override_actions,
            user_name=user_name,
            session_id=session_id,
            mode=mode,
            derive_space_fn=derive_space_id_and_name,
            now_local_fn=dt_util.now,
        )

    async def async_sync_urgent_notification(self) -> None:
        """Create/update persistent_notification for urgent (<48h) calendar questions, or dismiss when clear."""
        await _sync_urgent_notification_impl(self, now_local_fn=dt_util.now)

    async def async_scan_external_calendars(self, *, days: int = 2) -> dict[str, int]:
        """Scan configured external calendars, sync time/delete changes, and AI-triage new/edited events."""
        return await _scan_external_calendars_impl(
            self, days=days, now_local_fn=dt_util.now
        )

    def get_spaces_summary(self) -> list[dict[str, Any]]:
        """Return configured spaces with live preset metadata for dashboard cards."""
        result: list[dict[str, Any]] = []
        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            _curr_temp, preset, _modes, is_locked = self._get_climate_info(climate_eid)
            st = self.hass.states.get(climate_eid)
            preset_modes = (
                st.attributes.get("preset_modes") if st is not None else None
            ) or []
            result.append(
                {
                    "space_id": space_id,
                    "name": space_name,
                    "climate_entity": climate_eid,
                    "butler_schedule": self.butler_schedules.get(space_id),
                    "default_mode": space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
                    "active_preset": preset,
                    "supports_butler_preset": BUTLER_PRESET_NAME in preset_modes,
                    "locked": is_locked,
                }
            )
        return result

    async def async_setup(self) -> None:
        """Ensure native butler schedules exist and attach nightly + intraday listeners."""
        await self.journal.async_load()
        await self.calendar_store.async_load()
        await self.notebook_store.async_load()
        await self.almanac_store.async_load()
        await self.external_calendars.async_load()
        await self.telemetry.async_load()
        await self.watch_store.async_load()
        has_fusion = is_hvac_fusion_installed(self.hass)
        await self.calendar_store.async_seed_initial_checkin_if_needed(
            has_fusion=has_fusion,
            almanac_empty=not bool(self.almanac_store.entries),
        )
        await self.async_sync_advisor_checkin_notification()
        self.reschedule_calendar_boundary()
        # 1. Ensure native schedule.<space>_butler exists for each configured space
        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            explicit_sched = space_conf.get(CONF_BUTLER_SCHEDULE)
            butler_schedule_eid = explicit_sched or await async_ensure_butler_schedule(
                self.hass, space_id, space_name
            )
            if butler_schedule_eid:
                self.butler_schedules[space_id] = butler_schedule_eid
                # Progressive enhancement: auto-wire "Butler" preset on hvac_fusion spaces
                if self.hass.services.has_service(
                    HVAC_FUSION_DOMAIN, "register_space_preset"
                ):
                    await self.hass.services.async_call(
                        HVAC_FUSION_DOMAIN,
                        "register_space_preset",
                        {
                            ATTR_ENTITY_ID: climate_eid,
                            "preset_name": BUTLER_PRESET_NAME,
                            "schedule_entity": butler_schedule_eid,
                        },
                        blocking=True,
                    )
                    self._registered_fusion_climates.append(climate_eid)

        # 2. Schedule nightly macro-planner at 21:00 local time and daily 09:00 advisor check-in check
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass,
                self._handle_nightly_timer,
                hour=NIGHTLY_PLAN_HOUR,
                minute=NIGHTLY_PLAN_MINUTE,
                second=0,
            )
        )
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass,
                self._handle_advisor_checkin_timer,
                hour=9,
                minute=0,
                second=0,
            )
        )

        # 3. Subscribe to alarm transitions (if configured)
        alarm_eid = self.config.get(CONF_ALARM_ENTITY)
        if alarm_eid:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, [alarm_eid], self._handle_alarm_change
                )
            )

        # 4. Configure ephemeral watch manager across ALL configured spaces
        watch_configs: list[SpaceWatchConfig] = []
        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            space_id, _ = derive_space_id_and_name(self.hass, climate_eid)
            sensors = [
                str(s) for s in (space_conf.get(CONF_PRESENCE_SENSORS) or []) if s
            ]
            watch_configs.append(
                SpaceWatchConfig(
                    space_id=space_id,
                    sensors=sensors,
                    default_mode=space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
                    has_unoccupied_schedule=bool(
                        space_conf.get(CONF_UNOCCUPIED_SCHEDULE)
                    ),
                )
            )
        await self.watch_store.async_prune_spaces(
            {cfg.space_id for cfg in watch_configs}
        )
        persisted_watches = self.watch_store.get_persisted_watches()
        self.watch_manager.configure(
            watch_configs,
            persisted_watches=persisted_watches,
            defer_arming=True,
        )
        self._init_startup_watch_gate()

        # 5. Debounced baseline schedule edit monitor (catches occupied/unoccupied edits)
        self._health_monitor.reset_startup_clock()
        await self._async_seed_baseline_fingerprints()
        self._unsub_listeners.append(
            async_track_time_interval(
                self.hass,
                self._handle_baseline_schedule_poll,
                BASELINE_SCHEDULE_POLL_INTERVAL,
            )
        )

        # 6. External calendar awareness: 5-min near-term scan + startup far-term scan
        if self.configured_calendars:
            self._unsub_listeners.append(
                async_track_time_interval(
                    self.hass,
                    self._handle_near_calendar_scan,
                    timedelta(minutes=EXTERNAL_CALENDAR_NEAR_SCAN_MINUTES),
                )
            )

            @callback
            def _run_startup_scan(_now: datetime) -> None:
                self._startup_scan_cancel = None
                self._spawn_task(
                    self.async_scan_external_calendars(
                        days=EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS
                    )
                )

            self._startup_scan_cancel = async_call_later(
                self.hass, 15.0, _run_startup_scan
            )

    async def async_unload(self, *, unregister_presets: bool = False) -> None:
        """Cancel all timers, listeners, and background tasks; optionally unregister presets."""
        self._unloaded = True

        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()
        self._cancel_startup_watch_gate()

        self.watch_manager.clear()
        self._last_ai_fingerprint_by_space.clear()
        self._baseline_schedule_fingerprints.clear()
        self._pending_baseline_fingerprints.clear()
        self._dirty_baseline_spaces.clear()

        for cancel in self._deferred_cancels.values():
            cancel()
        self._deferred_cancels.clear()
        self._last_wake_watch_by_space.clear()

        if self._startup_scan_cancel is not None:
            self._startup_scan_cancel()
            self._startup_scan_cancel = None

        self._disarm_weather_recovery_listener()
        self._health_monitor.clear_tracking()

        if self._calendar_boundary_cancel is not None:
            self._calendar_boundary_cancel()
            self._calendar_boundary_cancel = None
        self._calendar_boundary_token += 1
        self._next_calendar_boundary_utc = None

        if self._watch_save_task is not None:
            pending_save = self._watch_save_task
            self._watch_save_task = None
            await asyncio.gather(pending_save, return_exceptions=True)
        if self._watch_save_dirty:
            self._watch_save_dirty = False
            await self.watch_store.async_flush()

        if self._background_tasks:
            pending = list(self._background_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._background_tasks.clear()

        if unregister_presets and self._registered_fusion_climates:
            await async_unregister_fusion_presets(
                self.hass, list(self._registered_fusion_climates)
            )
        self._registered_fusion_climates.clear()

    async def _async_flush_watches_loop(self) -> None:
        """Coalesced persistence flush loop so rapid multi-space watch updates write cleanly."""
        try:
            while self._watch_save_dirty:
                self._watch_save_dirty = False
                await self.watch_store.async_flush()
        finally:
            self._watch_save_task = None
            if self._watch_save_dirty and not self._unloaded:
                task = self.hass.async_create_task(self._async_flush_watches_loop())
                self._watch_save_task = None if task.done() else task

    @callback
    def _handle_watch_persisted(self, space_id: str, watch: SpaceWatch) -> None:
        """Stage updated per-space watch in memory and schedule a coalesced disk flush."""
        self.watch_store.stage_watch(space_id, watch)
        self._watch_save_dirty = True
        if (
            self._watch_save_task is None or self._watch_save_task.done()
        ) and not self._unloaded:
            task = self.hass.async_create_task(self._async_flush_watches_loop())
            self._watch_save_task = None if task.done() else task

    def _cancel_startup_watch_gate(self) -> None:
        for unsub in self._startup_unsubs:
            unsub()
        self._startup_unsubs.clear()
        if self._startup_cap_cancel is not None:
            self._startup_cap_cancel()
            self._startup_cap_cancel = None
        if self._startup_settle_cancel is not None:
            self._startup_settle_cancel()
            self._startup_settle_cancel = None

    def _get_required_startup_entities(self) -> set[str]:
        required = set(self.watch_manager.get_required_startup_entities())
        alarm_eid = str(self.config.get(CONF_ALARM_ENTITY) or "").strip().lower()
        if alarm_eid:
            required.add(alarm_eid)
        for space_conf in self.spaces:
            climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip().lower()
            if climate_eid:
                required.add(climate_eid)
        return required

    def _get_offline_startup_entities(self) -> set[str]:
        offline: set[str] = set()
        for eid in self._get_required_startup_entities():
            st = self.hass.states.get(eid)
            if st is None or str(st.state).strip().lower() in INVALID_ENTITY_STATES:
                offline.add(eid)
        return offline

    def _init_startup_watch_gate(self) -> None:
        """Gate watch activation during HA boot until started + entities online; hot-reload activates immediately."""
        if self.hass.state == CoreState.running:
            # HA is already running (hot reload / Options Flow save): never deafen spaces for 90s
            # over a dead sensor; activate immediately against current live states.
            self.watch_manager.activate_after_startup()
            return

        @callback
        def _on_ha_started(_event: Event) -> None:
            # async_listen_once already removed this listener before invoking callback
            self._startup_unsubs.clear()
            if not self._unloaded:
                self._begin_startup_entity_wait()

        self._startup_unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_ha_started)
        )

    @callback
    def _begin_startup_entity_wait(self) -> None:
        """Wait for all climate, alarm & watch entities to come online (capped at 90s), then settle 10s."""
        if self._unloaded:
            return
        self._cancel_startup_watch_gate()
        required = self._get_required_startup_entities()
        if not self._get_offline_startup_entities():
            self._arm_startup_settle_timer()
            return

        @callback
        def _on_entity_state(_event: Event) -> None:
            if self._unloaded:
                return
            if not self._get_offline_startup_entities():
                self._arm_startup_settle_timer()

        self._startup_unsubs.append(
            async_track_state_change_event(
                self.hass, sorted(required), _on_entity_state
            )
        )

        @callback
        def _on_max_wait(_now: datetime) -> None:
            self._startup_cap_cancel = None
            if not self._unloaded:
                _LOGGER.debug(
                    "Startup readiness cap (%ss) elapsed with offline entities %s; activating watches",
                    int(STARTUP_WATCH_MAX_WAIT.total_seconds()),
                    sorted(self._get_offline_startup_entities()),
                )
                self._cancel_startup_watch_gate()
                self.watch_manager.activate_after_startup()

        self._startup_cap_cancel = async_call_later(
            self.hass,
            STARTUP_WATCH_MAX_WAIT.total_seconds(),
            _on_max_wait,
        )

    @callback
    def _arm_startup_settle_timer(self) -> None:
        """Schedule brief settle window before activating restored watches."""
        if self._unloaded or self._startup_settle_cancel is not None:
            return
        for unsub in self._startup_unsubs:
            unsub()
        self._startup_unsubs.clear()
        if self._startup_cap_cancel is not None:
            self._startup_cap_cancel()
            self._startup_cap_cancel = None

        @callback
        def _on_settle(_now: datetime) -> None:
            self._startup_settle_cancel = None
            if not self._unloaded:
                self.watch_manager.activate_after_startup()

        self._startup_settle_cancel = async_call_later(
            self.hass,
            STARTUP_WATCH_SETTLE_DELAY.total_seconds(),
            _on_settle,
        )

    def _get_current_alarm_state(self) -> str | None:
        """Return normalized live alarm state, or None if unconfigured/unavailable."""
        alarm_eid = self.config.get(CONF_ALARM_ENTITY)
        if not alarm_eid:
            return None
        alarm_st = self.hass.states.get(alarm_eid)
        if alarm_st is None:
            return None
        val = str(alarm_st.state).strip().lower()
        return None if val in INVALID_ENTITY_STATES else val

    def _get_current_alarm_last_changed(self) -> datetime | None:
        """Return UTC last_changed timestamp of the configured alarm entity, if valid."""
        alarm_eid = self.config.get(CONF_ALARM_ENTITY)
        if not alarm_eid:
            return None
        alarm_st = self.hass.states.get(alarm_eid)
        if alarm_st is None or alarm_st.last_changed is None:
            return None
        val = str(alarm_st.state).strip().lower()
        if val in INVALID_ENTITY_STATES:
            return None
        lc = alarm_st.last_changed
        return lc.astimezone(UTC) if lc.tzinfo is not None else lc.replace(tzinfo=UTC)

    def _get_current_alarm_context(
        self, now_utc: datetime | None = None
    ) -> dict[str, Any] | None:
        """Return compact `{entity_id, state, for_minutes}` for the configured alarm entity."""
        alarm_eid = str(self.config.get(CONF_ALARM_ENTITY) or "").strip()
        if not alarm_eid:
            return None
        state_val = self._get_current_alarm_state()
        if state_val is None:
            return None
        ctx: dict[str, Any] = {
            "entity_id": alarm_eid,
            "state": state_val,
        }
        lc = self._get_current_alarm_last_changed()
        if lc is not None:
            ref_utc = now_utc or datetime.now(UTC)
            ctx["for_minutes"] = max(0, int((ref_utc - lc).total_seconds() // 60))
        return ctx

    def _collect_referenced_entities(
        self,
        texts: list[str],
        *,
        exclude_ids: set[str],
        now_utc: datetime,
    ) -> dict[str, dict[str, Any]]:
        """Auto-inline compact live states for enabled HA entities cited in active notes/events."""
        candidates = extract_entity_ids_from_texts(texts)
        if not candidates:
            return {}
        excluded = {e.strip().lower() for e in exclude_ids if e}
        # Never inline configured external calendars (triaged into calendar_events)
        excluded.update(c.lower() for c in self.configured_calendars)
        alarm_eid = str(self.config.get(CONF_ALARM_ENTITY) or "").strip().lower()
        if alarm_eid:
            excluded.add(alarm_eid)
        excluded.update(w.lower() for w in self.configured_weather_entities)
        for space_conf in self.spaces:
            for key in (
                CONF_CLIMATE_ENTITY,
                CONF_OCCUPIED_SCHEDULE,
                CONF_UNOCCUPIED_SCHEDULE,
            ):
                val = str(space_conf.get(key) or "").strip().lower()
                if val:
                    excluded.add(val)
        excluded.update(s.lower() for s in self.butler_schedules.values() if s)

        result: dict[str, dict[str, Any]] = {}
        for eid in candidates:
            if len(result) >= MAX_REFERENCED_ENTITIES:
                break
            norm = eid.lower()
            if norm in excluded:
                continue
            domain = norm.split(".", 1)[0]
            if domain in ("calendar", "schedule", "climate"):
                continue
            if not entity_exists(self.hass, norm):
                continue
            st = self.hass.states.get(norm)
            if st is None:
                continue
            entry: dict[str, Any] = {"state": str(st.state)}
            if st.last_changed is not None:
                lc = (
                    st.last_changed.astimezone(UTC)
                    if st.last_changed.tzinfo is not None
                    else st.last_changed.replace(tzinfo=UTC)
                )
                entry["for_minutes"] = max(0, int((now_utc - lc).total_seconds() // 60))
            result[norm] = entry
        return result

    def _get_spaces_by_id(self) -> dict[str, dict[str, Any]]:
        """Return configured spaces mapped by derived canonical space_id."""
        result: dict[str, dict[str, Any]] = {}
        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            space_id, _ = derive_space_id_and_name(self.hass, climate_eid)
            result[space_id] = space_conf
        return result

    @classmethod
    def _serialize_week_schedule(
        cls, week: dict[str, list[ScheduleBlock]]
    ) -> tuple[Any, ...]:
        return serialize_week_schedule(week)

    @staticmethod
    def _next_schedule_boundary_utc(
        day_blocks: list[ScheduleBlock],
        now_local: datetime,
        *,
        tomorrow_blocks: list[ScheduleBlock] | None = None,
    ) -> datetime | None:
        """Return the earliest upcoming setpoint boundary in UTC, skipping seamless 00:00 seams."""
        now_min = now_local.hour * 60 + now_local.minute
        future_blocks = sorted(
            (b for b in day_blocks if b.end_min > now_min), key=lambda b: b.end_min
        )
        if not future_blocks:
            return None
        first_end = future_blocks[0].end_min
        if first_end < 1440:
            today_date = now_local.date()
            boundary_local = datetime(
                today_date.year,
                today_date.month,
                today_date.day,
                first_end // 60,
                first_end % 60,
                tzinfo=now_local.tzinfo,
                fold=0,
            )
            boundary_utc = dt_util.as_utc(boundary_local)
            if boundary_utc <= dt_util.as_utc(now_local):
                boundary_utc = dt_util.as_utc(boundary_local.replace(fold=1))
            return boundary_utc

        # Current block reaches midnight (1440): skip seamless midnight seam into tomorrow
        if tomorrow_blocks:
            last_today = future_blocks[0]
            first_tom = tomorrow_blocks[0]
            same_settings = (
                last_today.hvac_mode == first_tom.hvac_mode
                and last_today.heat_to == first_tom.heat_to
                and last_today.cool_to == first_tom.cool_to
            )
            next_date = now_local.date() + timedelta(days=1)
            if same_settings:
                if first_tom.end_min < 1440:
                    boundary_local = datetime(
                        next_date.year,
                        next_date.month,
                        next_date.day,
                        first_tom.end_min // 60,
                        first_tom.end_min % 60,
                        tzinfo=now_local.tzinfo,
                        fold=0,
                    )
                    return dt_util.as_utc(boundary_local)
                return None
            boundary_local = datetime(
                next_date.year,
                next_date.month,
                next_date.day,
                0,
                0,
                tzinfo=now_local.tzinfo,
                fold=0,
            )
            return dt_util.as_utc(boundary_local)
        return None

    async def _async_read_space_baseline_fingerprint(
        self, space_conf: dict[str, Any]
    ) -> tuple[Any, ...] | None:
        """Read and serialize a space's occupied & unoccupied baseline schedules."""
        occ_eid = str(space_conf.get(CONF_OCCUPIED_SCHEDULE) or "").strip()
        unocc_eid = str(space_conf.get(CONF_UNOCCUPIED_SCHEDULE) or "").strip()
        if not occ_eid:
            return None
        occ_week = await async_read_schedule(self.hass, occ_eid)
        if not any(occ_week.values()):
            return None
        unocc_week = (
            await async_read_schedule(self.hass, unocc_eid)
            if unocc_eid
            else {day: [] for day in DAYS_OF_WEEK}
        )
        if unocc_eid and not any(unocc_week.values()):
            return None
        return (
            self._serialize_week_schedule(occ_week),
            self._serialize_week_schedule(unocc_week),
        )

    async def _async_seed_baseline_fingerprints(self) -> None:
        """Capture initial baseline schedule fingerprints on startup."""
        for space_id, space_conf in self._get_spaces_by_id().items():
            fp = await self._async_read_space_baseline_fingerprint(space_conf)
            if fp is not None:
                self._baseline_schedule_fingerprints[space_id] = fp

    @callback
    def _handle_advisor_checkin_timer(self, _now: datetime) -> None:
        """Daily deterministic check for due Advisor check-in calendar reminders."""
        self._spawn_task(self.async_sync_advisor_checkin_notification())

    async def async_sync_advisor_checkin_notification(
        self, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Fire one-shot HA persistent notification for due Advisor check-ins, or dismiss if none due."""
        due = self.calendar_store.get_due_advisor_checkins(now_utc)
        if not due:
            await self.async_sync_persistent_notification(
                ADVISOR_CHECKIN_NOTIFICATION_ID
            )
            return []

        unnotified = [ev for ev in due if not ev.notified_at]
        if unnotified:
            lines = [f"- **{ev.summary}**" for ev in due]
            details = "\n".join(lines)
            message = (
                f"You have a scheduled HVAC Butler Advisor check-in ready:\n{details}\n\n"
                "Connect an external AI via Home Assistant MCP to run the session "
                "(or ask **Call Butler** how to connect). Delete the entry on "
                "`calendar.hvac_butler_notes` to dismiss this reminder permanently."
            )
            await self.async_sync_persistent_notification(
                ADVISOR_CHECKIN_NOTIFICATION_ID,
                title="HVAC Butler Advisor Check-In",
                message=message,
            )
            await self.calendar_store.async_mark_checkins_notified(
                [ev.uid for ev in unnotified], now_utc=now_utc
            )
        return [ev.to_checkin_dict() for ev in due]

    def get_due_advisor_checkins_payload(
        self, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Return compact list of currently due Advisor check-in events."""
        return [
            ev.to_checkin_dict()
            for ev in self.calendar_store.get_due_advisor_checkins(now_utc)
        ]

    @callback
    def _handle_baseline_schedule_poll(self, _now: datetime) -> None:
        self._spawn_task(self.async_check_baseline_schedule_edits())

    async def async_check_baseline_schedule_edits(self) -> list[str]:
        """Detect edits to occupied/unoccupied baseline schedules with quiet-cycle debounce.

        When an edit is detected, marks the space dirty and waits for one full quiet
        poll cycle (with no spaces `schedule_editing` locked) before triggering a single
        re-plan + intraday reconcile across all edited spaces.
        """
        if self._unloaded:
            return []
        self._health_monitor.check_health()
        async with self._baseline_poll_lock:
            spaces_by_id = self._get_spaces_by_id()
            any_editing = False
            still_changing = False

            for space_id, space_conf in spaces_by_id.items():
                climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
                if climate_eid:
                    _t, _p, _m, is_locked = self._get_climate_info(climate_eid)
                    if is_locked:
                        any_editing = True
                        continue

                fp = await self._async_read_space_baseline_fingerprint(space_conf)
                if fp is None:
                    if space_id in self._dirty_baseline_spaces:
                        still_changing = True
                    continue
                committed = self._baseline_schedule_fingerprints.get(space_id)
                if committed is None:
                    self._baseline_schedule_fingerprints[space_id] = fp
                    continue

                if fp != committed:
                    prev_pending = self._pending_baseline_fingerprints.get(space_id)
                    if (
                        space_id not in self._dirty_baseline_spaces
                        or prev_pending != fp
                    ):
                        self._dirty_baseline_spaces.add(space_id)
                        self._pending_baseline_fingerprints[space_id] = fp
                        still_changing = True
                else:
                    self._dirty_baseline_spaces.discard(space_id)
                    self._pending_baseline_fingerprints.pop(space_id, None)

            if not self._dirty_baseline_spaces or any_editing or still_changing:
                return []

            changed_spaces = sorted(self._dirty_baseline_spaces)
            pending_to_commit = {
                sid: self._pending_baseline_fingerprints[sid]
                for sid in changed_spaces
                if sid in self._pending_baseline_fingerprints
            }

        if self._unloaded:
            return []

        names_map = self.get_space_name_map()
        readable = ", ".join(names_map.get(s, s) for s in changed_spaces)
        trigger = {
            "type": TriggerType.BASELINE_SCHEDULE_CHANGED.value,
            "spaces": changed_spaces,
            "summary": f"Baseline schedule edited ({readable})",
        }
        await self.async_replan_and_reconcile(trigger_event=trigger)
        if self._unloaded or self.status in (ButlerStatus.ERROR, ButlerStatus.FALLBACK):
            return []

        async with self._baseline_poll_lock:
            for sid, fp_val in pending_to_commit.items():
                # Only commit if no newer edit arrived while replanning
                if self._pending_baseline_fingerprints.get(sid) == fp_val:
                    self._baseline_schedule_fingerprints[sid] = fp_val
                    self._dirty_baseline_spaces.discard(sid)
                    self._pending_baseline_fingerprints.pop(sid, None)
        return changed_spaces

    @staticmethod
    def _compute_indoor_temp_error(
        indoor_temp: float | None,
        blocks: list[ScheduleBlock],
        now_utc: datetime,
    ) -> float | None:
        """Signed °F deviation of indoor_temp outside the active block's setpoint band.

        Applies a planned-recovery grace (`PLANNED_RECOVERY_GRACE_MINUTES`) after a
        scheduled setpoint step-up (heat) or step-down (cool) so normal morning warm-ups
        do not falsely trip `TEMP_DRIFT_INDOOR_F`, while real failures below the prior
        block's floor (or persisting past the grace window) still register.
        """
        if indoor_temp is None or not blocks:
            return None
        local_dt = dt_util.as_local(now_utc)
        now_min = local_dt.hour * 60 + local_dt.minute
        active_idx: int | None = None
        for idx, blk in enumerate(blocks):
            if blk.start_min <= now_min < blk.end_min:
                active_idx = idx
                break
        if active_idx is None:
            return None
        active = blocks[active_idx]
        if active.hvac_mode == HVACMode.OFF:
            return 0.0

        heat_floor = active.heat_to
        cool_ceil = active.cool_to
        elapsed_in_block = now_min - active.start_min
        if active_idx > 0 and elapsed_in_block < PLANNED_RECOVERY_GRACE_MINUTES:
            prev = blocks[active_idx - 1]
            if active.hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL) and (
                heat_floor is not None
            ):
                if prev.hvac_mode == HVACMode.OFF:
                    heat_floor = None
                elif (
                    prev.hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL)
                    and prev.heat_to is not None
                    and prev.heat_to < heat_floor
                ):
                    heat_floor = prev.heat_to
            if active.hvac_mode in (HVACMode.COOL, HVACMode.HEAT_COOL) and (
                cool_ceil is not None
            ):
                if prev.hvac_mode == HVACMode.OFF:
                    cool_ceil = None
                elif (
                    prev.hvac_mode in (HVACMode.COOL, HVACMode.HEAT_COOL)
                    and prev.cool_to is not None
                    and prev.cool_to > cool_ceil
                ):
                    cool_ceil = prev.cool_to

        temp = float(indoor_temp)
        if (
            active.hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL)
            and heat_floor is not None
            and temp < heat_floor
        ):
            return round(temp - heat_floor, 2)
        if (
            active.hvac_mode in (HVACMode.COOL, HVACMode.HEAT_COOL)
            and cool_ceil is not None
            and temp > cool_ceil
        ):
            return round(temp - cool_ceil, 2)
        return 0.0

    @staticmethod
    def _serialize_calendar_events(
        calendar_events: list[dict[str, Any]],
    ) -> list[tuple[Any, ...]]:
        return [
            (
                ev.get("summary"),
                ev.get("start"),
                ev.get("end"),
                ev.get("spaces"),
                ev.get("people"),
                ev.get("playbook"),
            )
            for ev in calendar_events
        ]

    def _build_space_fingerprint(
        self,
        *,
        space_id: str,
        current_day: str,
        unsliced_today_blocks: list[ScheduleBlock],
        alarm_state: str | None,
        calendar_events: list[dict[str, Any]],
        indoor_temp: float | None,
        outdoor_temp: float | None,
        now_utc: datetime,
        planned_tomorrow: tuple[str, list[ScheduleBlock]] | None = None,
        planned_tomorrow_calendar: tuple[str, list[dict[str, Any]]] | None = None,
        indoor_temp_degraded: bool = False,
    ) -> dict[str, Any]:
        """Build a per-space context fingerprint for anti-spam lease checks."""
        planned_schedules: dict[str, tuple[Any, ...]] = {
            current_day: serialize_day_blocks(unsliced_today_blocks)
        }
        if planned_tomorrow is not None:
            tom_day, tom_blocks = planned_tomorrow
            planned_schedules[tom_day] = serialize_day_blocks(tom_blocks)
        today_cal_sig = self._serialize_calendar_events(calendar_events)
        planned_calendars: dict[str, list[tuple[Any, ...]]] = {
            current_day: today_cal_sig
        }
        if planned_tomorrow_calendar is not None:
            cal_day, cal_events = planned_tomorrow_calendar
            planned_calendars[cal_day] = self._serialize_calendar_events(cal_events)
        return {
            "current_day": current_day,
            "unsliced_schedule": planned_schedules[current_day],
            "planned_schedules": planned_schedules,
            "alarm": alarm_state,
            "calendar": today_cal_sig,
            "planned_calendars": planned_calendars,
            "watched": self.watch_manager.get_watched_state_signature(
                space_id, now_utc=now_utc
            ),
            "indoor_temp": indoor_temp,
            "indoor_temp_error": self._compute_indoor_temp_error(
                indoor_temp, unsliced_today_blocks, now_utc
            ),
            "indoor_temp_degraded": bool(indoor_temp_degraded),
            "outdoor_temp": outdoor_temp,
        }

    @staticmethod
    def _is_fingerprint_materially_unchanged(
        prev: dict[str, Any] | None, curr: dict[str, Any]
    ) -> bool:
        """Return True if nothing material changed since the space's last successful AI run."""
        return is_fingerprint_materially_unchanged(prev, curr)

    @callback
    def _handle_near_calendar_scan(self, _now: datetime) -> None:
        self._spawn_task(self.async_scan_external_calendars(days=2))

    async def _async_handle_nightly_timer(self) -> None:
        await self.async_run_nightly_plan()
        if not self._unloaded and self.configured_calendars:
            await self.async_scan_external_calendars(
                days=EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS
            )

    @callback
    def _handle_nightly_timer(self, _now: datetime) -> None:
        self._spawn_task(self._async_handle_nightly_timer())

    @callback
    def _handle_alarm_change(self, event: Event) -> None:
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if old_state is None or new_state is None:
            return
        new_val = str(new_state.state).lower()
        old_val = str(old_state.state).lower()
        if (
            old_val in INVALID_ENTITY_STATES
            or new_val == old_val
            or new_val not in ALARM_TRIGGER_STATES
        ):
            return
        # Turning off perimeter alarm while already home is not an arrival event
        if (
            old_val == AlarmControlPanelState.ARMED_HOME
            and new_val == AlarmControlPanelState.DISARMED
        ):
            return

        trigger = {
            "type": TriggerType.ALARM_CHANGE.value,
            "from": old_val,
            "to": new_val,
        }
        # Reserve this HA Event's causal sequence before eager task execution so sibling
        # state-change listeners on the exact same Event share the same causal sequence.
        self._next_causal_seq(event)
        self._spawn_task(
            self.async_run_intraday_revision(
                trigger_event=trigger, bypass_cooldown=True
            )
        )

    async def async_run_manual_intraday(self, *, space_id: str | None = None) -> None:
        """Run an on-demand intraday evaluation (live state is passed separately in context)."""
        target_ids = [space_id] if space_id else None
        trigger: dict[str, Any] = {
            "type": TriggerType.MANUAL_INTRADAY.value,
            "label": "Manual Check",
        }
        if space_id:
            trigger["space_id"] = space_id

        await self.async_run_intraday_revision(
            trigger_event=trigger,
            target_space_ids=target_ids,
            bypass_cooldown=True,
        )

    @callback
    def _schedule_deferred_watch_recheck(
        self, space_id: str, delay_seconds: float
    ) -> None:
        """Schedule a deferred watch re-evaluation after intraday cooldown expires."""
        if self._unloaded:
            return
        if prev_def := self._deferred_cancels.pop(space_id, None):
            prev_def()

        @callback
        def _recheck_after_cooldown(_now: datetime, _sid: str = space_id) -> None:
            self._deferred_cancels.pop(_sid, None)
            if not self._unloaded:
                self.watch_manager.evaluate_space(_sid)

        self._deferred_cancels[space_id] = async_call_later(
            self.hass, max(1.0, delay_seconds), _recheck_after_cooldown
        )

    def _cooldown_remaining_seconds(self, space_id: str) -> float:
        last_ts = self._last_intraday_by_space.get(space_id)
        if last_ts is None:
            return 0.0
        elapsed = (datetime.now(UTC) - dt_util.as_utc(last_ts)).total_seconds()
        return max(0.0, INTRADAY_COOLDOWN_PERIOD.total_seconds() - elapsed)

    @callback
    def _dispatch_batched_timer_intraday(
        self,
        *,
        recheck_wakes: list[WatchWakeEvent],
        calendar_items: list[tuple[str, ButlerCalendarEvent]],
    ) -> None:
        """Coalesce timer-driven recheck_at and calendar boundary wakes into one evaluation."""
        recheck_sids = sorted({w.space_id for w in recheck_wakes})
        for sid in recheck_sids:
            if prev_def := self._deferred_cancels.pop(sid, None):
                prev_def()

        if calendar_items:
            if len(calendar_items) == 1:
                _phase, _ev = calendar_items[0]
                trigger: dict[str, Any] = {
                    "type": TriggerType.CALENDAR_EVENT.value,
                    "phase": _phase,
                    "summary": _ev.summary,
                    "event_uid": _ev.uid,
                }
            else:
                trigger = {
                    "type": TriggerType.CALENDAR_EVENT.value,
                    "phase": CalendarBoundaryPhase.MULTIPLE.value,
                    "summary": ", ".join(ev.summary for _ph, ev in calendar_items),
                    "events": [
                        {"phase": ph, "summary": ev.summary, "event_uid": ev.uid}
                        for ph, ev in calendar_items
                    ],
                }
            if recheck_wakes:
                trigger["coalesced_rechecks"] = [
                    w.to_recheck_entry() for w in recheck_wakes
                ]
            affected_lists = [ev.affected_space_ids() for _ph, ev in calendar_items]
            if any(sids is None for sids in affected_lists):
                target_spaces: list[str] | None = None
            else:
                target_spaces = sorted(
                    {
                        *recheck_sids,
                        *(sid for sids in affected_lists if sids for sid in sids),
                    }
                )
        elif len(recheck_wakes) == 1:
            w0 = recheck_wakes[0]
            trigger = w0.to_trigger_dict()
            target_spaces = [w0.space_id]
        else:
            trigger = {
                "type": TriggerType.WATCH_TRIGGERED.value,
                "reason": WatchWakeReason.RECHECK_AT.value,
                "spaces": recheck_sids,
                "watching_summary": "; ".join(
                    f"{w.space_id}: {w.watch.watching_summary}"
                    for w in recheck_wakes
                    if w.watch.watching_summary
                ),
                "rechecks": [w.to_recheck_entry() for w in recheck_wakes],
            }
            target_spaces = recheck_sids

        self._spawn_task(
            self._async_dispatch_batched_timer_intraday(
                trigger=trigger,
                target_space_ids=target_spaces,
                recheck_space_ids=recheck_sids,
            )
        )

    async def _async_dispatch_batched_timer_intraday(
        self,
        *,
        trigger: dict[str, Any],
        target_space_ids: list[str] | None,
        recheck_space_ids: list[str],
    ) -> None:
        """Run batched timer-driven intraday revision and keep swept spaces armed."""
        try:
            await self.async_run_intraday_revision(
                trigger_event=trigger,
                target_space_ids=target_space_ids,
                bypass_cooldown=True,
            )
        finally:
            if not self._unloaded:
                for sid in recheck_space_ids:
                    if sid not in self._deferred_cancels:
                        self.watch_manager.ensure_timer_armed(
                            sid, renew_expired_as_ceiling=True
                        )

    @callback
    def _handle_watch_wake(self, wake_event: WatchWakeEvent) -> None:
        """Dispatch an ephemeral watch wake event (applying anti-spam & cooldown guards)."""
        if self._unloaded:
            return
        s_id = wake_event.space_id

        if wake_event.reason == WatchWakeReason.LEASE_EXPIRED:
            self._spawn_task(self._async_handle_lease_expired(wake_event))
            return

        if wake_event.reason == WatchWakeReason.RECHECK_AT:
            now_utc = datetime.now(UTC)
            window_end_utc = now_utc + timedelta(seconds=TIMER_COALESCE_WINDOW_SECONDS)
            swept_rechecks = self.watch_manager.sweep_due_rechecks(
                window_end_utc, now_utc=now_utc
            )
            recheck_wakes = [
                wake_event,
                *[w for w in swept_rechecks if w.space_id != s_id],
            ]
            cal_items: list[tuple[str, ButlerCalendarEvent]] = []
            if self._calendar_boundary_cancel is not None:
                cal_after = (
                    min(
                        now_utc,
                        self._next_calendar_boundary_utc - timedelta(microseconds=1),
                    )
                    if self._next_calendar_boundary_utc is not None
                    else now_utc
                )
                uncovered_in_win = [
                    (phase, ev)
                    for ts_utc, phase, ev in self._get_uncovered_future_boundaries(
                        cal_after, reference_now_utc=now_utc
                    )
                    if ts_utc <= window_end_utc
                ]
                if uncovered_in_win:
                    cal_items = uncovered_in_win
                    self.reschedule_calendar_boundary(after=window_end_utc)
            self._dispatch_batched_timer_intraday(
                recheck_wakes=recheck_wakes,
                calendar_items=cal_items,
            )
            return

        if prev_def := self._deferred_cancels.pop(s_id, None):
            prev_def()

        # Arrival-oriented wakes bypass intraday cooldown
        bypass = wake_event.certainty.occupied >= CERTAINTY_CONTRADICTION_THRESHOLD
        if not bypass:
            remaining = self._cooldown_remaining_seconds(s_id)
            if remaining > 0:
                self._schedule_deferred_watch_recheck(s_id, remaining + 1.0)
                return

        trigger = wake_event.to_trigger_dict()
        self._last_wake_watch_by_space[s_id] = wake_event.watch
        self._last_wake_event_seq_by_space[s_id] = wake_event.event_seq
        self._spawn_task(
            self._async_dispatch_watch_intraday(
                s_id,
                trigger=trigger,
                bypass_cooldown=bypass,
                source_watch=wake_event.watch,
                event_seq=wake_event.event_seq,
            )
        )

    def _next_causal_seq(self, event: Event | None = None) -> int:
        """Advance and return a monotonic causal sequence (shared across listeners of one Event)."""
        if event is not None:
            if (
                self._last_causal_event is not None
                and self._last_causal_event[0] is event
            ):
                return self._last_causal_event[1]
            self._causal_seq += 1
            self._last_causal_event = (event, self._causal_seq)
            return self._causal_seq
        self._causal_seq += 1
        return self._causal_seq

    def _is_watch_wake_superseded(
        self,
        space_id: str,
        source_watch: SpaceWatch | None,
        event_seq: int | None,
    ) -> bool:
        """Return True only if a newer AI run read its prompt AFTER the trigger and replaced the watch."""
        if source_watch is None:
            return False
        if self.watch_manager.get_space_watch(space_id) is source_watch:
            return False
        last_prompt_seq = self._last_ai_prompt_seq_by_space.get(space_id)
        if last_prompt_seq is None or event_seq is None:
            return False
        return last_prompt_seq > event_seq

    @callback
    def _schedule_deferred_watch_dispatch(
        self,
        space_id: str,
        trigger: dict[str, Any],
        delay_seconds: float,
        *,
        source_watch: SpaceWatch | None = None,
        event_seq: int | None = None,
    ) -> None:
        """Defer an already-fired watch wake whose queued run hit cooldown inside _planning_lock."""
        if self._unloaded:
            return
        if prev_def := self._deferred_cancels.pop(space_id, None):
            prev_def()

        @callback
        def _redispatch_after_cooldown(
            _now: datetime,
            _sid: str = space_id,
            _trig: dict[str, Any] = trigger,
            _src_watch: SpaceWatch | None = source_watch,
            _ev_seq: int | None = event_seq,
        ) -> None:
            self._deferred_cancels.pop(_sid, None)
            if self._unloaded:
                return
            if self._is_watch_wake_superseded(_sid, _src_watch, _ev_seq):
                _LOGGER.debug(
                    "Skipping superseded deferred watch dispatch for %s",
                    _sid,
                )
                return
            if (
                _src_watch is not None
                and not self.watch_manager.is_watch_still_triggered(_sid, _src_watch)
            ):
                _LOGGER.debug(
                    "Skipping stale deferred watch dispatch for %s (trigger no longer satisfied)",
                    _sid,
                )
                return
            self._spawn_task(
                self._async_dispatch_watch_intraday(
                    _sid,
                    trigger=_trig,
                    bypass_cooldown=False,
                    source_watch=_src_watch,
                    event_seq=_ev_seq,
                )
            )

        self._deferred_cancels[space_id] = async_call_later(
            self.hass, max(1.0, delay_seconds), _redispatch_after_cooldown
        )

    async def _async_dispatch_watch_intraday(
        self,
        space_id: str,
        *,
        trigger: dict[str, Any],
        bypass_cooldown: bool,
        source_watch: SpaceWatch | None = None,
        event_seq: int | None = None,
    ) -> None:
        """Run watch-triggered intraday revision and guarantee the space stays armed."""
        try:
            await self.async_run_intraday_revision(
                trigger_event=trigger,
                target_space_ids=[space_id],
                bypass_cooldown=bypass_cooldown,
                expected_watch=(
                    (space_id, source_watch, event_seq)
                    if source_watch is not None
                    else None
                ),
            )
        finally:
            if not self._unloaded and space_id not in self._deferred_cancels:
                self.watch_manager.ensure_timer_armed(space_id)

    async def _async_handle_lease_expired(self, wake_event: WatchWakeEvent) -> None:
        """Anti-spam guard for safety-ceiling expirations: serialized under _planning_lock."""
        if self._unloaded:
            return
        s_id = wake_event.space_id
        space_conf = self._get_spaces_by_id().get(s_id)
        if space_conf is None:
            return

        try:
            async with self._planning_lock:
                if self._unloaded:
                    return
                # Abort if another run (e.g., 21:00 Nightly) already replaced this space's watch
                if self.watch_manager.get_space_watch(s_id) is not wake_event.watch:
                    return

                now_local = dt_util.now()
                now_utc = dt_util.as_utc(now_local)
                current_day = DAYS_OF_WEEK[now_local.weekday()]
                butler_eid = self.butler_schedules.get(s_id)
                butler_week = (
                    await async_read_schedule(self.hass, butler_eid)
                    if butler_eid
                    else {day: [] for day in DAYS_OF_WEEK}
                )
                if self._unloaded:
                    return
                today_blocks = butler_week.get(current_day, [])

                climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
                curr_temp, _preset, _modes, _locked = (
                    self._get_climate_info(climate_eid)
                    if climate_eid
                    else (None, None, list(DEFAULT_HVAC_MODES), False)
                )
                curr_temp_degraded, _ = (
                    self._get_climate_temp_quality(climate_eid)
                    if climate_eid
                    else (False, None)
                )
                outdoor_temp: float | None = None
                for weather_eid in self.configured_weather_entities:
                    w_st = self.hass.states.get(weather_eid)
                    if (
                        w_st is not None
                        and str(w_st.state).strip().lower() not in INVALID_ENTITY_STATES
                    ):
                        parsed_out = parse_finite_float(
                            w_st.attributes.get("temperature")
                        )
                        if parsed_out is not None:
                            outdoor_temp = parsed_out
                            break

                end_of_today = (now_local + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                today_cal = [
                    ev.to_planner_dict()
                    for ev in self.calendar_store.get_events_in_range(
                        now_local, end_of_today
                    )
                    if ev.affected_space_ids() is None
                    or s_id in (ev.affected_space_ids() or ())
                ]
                curr_fp = self._build_space_fingerprint(
                    space_id=s_id,
                    current_day=current_day,
                    unsliced_today_blocks=today_blocks,
                    alarm_state=self._get_current_alarm_state(),
                    calendar_events=today_cal,
                    indoor_temp=curr_temp,
                    outdoor_temp=outdoor_temp,
                    now_utc=now_utc,
                    indoor_temp_degraded=curr_temp_degraded,
                )
                prev_fp = self._last_ai_fingerprint_by_space.get(s_id)
                if self._is_fingerprint_materially_unchanged(prev_fp, curr_fp):
                    _LOGGER.debug(
                        "Safety lease expired for %s with no material changes; renewing silently",
                        s_id,
                    )
                    self.watch_manager.renew_safety_lease(
                        s_id, next_boundary_utc=None, now_utc=datetime.now(UTC)
                    )
                    return

                remaining = self._cooldown_remaining_seconds(s_id)
                if remaining > 0:
                    self._schedule_deferred_watch_recheck(s_id, remaining + 1.0)
                    return

                await self._async_run_intraday_revision_locked(
                    trigger_event=wake_event.to_trigger_dict(),
                    target_space_ids=[s_id],
                    bypass_cooldown=False,
                )
        finally:
            if not self._unloaded and s_id not in self._deferred_cancels:
                self.watch_manager.ensure_timer_armed(s_id)

    async def _async_get_weather_context(
        self, tomorrow_date_str: str
    ) -> tuple[dict[str, Any], float | None]:
        """Fetch current weather and condensed forecast across ordered weather.* entities."""
        return await self._weather_runtime.async_get_weather_context(tomorrow_date_str)

    @staticmethod
    def _validate_briefing_emission(
        parsed: dict[str, Any],
        valid_space_ids: set[str],
        *,
        valid_rooms_by_space: dict[str, set[str]] | None = None,
        standby_rooms_by_space: dict[str, set[str]] | None = None,
        room_override_allowed_space_ids: set[str] | None = None,
    ) -> list[str]:
        """Check deterministic closed-set fields in Call Butler AI output at emission time."""
        return validate_briefing_emission(
            parsed,
            valid_space_ids,
            valid_rooms_by_space=valid_rooms_by_space,
            standby_rooms_by_space=standby_rooms_by_space,
            room_override_allowed_space_ids=room_override_allowed_space_ids,
        )

    @staticmethod
    def _validate_triage_emission(
        parsed: dict[str, Any], valid_space_ids: set[str]
    ) -> list[str]:
        """Check deterministic closed-set fields in External Calendar Triage output at emission time."""
        return validate_triage_emission(parsed, valid_space_ids)

    @property
    def lookup_api_supported(self) -> bool:
        """Return True when HA's direct ai_task.async_generate_data(llm_api=...) is ready."""
        if not _AI_TASK_SUPPORTS_LLM_API:
            return False
        return (
            _AI_TASK_DATA_COMPONENT is not None
            and _AI_TASK_DATA_PREFERENCES is not None
            and _AI_TASK_DATA_COMPONENT in self.hass.data
            and _AI_TASK_DATA_PREFERENCES in self.hass.data
        )

    def _validate_spaces_watches(
        self,
        parsed: dict[str, Any],
        space_ids: list[str],
        *,
        reference_utc: datetime | None = None,
    ) -> list[str]:
        """Validate AI-emitted per-space `watch` objects (syntax + live satisfaction)."""
        return validate_spaces_watches(
            parsed,
            space_ids,
            reference_utc=reference_utc,
            live_utc=datetime.now(UTC),
            is_known_entity=lambda eid, sid: self.watch_manager.is_known_entity(
                eid, space_id=sid
            ),
            is_known_area=self.watch_manager.is_known_area,
            find_satisfied_triggers=lambda sid, raw_w, now_u: (
                self.watch_manager.find_already_satisfied_triggers(
                    sid, raw_w, now_utc=now_u
                )
            ),
        )

    async def _async_call_ai_task(
        self,
        task_name: str,
        instructions: str,
        *,
        validator: Callable[[dict[str, Any]], list[str]] | None = None,
        enable_lookup_tools: bool = False,
        include_history_tool: bool = False,
    ) -> dict[str, Any]:
        """Call HA's ai_task with optional read-only lookup tools, retries & validation."""
        ai_entity = self.config.get(CONF_AI_TASK_ENTITY)
        service_data: dict[str, Any] = {
            "task_name": task_name,
            "instructions": instructions,
        }
        if ai_entity:
            service_data[ATTR_ENTITY_ID] = ai_entity

        use_direct_api = enable_lookup_tools and self.lookup_api_supported
        active_lookup_api = (
            self._briefing_lookup_api if include_history_tool else self._lookup_api
        )
        last_err: Exception | None = None
        parse_failures = 0
        validation_errors: list[str] = []
        total_attempts = 1 + len(AI_RETRY_DELAYS_SECONDS)
        for attempt in range(total_attempts):
            attempt_instructions = instructions
            if validation_errors:
                bullets = "\n".join(f"- {e}" for e in validation_errors)
                attempt_instructions = (
                    f"{instructions}\n\nIMPORTANT: Your previous JSON had invalid field value(s):\n"
                    f"{bullets}\nRe-emit the complete corrected JSON object using only allowed values."
                )
            elif parse_failures > 0:
                reminder_idx = min(parse_failures - 1, len(_JSON_RETRY_REMINDERS) - 1)
                attempt_instructions = (
                    f"{instructions}{_JSON_RETRY_REMINDERS[reminder_idx]}"
                )
            attempt_data = {**service_data, "instructions": attempt_instructions}
            try:
                if use_direct_api and ha_ai_task is not None:
                    result = await ha_ai_task.async_generate_data(
                        self.hass,
                        task_name=task_name,
                        entity_id=ai_entity or None,
                        instructions=attempt_instructions,
                        llm_api=active_lookup_api,
                    )
                    resp: Any = (
                        result.as_dict() if hasattr(result, "as_dict") else result
                    )
                else:
                    resp = await self.hass.services.async_call(
                        Platform.AI_TASK,
                        "generate_data",
                        attempt_data,
                        blocking=True,
                        return_response=True,
                    )
            except Exception as err:
                if use_direct_api and is_tool_unsupported_error(err):
                    _LOGGER.warning(
                        "AI task provider rejected lookup tools for '%s' (%s); "
                        "retrying without lookup tools",
                        task_name,
                        err,
                    )
                    use_direct_api = False
                    try:
                        resp = await self.hass.services.async_call(
                            Platform.AI_TASK,
                            "generate_data",
                            attempt_data,
                            blocking=True,
                            return_response=True,
                        )
                    except Exception as fallback_err:
                        last_err = fallback_err
                        _LOGGER.warning(
                            "AI task '%s' attempt %d/%d fallback failed: %s",
                            task_name,
                            attempt + 1,
                            total_attempts,
                            fallback_err,
                        )
                        if attempt < len(AI_RETRY_DELAYS_SECONDS):
                            self.telemetry.record_retry(RetryKind.ERROR)
                            await asyncio.sleep(AI_RETRY_DELAYS_SECONDS[attempt])
                        continue
                else:
                    last_err = err
                    _LOGGER.warning(
                        "AI task '%s' attempt %d/%d failed: %s",
                        task_name,
                        attempt + 1,
                        total_attempts,
                        err,
                    )
                    if attempt < len(AI_RETRY_DELAYS_SECONDS):
                        self.telemetry.record_retry(RetryKind.ERROR)
                        await asyncio.sleep(AI_RETRY_DELAYS_SECONDS[attempt])
                    continue
            try:
                parsed = _extract_json_object(resp)
            except (json.JSONDecodeError, TypeError, ValueError) as err:
                last_err = err
                parse_failures += 1
                validation_errors = []
                _LOGGER.warning(
                    "AI task '%s' attempt %d/%d returned malformed JSON: %s",
                    task_name,
                    attempt + 1,
                    total_attempts,
                    err,
                )
                if attempt < total_attempts - 1:
                    self.telemetry.record_retry(RetryKind.PARSE)
            else:
                if validator is not None:
                    validation_errors = validator(parsed)
                    if validation_errors and attempt < total_attempts - 1:
                        self.telemetry.record_retry(RetryKind.VALIDATION)
                        _LOGGER.warning(
                            "AI task '%s' attempt %d/%d emitted invalid field value(s); retrying: %s",
                            task_name,
                            attempt + 1,
                            total_attempts,
                            "; ".join(validation_errors),
                        )
                        continue
                self._record_ai_success()
                return parsed
            if attempt < len(AI_RETRY_DELAYS_SECONDS):
                await asyncio.sleep(AI_RETRY_DELAYS_SECONDS[attempt])
        assert last_err is not None
        self._record_ai_failure(last_err)
        raise last_err

    def _get_climate_info(
        self, climate_eid: str
    ) -> tuple[float | None, str | None, list[str], bool]:
        """Return (current_temp, active_preset, supported_hvac_modes, is_locked)."""
        state = self.hass.states.get(climate_eid)
        if state is None:
            return None, None, list(DEFAULT_HVAC_MODES), False

        attrs = state.attributes
        curr_temp = parse_finite_float(attrs.get("current_temperature"))
        preset = attrs.get("preset_mode")
        raw_modes = attrs.get("hvac_modes")
        modes = (
            [str(m).lower() for m in raw_modes]
            if isinstance(raw_modes, (list, tuple)) and raw_modes
            else list(DEFAULT_HVAC_MODES)
        )
        is_locked = bool(attrs.get("schedule_editing", False))
        return curr_temp, str(preset) if preset is not None else None, modes, is_locked

    def _get_climate_temp_quality(
        self, climate_eid: str
    ) -> tuple[bool, list[float] | None]:
        """Return progressive-enhancement `(temp_sensor_degraded, [low, high])` from climate attrs."""
        state = self.hass.states.get(climate_eid)
        if state is None:
            return False, None
        attrs = state.attributes
        if attrs.get("temp_sensor_degraded") is not True:
            return False, None
        raw_range = attrs.get("temp_confidence_range")
        conf_range: list[float] | None = None
        if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
            low = parse_finite_float(raw_range[0])
            high = parse_finite_float(raw_range[1])
            if low is not None and high is not None:
                conf_range = [round(min(low, high), 1), round(max(low, high), 1)]
        return True, conf_range

    def _get_climate_room_context(
        self, climate_eid: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str], set[str]]:
        """Return progressive-enhancement `(rooms_compact, active_overrides, valid_room_ids, standby_room_ids)`.

        Enforces the zero-token guard: returns empty prompt lists when `hvac_fusion`
        room overrides are unavailable or the space has <= 1 non-standby room and no active overrides.
        """
        state = self.hass.states.get(climate_eid)
        if state is None:
            return [], [], set(), set()
        attrs = state.attributes
        raw_contribs = attrs.get("temp_sensor_contributions")
        raw_overrides = attrs.get("room_overrides")

        rooms_all: list[dict[str, Any]] = []
        valid_ids: set[str] = set()
        standby_ids: set[str] = set()
        if isinstance(raw_contribs, list):
            for item in raw_contribs:
                if not isinstance(item, dict):
                    continue
                rid = str(item.get("room_id") or "").strip()
                if not rid:
                    continue
                valid_ids.add(rid)
                is_standby = bool(item.get("is_standby", False))
                if is_standby:
                    standby_ids.add(rid)
                compact: dict[str, Any] = {
                    "room_id": rid,
                    "name": str(item.get("room_name") or rid),
                    "temp_f": item.get("temp_f"),
                    "weight_pct": item.get("weight_pct"),
                }
                if (
                    item.get("has_occupancy_sensors", True)
                    or item.get("occupancy_override") is not None
                ):
                    compact["occ"] = item.get("occupied_certainty", 0)
                    compact["unocc"] = item.get("unoccupied_certainty", 0)
                if is_standby:
                    compact["standby"] = True
                if item.get("standby_activated"):
                    compact["standby_activated"] = True
                if item.get("degraded"):
                    compact["degraded"] = True
                if item.get("occupancy_override") is not None:
                    compact["occupancy_override"] = item["occupancy_override"]
                if item.get("weight_override") is not None:
                    compact["weight_override"] = item["weight_override"]
                rooms_all.append(compact)

        overrides_clean: list[dict[str, Any]] = (
            [dict(ov) for ov in raw_overrides if isinstance(ov, dict)]
            if isinstance(raw_overrides, list)
            else []
        )

        has_override_svc = self.hass.services.has_service(
            HVAC_FUSION_DOMAIN, HVAC_FUSION_SERVICE_SET_ROOM_OVERRIDE
        )
        if not has_override_svc:
            return [], [], valid_ids, standby_ids
        if len(rooms_all) <= 1 and not standby_ids and not overrides_clean:
            return [], [], valid_ids, standby_ids
        return rooms_all, overrides_clean, valid_ids, standby_ids

    async def async_run_nightly_plan(
        self,
        *,
        manual: bool = False,
        weather_recovered: bool = False,
        trigger_event: dict[str, Any] | None = None,
    ) -> bool:
        """Run the 21:00 Nightly Macro-Planner across all configured spaces."""
        async with self._planning_lock:
            if self._unloaded:
                return False
            if weather_recovered and not self._weather_degraded:
                return False
            self._disarm_weather_recovery_listener()
            return await self._async_run_nightly_plan_locked(
                manual=manual,
                weather_recovered=weather_recovered,
                trigger_event=trigger_event,
            )

    async def _async_run_nightly_plan_locked(
        self,
        *,
        manual: bool = False,
        weather_recovered: bool = False,
        trigger_event: dict[str, Any] | None = None,
    ) -> bool:
        """Execute the serialized Nightly Macro-Planner body."""
        return await _run_nightly_plan_locked_impl(
            self,
            manual=manual,
            weather_recovered=weather_recovered,
            trigger_event=trigger_event,
            derive_space_fn=derive_space_id_and_name,
            ensure_schedule_fn=async_ensure_butler_schedule,
            read_schedule_fn=async_read_schedule,
            write_schedule_fn=async_write_butler_schedule,
            now_local_fn=dt_util.now,
            utc_now_fn=lambda: datetime.now(UTC),
        )

    async def async_run_intraday_revision(
        self,
        trigger_event: dict[str, Any],
        target_space_ids: list[str] | None = None,
        bypass_cooldown: bool = False,
        expected_watch: tuple[str, SpaceWatch, int | None] | None = None,
    ) -> bool:
        """Run event-driven Intraday Plan-Revision for affected space(s) under planning lock."""
        async with self._planning_lock:
            if self._unloaded:
                return False
            if expected_watch is not None:
                exp_sid, exp_w, exp_ev_seq = expected_watch
                if self._is_watch_wake_superseded(exp_sid, exp_w, exp_ev_seq):
                    _LOGGER.debug(
                        "Skipping superseded watch intraday dispatch for %s",
                        exp_sid,
                    )
                    return True
            return await self._async_run_intraday_revision_locked(
                trigger_event=trigger_event,
                target_space_ids=target_space_ids,
                bypass_cooldown=bypass_cooldown,
            )

    async def _async_run_intraday_revision_locked(
        self,
        trigger_event: dict[str, Any],
        target_space_ids: list[str] | None = None,
        bypass_cooldown: bool = False,
    ) -> bool:
        """Execute the serialized Intraday Plan-Revision body."""
        return await _run_intraday_revision_impl(
            self,
            trigger_event,
            target_space_ids=target_space_ids,
            bypass_cooldown=bypass_cooldown,
            derive_space_fn=derive_space_id_and_name,
            read_schedule_fn=async_read_schedule,
            write_schedule_fn=async_write_butler_schedule,
            now_local_fn=dt_util.now,
            utc_now_fn=lambda: datetime.now(UTC),
        )
