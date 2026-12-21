"""HVAC Butler coordinator managing nightly planning and intraday event revisions."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import logging
import math
import re
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .butler_llm_api import ButlerLookupAPI
from .calendar_store import ButlerCalendarEvent, ButlerCalendarStore
from .const import (
    AI_FAILED_RETRY_LEASE,
    AI_OUTAGE_ISSUE_ID,
    AI_OUTAGE_REPAIR_THRESHOLD,
    ALARM_TRIGGER_STATES,
    AWAY_ALARM_STATES,
    BASELINE_SCHEDULE_POLL_INTERVAL,
    BUTLER_PRESET_NAME,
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
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_FALLBACK_ENTITIES,
    DAYS_OF_WEEK,
    DEFAULT_HVAC_MODES,
    DEFAULT_MAX_AI_DELTA_F,
    DEFAULT_MAX_COOL_TEMP,
    DEFAULT_MAX_HEAT_TEMP,
    DEFAULT_MIN_COOL_TEMP,
    DEFAULT_MIN_HEAT_TEMP,
    DOMAIN,
    EVENT_BUTLER_UPDATED,
    EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_NEAR_SCAN_MINUTES,
    EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_URGENT_HOURS,
    HA_WEATHER_CONDITIONS,
    INTRADAY_COOLDOWN_PERIOD,
    INVALID_ENTITY_STATES,
    MIN_DEADBAND_F,
    MODE_OCCUPIED,
    NIGHTLY_PLAN_HOUR,
    NIGHTLY_PLAN_MINUTE,
    PLAN_MAX_AGE,
    TEMP_DRIFT_INDOOR_F,
    TEMP_DRIFT_OUTDOOR_F,
    TIMER_COALESCE_WINDOW_SECONDS,
    WEATHER_OUTAGE_ISSUE_ID,
    WEATHER_OUTAGE_REPAIR_THRESHOLD,
    WEATHER_RECOVERY_DEBOUNCE,
    BriefingEntityCategory,
    BriefingSessionStatus,
    ButlerStatus,
    CalendarBoundaryPhase,
    ChatRole,
    CrudAction,
    ExternalEventState,
    ForecastType,
    JournalKind,
    NotebookScope,
    PersonPresenceStatus,
    TriageDecision,
    TriggerType,
    WatchWakeReason,
    WeatherSource,
    WeatherStatus,
)
from .external_calendars import (
    ExternalCalendarStore,
    async_fetch_external_events,
    get_own_calendar_entity_ids,
    mark_recurring_events,
)
from .guardrails import (
    GuardrailConfig,
    validate_and_clamp_blocks,
    validate_comfort_boost,
)
from .heuristics import (
    build_heuristic_intraday_revision,
    build_heuristic_nightly_plan,
)
from .journal import HvacButlerJournal
from .notebook_store import ButlerNotebookStore
from .prompts import (
    IntradayPlanContext,
    NightlyPlanContext,
    SpaceIntradayContext,
    SpaceNightlyContext,
    build_briefing_prompt,
    build_calendar_triage_prompt,
    build_intraday_prompt,
    build_nightly_prompt,
    summarize_forecast,
)
from .schedule_store import (
    async_ensure_butler_schedule,
    async_read_schedule,
    async_write_butler_schedule,
)
from .schedule_utils import (
    ScheduleBlock,
    build_butler_week_payload,
    merge_intraday_blocks,
    minutes_to_time_str,
    parse_ha_blocks,
    slice_blocks_to_window,
)
from .watch_engine import validate_watch_emission
from .watch_manager import (
    SpaceWatchConfig,
    WatchManager,
    WatchWakeEvent,
)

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
        "hvac_fusion", "unregister_space_preset"
    ):
        return
    for climate_eid in climate_entities:
        await hass.services.async_call(
            "hvac_fusion",
            "unregister_space_preset",
            {
                "entity_id": climate_eid,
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


def _extract_json_object(raw_response: Any) -> dict[str, Any]:
    """Parse structured JSON from ai_task.generate_data response."""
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
        self._unsub_listeners: list[Callable[[], None]] = []
        self._deferred_cancels: dict[str, Callable[[], None]] = {}
        self._last_intraday_by_space: dict[str, datetime] = {}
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
        self._nightly_plan_lock = asyncio.Lock()
        self._ai_outage_started_utc: datetime | None = None
        self._ai_outage_issue_active: bool = False
        self._ai_issue_verified_clear: bool = False
        self._weather_source: WeatherSource = WeatherSource.UNAVAILABLE
        self._weather_active_entity: str | None = None
        self._weather_degraded: bool = False
        self._weather_outage_started_utc: datetime | None = None
        self._weather_outage_issue_active: bool = False
        self._weather_issue_verified_clear: bool = False
        self._weather_recovery_unsub: Callable[[], None] | None = None
        self._weather_recovery_debounce_cancel: Callable[[], None] | None = None
        self._lookup_api = ButlerLookupAPI(hass, include_history=False)
        self._briefing_lookup_api = ButlerLookupAPI(hass, include_history=True)
        self.watch_manager = WatchManager(
            hass,
            self._handle_watch_wake,
            get_alarm_state=self._get_current_alarm_state,
        )
        self.journal = HvacButlerJournal(hass)
        self.calendar_store = ButlerCalendarStore(hass)
        self.notebook_store = ButlerNotebookStore(hass)
        self.external_calendars = ExternalCalendarStore(hass)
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
        entities: list[str] = []
        primary = str(self.config.get(CONF_WEATHER_ENTITY) or "").strip()
        if primary:
            entities.append(primary)
        raw_fallbacks = self.config.get(CONF_WEATHER_FALLBACK_ENTITIES) or []
        if isinstance(raw_fallbacks, str):
            raw_fallbacks = [raw_fallbacks]
        for eid in raw_fallbacks:
            cleaned = str(eid or "").strip()
            if cleaned and cleaned not in entities:
                entities.append(cleaned)
        return entities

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
                translation_key="ai_outage",
                translation_placeholders={
                    "hours": str(hours),
                    "error": short_err,
                },
            )
            self._ai_outage_issue_active = True
            self._ai_issue_verified_clear = False

    def get_weather_status(self) -> dict[str, Any]:
        """Return current weather failover & outage tracking state for diagnostics."""
        issue_active = (
            self._weather_outage_issue_active
            or ir.async_get(self.hass).async_get_issue(DOMAIN, WEATHER_OUTAGE_ISSUE_ID)
            is not None
        )
        return {
            "configured_entities": self.configured_weather_entities,
            "source": self._weather_source.value,
            "active_entity": self._weather_active_entity,
            "degraded": self._weather_degraded,
            "recovery_listener_armed": self._weather_recovery_unsub is not None,
            "outage_started_at_utc": (
                self._weather_outage_started_utc.isoformat()
                if self._weather_outage_started_utc is not None
                else None
            ),
            "repair_issue_raised": issue_active,
        }

    def _record_weather_success(self) -> None:
        """Clear any active continuous weather outage state and HA Repair Issue."""
        had_outage = self._weather_outage_started_utc is not None
        self._weather_outage_started_utc = None
        if (
            had_outage
            or self._weather_outage_issue_active
            or not self._weather_issue_verified_clear
        ):
            ir.async_delete_issue(self.hass, DOMAIN, WEATHER_OUTAGE_ISSUE_ID)
            self._weather_outage_issue_active = False
            self._weather_issue_verified_clear = True

    def _record_weather_failure(self) -> None:
        """Track continuous weather outage duration and raise an HA Repair Issue past threshold."""
        now_utc = datetime.now(UTC)
        if self._weather_outage_started_utc is None:
            self._weather_outage_started_utc = now_utc
        elapsed = now_utc - self._weather_outage_started_utc
        if elapsed >= WEATHER_OUTAGE_REPAIR_THRESHOLD and not self._unloaded:
            minutes = max(1, int(elapsed.total_seconds() // 60))
            entities_str = ", ".join(self.configured_weather_entities) or "none"
            linked_entry_id = (
                self.entry_id
                if (
                    self.entry_id
                    and self.hass.config_entries.async_get_entry(self.entry_id)
                    is not None
                )
                else None
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                WEATHER_OUTAGE_ISSUE_ID,
                config_entry_id=linked_entry_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=WEATHER_OUTAGE_ISSUE_ID,
                translation_placeholders={
                    "minutes": str(minutes),
                    "entities": entities_str,
                },
            )
            self._weather_outage_issue_active = True
            self._weather_issue_verified_clear = False

    def _disarm_weather_recovery_listener(self) -> None:
        """Cancel any armed one-shot weather recovery listener and debounce timer."""
        if self._weather_recovery_unsub is not None:
            self._weather_recovery_unsub()
            self._weather_recovery_unsub = None
        if self._weather_recovery_debounce_cancel is not None:
            self._weather_recovery_debounce_cancel()
            self._weather_recovery_debounce_cancel = None

    def _arm_weather_recovery_listener(self) -> None:
        """Arm a one-shot listener to re-run the nightly plan when weather recovers."""
        self._disarm_weather_recovery_listener()
        weather_entities = self.configured_weather_entities
        if self._unloaded or not weather_entities:
            return

        @callback
        def _on_weather_state(event: Event) -> None:
            if self._unloaded:
                return
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            new_val = str(new_state.state).strip().lower()
            if new_val in INVALID_ENTITY_STATES:
                return
            # Weather entity returned to a valid state: disarm listener and debounce re-plan
            if self._weather_recovery_unsub is not None:
                self._weather_recovery_unsub()
                self._weather_recovery_unsub = None
            if self._weather_recovery_debounce_cancel is not None:
                self._weather_recovery_debounce_cancel()

            @callback
            def _trigger_replan(_now: datetime) -> None:
                self._weather_recovery_debounce_cancel = None
                if self._unloaded or not self._weather_degraded:
                    return
                still_valid = any(
                    (st := self.hass.states.get(eid)) is not None
                    and str(st.state).strip().lower() not in INVALID_ENTITY_STATES
                    for eid in self.configured_weather_entities
                )
                if not still_valid:
                    self._arm_weather_recovery_listener()
                    return
                self._spawn_task(
                    self.async_replan_and_reconcile(
                        trigger_event={
                            "type": TriggerType.WEATHER_RECOVERED.value,
                            "summary": "Weather forecast recovered",
                        },
                        weather_recovered=True,
                    )
                )

            self._weather_recovery_debounce_cancel = async_call_later(
                self.hass,
                WEATHER_RECOVERY_DEBOUNCE.total_seconds(),
                _trigger_replan,
            )

        self._weather_recovery_unsub = async_track_state_change_event(
            self.hass, weather_entities, _on_weather_state
        )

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
        spaces_info: list[dict[str, Any]] = []
        entities: list[dict[str, Any]] = []

        def _append_entity(
            entity_id: str, category: BriefingEntityCategory, scope: str
        ) -> None:
            st = self.hass.states.get(entity_id)
            attrs = st.attributes if st is not None else {}
            entry: dict[str, Any] = {
                "entity_id": entity_id,
                "name": str(attrs.get("friendly_name") or entity_id),
                "category": category.value,
                "scope": scope,
                "current_state": str(st.state) if st is not None else STATE_UNAVAILABLE,
            }
            if attrs.get("device_class"):
                entry["device_class"] = str(attrs["device_class"])
            unit = attrs.get("unit_of_measurement") or attrs.get("temperature_unit")
            if unit:
                entry["unit"] = str(unit)
            if (
                category == BriefingEntityCategory.WEATHER
                and attrs.get("temperature") is not None
            ):
                entry["temperature"] = attrs["temperature"]
            elif category == BriefingEntityCategory.CLIMATE:
                if attrs.get("current_temperature") is not None:
                    entry["current_temperature"] = attrs["current_temperature"]
                if attrs.get("preset_mode") is not None:
                    entry["preset_mode"] = str(attrs["preset_mode"])
                temp_degraded, temp_range = self._get_climate_temp_quality(entity_id)
                if temp_degraded:
                    entry["temp_sensor_degraded"] = True
                    if temp_range is not None:
                        entry["temp_confidence_range"] = temp_range
            entities.append(entry)

        for weather_eid in self.configured_weather_entities:
            _append_entity(
                weather_eid, BriefingEntityCategory.WEATHER, NotebookScope.HOUSE
            )

        alarm_eid = str(self.config.get(CONF_ALARM_ENTITY) or "").strip()
        if alarm_eid:
            _append_entity(alarm_eid, BriefingEntityCategory.ALARM, NotebookScope.HOUSE)

        for cal_eid in self.configured_calendars:
            _append_entity(
                cal_eid, BriefingEntityCategory.CALENDAR, NotebookScope.HOUSE
            )

        for space_conf in self.spaces:
            climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
            if not climate_eid:
                continue
            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            curr_temp, preset, modes, _is_locked = self._get_climate_info(climate_eid)
            temp_degraded, temp_range = self._get_climate_temp_quality(climate_eid)
            space_info: dict[str, Any] = {
                "space_id": space_id,
                "name": space_name,
                "default_mode": space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
                "has_unoccupied_schedule": bool(
                    space_conf.get(CONF_UNOCCUPIED_SCHEDULE)
                ),
                "supported_hvac_modes": modes,
                "current_temp": curr_temp,
                "active_preset": preset,
            }
            if temp_degraded:
                space_info["temp_sensor_degraded"] = True
                if temp_range is not None:
                    space_info["temp_confidence_range"] = temp_range
            spaces_info.append(space_info)
            _append_entity(climate_eid, BriefingEntityCategory.CLIMATE, space_id)
            for sensor_eid in space_conf.get(CONF_PRESENCE_SENSORS) or []:
                s_eid = str(sensor_eid or "").strip()
                if s_eid:
                    _append_entity(s_eid, BriefingEntityCategory.PRESENCE, space_id)

        return spaces_info, entities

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

    @staticmethod
    def _build_calendar_or_note_trigger(
        *,
        before_today_cal: list[dict[str, Any]],
        after_today_cal: list[dict[str, Any]],
        before_tomorrow_cal: list[dict[str, Any]],
        after_tomorrow_cal: list[dict[str, Any]],
        affected_notes: list[Any],
    ) -> dict[str, Any]:
        """Build a descriptive trigger_event for calendar or standing-note re-evaluation."""
        if (
            before_today_cal != after_today_cal
            or before_tomorrow_cal != after_tomorrow_cal
        ):
            before_list = (
                before_today_cal
                if before_today_cal != after_today_cal
                else before_tomorrow_cal
            )
            after_list = (
                after_today_cal
                if before_today_cal != after_today_cal
                else after_tomorrow_cal
            )
            before_by_uid = {ev.get("uid"): ev for ev in before_list}
            after_by_uid = {ev.get("uid"): ev for ev in after_list}
            removed = [
                ev for uid, ev in before_by_uid.items() if uid not in after_by_uid
            ]
            changed_or_added = [
                ev
                for uid, ev in after_by_uid.items()
                if uid not in before_by_uid or before_by_uid[uid] != ev
            ]
            if changed_or_added:
                ev0 = changed_or_added[0]
                return {
                    "type": TriggerType.CALENDAR_EVENT.value,
                    "phase": CalendarBoundaryPhase.UPDATED.value,
                    "summary": str(ev0.get("summary") or "Calendar updated"),
                }
            if removed:
                ev0 = removed[0]
                return {
                    "type": TriggerType.CALENDAR_EVENT.value,
                    "phase": CalendarBoundaryPhase.DELETED.value,
                    "summary": str(ev0.get("summary") or "Calendar event deleted"),
                }
            return {
                "type": TriggerType.CALENDAR_EVENT.value,
                "phase": CalendarBoundaryPhase.UPDATED.value,
                "summary": "Calendar updated",
            }

        standing_affected = [
            n for n in affected_notes if n.scope != NotebookScope.PLAYBOOK
        ]
        return {
            "type": TriggerType.NOTEBOOK_UPDATED.value,
            "summary": (
                standing_affected[0].text[:80]
                if standing_affected
                else "Standing guidance updated"
            ),
        }

    async def async_replan_and_reconcile(
        self,
        *,
        trigger_event: dict[str, Any],
        weather_recovered: bool = False,
    ) -> None:
        """Re-run the macro-planner to refresh the Plan, then immediately reconcile live intraday state."""
        ran = await self.async_run_nightly_plan(weather_recovered=weather_recovered)
        if ran and not self._unloaded:
            await self.async_run_intraday_revision(
                trigger_event=trigger_event,
                bypass_cooldown=True,
            )

    async def async_delete_calendar_event(
        self,
        uid: str,
        *,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> bool:
        """Delete a Butler calendar event and re-plan+reconcile if it touched the active planning period."""
        now_local = dt_util.now()
        plan_period_start = self._get_plan_period_start(now_local)
        end_of_today = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        tomorrow_end = end_of_today + timedelta(days=1)
        before_today_cal = self._calendar_snapshot(plan_period_start, end_of_today)
        before_tomorrow_cal = self._calendar_snapshot(end_of_today, tomorrow_end)

        deleted = await self.calendar_store.async_delete_event(
            uid,
            recurrence_id=recurrence_id,
            recurrence_range=recurrence_range,
        )
        if not deleted:
            return False

        self.reschedule_calendar_boundary()
        self._notify_entities()

        after_today_cal = self._calendar_snapshot(plan_period_start, end_of_today)
        after_tomorrow_cal = self._calendar_snapshot(end_of_today, tomorrow_end)
        today_changed = before_today_cal != after_today_cal
        tomorrow_changed = before_tomorrow_cal != after_tomorrow_cal
        if today_changed or (now_local.hour >= NIGHTLY_PLAN_HOUR and tomorrow_changed):
            trigger = self._build_calendar_or_note_trigger(
                before_today_cal=before_today_cal,
                after_today_cal=after_today_cal,
                before_tomorrow_cal=before_tomorrow_cal,
                after_tomorrow_cal=after_tomorrow_cal,
                affected_notes=[],
            )
            self._spawn_task(self.async_replan_and_reconcile(trigger_event=trigger))
        return True

    async def async_brief_butler(
        self,
        messages: list[dict[str, str]],
        *,
        finalize: bool = False,
        user_name: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Run one conversational briefing turn via ai_task.generate_data."""
        now_local = dt_util.now()
        today_day = DAYS_OF_WEEK[now_local.weekday()]
        spaces_info, entities = self._build_briefing_inventory()

        plan_period_start = self._get_plan_period_start(now_local)
        upcoming = [
            ev.to_prompt_dict()
            for ev in self.calendar_store.get_upcoming_events(
                plan_period_start, days=31
            )
        ]
        standing_notes = [n.to_prompt_dict() for n in self.notebook_store.notes]
        pending_questions = [
            rec.to_question_dict()
            for rec in self.external_calendars.get_pending_questions(now_local)
        ]
        prompt = build_briefing_prompt(
            now_iso=now_local.isoformat(),
            today_day=today_day,
            spaces=spaces_info,
            entities=entities,
            guardrails=self.guardrails,
            standing_notes=standing_notes,
            upcoming_events=upcoming,
            pending_calendar_questions=pending_questions,
            location_context=self._get_location_context(),
            speaker=user_name,
            messages=messages,
            finalize=finalize,
        )
        valid_space_ids = {s["space_id"] for s in spaces_info}
        parsed = await self._async_call_ai_task(
            "hvac_butler_briefing",
            prompt,
            validator=lambda res: self._validate_briefing_emission(
                res, valid_space_ids
            ),
            enable_lookup_tools=True,
            include_history_tool=True,
        )
        reply = str(parsed.get("reply") or "Noted.")
        ready = bool(parsed.get("ready_to_commit", False))
        actions = parsed.get("calendar_actions")
        if not isinstance(actions, list):
            actions = []
        note_actions = parsed.get("note_actions")
        if not isinstance(note_actions, list):
            note_actions = []
        question_resolutions = parsed.get("question_resolutions")
        if not isinstance(question_resolutions, list):
            question_resolutions = []
        if not finalize:
            transcript = [
                *messages,
                {"role": ChatRole.ASSISTANT.value, "content": reply},
            ]
            await self.journal.async_record_briefing(
                {
                    "session_id": session_id,
                    "timestamp": now_local.isoformat(),
                    "status": BriefingSessionStatus.OPEN.value,
                    "user": user_name,
                    "messages": transcript,
                    "ready_to_commit": ready,
                    "proposed": {
                        "calendar_actions": actions,
                        "note_actions": note_actions,
                        "question_resolutions": question_resolutions,
                    },
                }
            )
        return {
            "reply": reply,
            "ready_to_commit": ready,
            "calendar_actions": actions,
            "note_actions": note_actions,
            "question_resolutions": question_resolutions,
        }

    async def async_commit_briefing(
        self,
        messages: list[dict[str, str]],
        proposed_actions: list[dict[str, Any]] | None = None,
        proposed_note_actions: list[dict[str, Any]] | None = None,
        proposed_question_resolutions: list[dict[str, Any]] | None = None,
        *,
        user_name: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Finalize and commit calendar, standing notebook & question resolution actions."""
        actions = list(proposed_actions or [])
        note_actions = list(proposed_note_actions or [])
        q_resolutions = list(proposed_question_resolutions or [])
        summary_reply = ""
        finalize_ran = False
        has_user_msg = any(
            str(m.get("role", "")).lower() == ChatRole.USER
            and str(m.get("content", "")).strip()
            for m in messages
        )
        if not actions and not note_actions and not q_resolutions and has_user_msg:
            finalize_ran = True
            final_res = await self.async_brief_butler(
                messages,
                finalize=True,
                user_name=user_name,
                session_id=session_id,
            )
            actions = list(final_res.get("calendar_actions") or [])
            note_actions = list(final_res.get("note_actions") or [])
            q_resolutions = list(final_res.get("question_resolutions") or [])
            summary_reply = str(final_res.get("reply") or "")

        valid_space_ids = {
            derive_space_id_and_name(self.hass, str(sc[CONF_CLIMATE_ENTITY]))[0]
            for sc in self.spaces
            if sc.get(CONF_CLIMATE_ENTITY)
        }
        now_local = dt_util.now()
        plan_period_start = self._get_plan_period_start(now_local)
        end_of_today = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        tomorrow_end = end_of_today + timedelta(days=1)
        before_today_cal = self._calendar_snapshot(plan_period_start, end_of_today)
        before_tomorrow_cal = self._calendar_snapshot(end_of_today, tomorrow_end)

        qid_to_butler_uid: dict[str, str] = {}
        counts, affected = await self.calendar_store.async_apply_actions(
            actions,
            now=now_local,
            valid_space_ids=valid_space_ids,
            question_links=qid_to_butler_uid,
        )
        note_counts, affected_notes = await self.notebook_store.async_apply_actions(
            note_actions, now=now_local, valid_space_ids=valid_space_ids
        )

        # Resolve any external calendar questions addressed in the briefing
        resolved_questions = 0
        if q_resolutions:
            for raw_res in q_resolutions:
                if not isinstance(raw_res, dict):
                    continue
                qid = str(raw_res.get("question_id") or "").strip()
                res_str = str(raw_res.get("resolution") or "").strip().lower()
                if not qid or res_str not in (
                    ExternalEventState.IMPORTED,
                    ExternalEventState.IGNORED,
                ):
                    continue
                rec = self.external_calendars.get_by_question_id(qid)
                if rec is None:
                    continue
                linked_uid: str | None = None
                if res_str == ExternalEventState.IMPORTED:
                    linked_uid = qid_to_butler_uid.get(qid)
                    if linked_uid is None and affected:
                        # Fallback match by summary similarity
                        rec_sum = rec.summary.lower()
                        for ev in affected:
                            if (
                                rec_sum in ev.summary.lower()
                                or ev.summary.lower() in rec_sum
                            ):
                                linked_uid = ev.uid
                                break
                    if linked_uid:
                        ev_obj = self.calendar_store.get_event(linked_uid)
                        if ev_obj is not None:
                            ev_obj.source_calendar = rec.calendar_entity_id
                            ev_obj.source_event_key = rec.event_key
                            ev_obj.source_summary = rec.summary
                            if rec.source_uid:
                                ev_obj.source_uid = rec.source_uid
                            await self.calendar_store._async_save()
                self.external_calendars.resolve_question(
                    qid,
                    resolution=(
                        ExternalEventState.IMPORTED
                        if res_str == ExternalEventState.IMPORTED
                        else ExternalEventState.IGNORED
                    ),
                    butler_event_uid=linked_uid,
                    now=now_local,
                )
                resolved_questions += 1

            if resolved_questions:
                await self.external_calendars.async_save()
                await self.async_sync_urgent_notification()

        self.reschedule_calendar_boundary()
        self._notify_entities()

        # Immediate re-plan + intraday reconciliation if standing house/space notes
        # changed, or if any calendar occurrence changed since yesterday's 21:00 plan
        # (or tomorrow at/after 21:00).
        triggered_reeval = False
        standing_notes_changed = any(
            n.scope != NotebookScope.PLAYBOOK for n in affected_notes
        )
        after_today_cal = self._calendar_snapshot(plan_period_start, end_of_today)
        after_tomorrow_cal = self._calendar_snapshot(end_of_today, tomorrow_end)
        today_calendar_changed = before_today_cal != after_today_cal
        tomorrow_calendar_changed = before_tomorrow_cal != after_tomorrow_cal
        affects_today = standing_notes_changed or today_calendar_changed
        affects_tomorrow = standing_notes_changed or tomorrow_calendar_changed
        if affects_today or (now_local.hour >= NIGHTLY_PLAN_HOUR and affects_tomorrow):
            triggered_reeval = True
            trigger = self._build_calendar_or_note_trigger(
                before_today_cal=before_today_cal,
                after_today_cal=after_today_cal,
                before_tomorrow_cal=before_tomorrow_cal,
                after_tomorrow_cal=after_tomorrow_cal,
                affected_notes=affected_notes,
            )
            self._spawn_task(self.async_replan_and_reconcile(trigger_event=trigger))

        await self.journal.async_record_briefing(
            {
                "session_id": session_id,
                "timestamp": now_local.isoformat(),
                "status": BriefingSessionStatus.COMMITTED.value,
                "user": user_name,
                "messages": list(messages),
                "finalize_ran": finalize_ran,
                "summary_reply": summary_reply,
                "proposed": {
                    "calendar_actions": actions,
                    "note_actions": note_actions,
                    "question_resolutions": q_resolutions,
                },
                "committed": {
                    "calendar": counts,
                    "notes": note_counts,
                    "questions_resolved": resolved_questions,
                    "triggered_reeval": triggered_reeval,
                },
                "affected_events": [ev.to_prompt_dict() for ev in affected],
                "affected_notes": [n.to_prompt_dict() for n in affected_notes],
            }
        )
        _LOGGER.info(
            "Call Butler commit by %s: calendar +%d/~%d/-%d, notes +%d/~%d/-%d, questions_resolved=%d, triggered_reeval=%s",
            user_name or "unknown",
            counts["added"],
            counts["updated"],
            counts["deleted"],
            note_counts["added"],
            note_counts["updated"],
            note_counts["deleted"],
            resolved_questions,
            triggered_reeval,
        )

        return {
            "committed": counts,
            "notes_committed": note_counts,
            "questions_resolved": resolved_questions,
            "summary_reply": summary_reply,
            "triggered_reeval": triggered_reeval,
        }

    async def async_sync_urgent_notification(self) -> None:
        """Create/update persistent_notification for urgent (<48h) calendar questions, or dismiss when clear."""
        notif_id = "hvac_butler_questions"
        urgent = self.external_calendars.get_urgent_questions(
            dt_util.now(), hours=EXTERNAL_CALENDAR_URGENT_HOURS
        )
        if not urgent:
            if self.hass.services.has_service("persistent_notification", "dismiss"):
                await self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": notif_id},
                    blocking=False,
                )
            return

        if not self.hass.services.has_service("persistent_notification", "create"):
            return

        lines = [
            f"- **{rec.summary}** ({rec.start[:16].replace('T', ' ')}): {rec.question}"
            for rec in urgent[:5]
        ]
        if len(urgent) > 5:
            lines.append(f"- *…and {len(urgent) - 5} more upcoming event(s).*")
        body = "\n".join(lines)
        dash_path = self.external_calendars.dashboard_path
        if dash_path:
            sep = "&" if "?" in dash_path else "?"
            body += (
                f"\n\n[Open Calendar Questions]({dash_path}{sep}hvac_butler=questions)"
            )
        else:
            body += "\n\nOpen your HVAC Butler card and select **Calendar Questions**."

        await self.hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "notification_id": notif_id,
                "title": f"HVAC Butler: {len(urgent)} Calendar Question{'s' if len(urgent) != 1 else ''}",
                "message": body,
            },
            blocking=False,
        )

    async def async_scan_external_calendars(self, *, days: int = 2) -> dict[str, int]:
        """Scan configured external calendars, sync time/delete changes, and AI-triage new/edited events."""
        calendars = self.configured_calendars
        stats = {
            "fetched": 0,
            "triaged": 0,
            "imported": 0,
            "ignored": 0,
            "asked": 0,
            "time_updated": 0,
            "deleted": 0,
        }
        if not calendars:
            return stats

        async with self._calendar_scan_lock:
            now_local = dt_util.now()
            window_start = now_local
            if days <= 2:
                window_end = (now_local + timedelta(days=2)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                fetch_end = window_end
            else:
                window_end = now_local + timedelta(days=days)
                fetch_end = now_local + timedelta(
                    days=max(days, EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS)
                )

            lookahead_fetched, succeeded = await async_fetch_external_events(
                self.hass, calendars, window_start, fetch_end
            )
            window_start_utc = dt_util.as_utc(window_start)
            window_end_utc = dt_util.as_utc(window_end)
            fetched = [
                ev
                for ev in lookahead_fetched
                if dt_util.as_utc(ev.end_dt()) > window_start_utc
                and dt_util.as_utc(ev.start_dt()) < window_end_utc
            ]
            mark_recurring_events(
                fetched, lookahead_fetched, self.external_calendars.records
            )
            stats["fetched"] = len(fetched)
            if not succeeded:
                return stats

            existing_butler_uids = {ev.uid for ev in self.calendar_store.events}
            butler_rrule_events = [ev for ev in self.calendar_store.events if ev.rrule]
            diff = self.external_calendars.reconcile(
                fetched=fetched,
                succeeded_calendars=succeeded,
                window_start=window_start,
                window_end=window_end,
                existing_butler_uids=existing_butler_uids,
                butler_rrule_events=butler_rrule_events,
            )

            plan_period_start = self._get_plan_period_start(now_local)
            end_of_today = (now_local + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            tomorrow_end = end_of_today + timedelta(days=1)
            before_today_cal = self._calendar_snapshot(plan_period_start, end_of_today)
            before_tomorrow_cal = self._calendar_snapshot(end_of_today, tomorrow_end)
            today_affected_summaries: list[str] = []
            butler_calendar_mutated = False

            # 0. Deterministic sync for source-linked recurring (rrule) Butler events
            for b_uid, exdate in diff.rrule_exdates:
                b_ev = self.calendar_store.get_event(b_uid)
                if await self.calendar_store.async_add_exdate(b_uid, exdate):
                    stats["deleted"] += 1
                    butler_calendar_mutated = True
                    if b_ev is not None and exdate == now_local.date().isoformat():
                        today_affected_summaries.append(b_ev.summary)

            for b_uid, exdate, moved_ev in diff.rrule_time_overrides:
                b_ev = self.calendar_store.get_event(b_uid)
                if b_ev is None:
                    continue
                await self.calendar_store.async_add_exdate(b_uid, exdate)
                override = await self.calendar_store.async_upsert_external_event(
                    existing_uid=None,
                    summary=b_ev.summary,
                    description=b_ev.description,
                    start=moved_ev.start,
                    end=moved_ev.end,
                    all_day=moved_ev.all_day,
                    spaces=dict(b_ev.spaces),
                    people=dict(b_ev.people),
                    playbook=b_ev.playbook,
                    source_calendar=moved_ev.calendar_entity_id,
                    source_event_key=moved_ev.event_key,
                    now=now_local,
                )
                if override is not None:
                    self.external_calendars.upsert_record(
                        moved_ev,
                        state=ExternalEventState.IMPORTED,
                        butler_event_uid=override.uid,
                        now=now_local,
                    )
                    stats["time_updated"] += 1
                    butler_calendar_mutated = True
                    if override.expand_occurrences(now_local, end_of_today):
                        today_affected_summaries.append(override.summary)

            # 1. Deterministic time-only sync on tracked imported events (0 AI calls)
            for rec, ev in diff.time_updates:
                if rec.butler_event_uid:
                    updated_ev = await self.calendar_store.async_update_event_times(
                        rec.butler_event_uid,
                        start=ev.start,
                        end=ev.end,
                        all_day=ev.all_day,
                        now=now_local,
                    )
                    if updated_ev is not None:
                        stats["time_updated"] += 1
                        butler_calendar_mutated = True
                        if updated_ev.expand_occurrences(now_local, end_of_today):
                            today_affected_summaries.append(updated_ev.summary)

            # 2. Deterministic cleanup for source-deleted events (0 AI calls)
            for rec in diff.deleted_records:
                if rec.butler_event_uid:
                    existing_ev = self.calendar_store.get_event(rec.butler_event_uid)
                    overlapped_today = bool(
                        existing_ev
                        and existing_ev.expand_occurrences(now_local, end_of_today)
                    )
                    if await self.calendar_store.async_delete_event(
                        rec.butler_event_uid
                    ):
                        stats["deleted"] += 1
                        butler_calendar_mutated = True
                        if overlapped_today and existing_ev is not None:
                            today_affected_summaries.append(existing_ev.summary)

            # 3. AI triage ONLY for genuinely new or content-modified events
            if diff.needs_triage:
                triage_payload: list[dict[str, Any]] = []
                by_key = {}
                for ev, existing_rec in diff.needs_triage:
                    by_key[ev.event_key] = (ev, existing_rec)
                    item = ev.to_triage_dict()
                    if existing_rec is not None:
                        item["previous_state"] = existing_rec.state
                        if existing_rec.butler_event_uid:
                            b_ev = self.calendar_store.get_event(
                                existing_rec.butler_event_uid
                            )
                            if b_ev is not None:
                                item["existing_butler_note"] = b_ev.to_prompt_dict()
                    triage_payload.append(item)

                spaces_info, _entities = self._build_briefing_inventory()
                standing_notes = [n.to_prompt_dict() for n in self.notebook_store.notes]
                existing_butler = [
                    ev.to_prompt_dict()
                    for ev in self.calendar_store.get_upcoming_events(
                        now_local, days=max(days, 14)
                    )
                ]
                prompt = build_calendar_triage_prompt(
                    now_iso=now_local.isoformat(),
                    today_day=DAYS_OF_WEEK[now_local.weekday()],
                    events_to_triage=triage_payload,
                    spaces=spaces_info,
                    standing_notes=standing_notes,
                    existing_butler_events=existing_butler,
                )
                valid_space_ids = {s["space_id"] for s in spaces_info}
                try:
                    parsed = await self._async_call_ai_task(
                        "hvac_butler_calendar_triage",
                        prompt,
                        validator=lambda res: self._validate_triage_emission(
                            res, valid_space_ids
                        ),
                    )
                except Exception as err:  # noqa: BLE001 - calendar triage must never crash loop
                    _LOGGER.warning("External calendar AI triage failed: %s", err)
                    parsed = {}

                decisions = (
                    parsed.get("decisions")
                    if isinstance(parsed, dict)
                    and isinstance(parsed.get("decisions"), list)
                    else []
                )

                for dec in decisions:
                    if not isinstance(dec, dict):
                        continue
                    key = str(dec.get("event_key") or "").strip()
                    if key not in by_key:
                        continue
                    ev, existing_rec = by_key[key]
                    action = str(dec.get("decision") or "").strip().lower()
                    stats["triaged"] += 1

                    if action == TriageDecision.IMPORT:
                        curated_summary = str(dec.get("summary") or ev.summary).strip()
                        curated_desc = str(dec.get("description") or "").strip()
                        playbook = dec.get("playbook")
                        raw_rrule = dec.get("rrule")
                        upserted = (
                            await self.calendar_store.async_upsert_external_event(
                                existing_uid=(
                                    existing_rec.butler_event_uid
                                    if existing_rec
                                    else None
                                ),
                                summary=curated_summary,
                                description=curated_desc,
                                start=ev.start,
                                end=ev.end,
                                all_day=ev.all_day,
                                spaces=dec.get("spaces"),
                                people=dec.get("people"),
                                playbook=str(playbook).strip() if playbook else None,
                                rrule=str(raw_rrule).strip() if raw_rrule else None,
                                source_calendar=ev.calendar_entity_id,
                                source_event_key=ev.event_key,
                                source_summary=ev.summary,
                                source_uid=ev.source_uid or None,
                                valid_space_ids=valid_space_ids,
                                now=now_local,
                            )
                        )
                        if upserted is not None:
                            self.external_calendars.upsert_record(
                                ev,
                                state=ExternalEventState.IMPORTED,
                                butler_event_uid=upserted.uid,
                                now=now_local,
                            )
                            stats["imported"] += 1
                            butler_calendar_mutated = True
                            if upserted.expand_occurrences(now_local, end_of_today):
                                today_affected_summaries.append(upserted.summary)
                    elif action == TriageDecision.ASK:
                        question = str(dec.get("question") or "").strip()
                        if not question:
                            question = f"Does '{ev.summary}' affect home occupancy or HVAC needs?"
                        self.external_calendars.upsert_record(
                            ev,
                            state=ExternalEventState.NEEDS_CLARIFICATION,
                            question=question,
                            now=now_local,
                        )
                        stats["asked"] += 1
                    elif action == TriageDecision.IGNORE:
                        if existing_rec and existing_rec.butler_event_uid:
                            old_ev = self.calendar_store.get_event(
                                existing_rec.butler_event_uid
                            )
                            if await self.calendar_store.async_delete_event(
                                existing_rec.butler_event_uid
                            ):
                                butler_calendar_mutated = True
                                if old_ev and old_ev.expand_occurrences(
                                    now_local, end_of_today
                                ):
                                    today_affected_summaries.append(old_ev.summary)
                        self.external_calendars.upsert_record(
                            ev,
                            state=ExternalEventState.IGNORED,
                            now=now_local,
                        )
                        stats["ignored"] += 1

            dirty = bool(
                diff.user_deleted_keys
                or diff.time_updates
                or diff.deleted_records
                or diff.rrule_exdates
                or diff.rrule_time_overrides
                or diff.records_mutated
                or stats["triaged"]
            )
            if dirty:
                await self.external_calendars.async_save()
                await self.async_sync_urgent_notification()
            if butler_calendar_mutated:
                self.reschedule_calendar_boundary()
            if dirty or butler_calendar_mutated:
                self._notify_entities()

            after_today_cal = self._calendar_snapshot(plan_period_start, end_of_today)
            after_tomorrow_cal = self._calendar_snapshot(end_of_today, tomorrow_end)
            today_cal_changed = before_today_cal != after_today_cal
            tomorrow_cal_changed = before_tomorrow_cal != after_tomorrow_cal
            if (
                today_cal_changed
                or bool(today_affected_summaries)
                or (now_local.hour >= NIGHTLY_PLAN_HOUR and tomorrow_cal_changed)
            ):
                trigger = self._build_calendar_or_note_trigger(
                    before_today_cal=before_today_cal,
                    after_today_cal=after_today_cal,
                    before_tomorrow_cal=before_tomorrow_cal,
                    after_tomorrow_cal=after_tomorrow_cal,
                    affected_notes=[],
                )
                self._spawn_task(self.async_replan_and_reconcile(trigger_event=trigger))

            return stats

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
        await self.external_calendars.async_load()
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
                    "hvac_fusion", "register_space_preset"
                ):
                    await self.hass.services.async_call(
                        "hvac_fusion",
                        "register_space_preset",
                        {
                            "entity_id": climate_eid,
                            "preset_name": BUTLER_PRESET_NAME,
                            "schedule_entity": butler_schedule_eid,
                        },
                        blocking=True,
                    )
                    self._registered_fusion_climates.append(climate_eid)

        # 2. Schedule nightly macro-planner at 21:00 local time
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass,
                self._handle_nightly_timer,
                hour=NIGHTLY_PLAN_HOUR,
                minute=NIGHTLY_PLAN_MINUTE,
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
        self.watch_manager.configure(watch_configs)

        # 5. Debounced baseline schedule edit monitor (catches occupied/unoccupied edits)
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

        self.watch_manager.clear()
        self._last_ai_fingerprint_by_space.clear()
        self._baseline_schedule_fingerprints.clear()
        self._pending_baseline_fingerprints.clear()
        self._dirty_baseline_spaces.clear()

        for cancel in self._deferred_cancels.values():
            cancel()
        self._deferred_cancels.clear()

        if self._startup_scan_cancel is not None:
            self._startup_scan_cancel()
            self._startup_scan_cancel = None

        self._disarm_weather_recovery_listener()

        if self._calendar_boundary_cancel is not None:
            self._calendar_boundary_cancel()
            self._calendar_boundary_cancel = None
        self._calendar_boundary_token += 1
        self._next_calendar_boundary_utc = None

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

    @staticmethod
    def _serialize_day_blocks(
        blocks: list[ScheduleBlock],
    ) -> tuple[tuple[int, int, str, float | None, float | None], ...]:
        return tuple(
            (b.start_min, b.end_min, b.hvac_mode, b.heat_to, b.cool_to) for b in blocks
        )

    @classmethod
    def _serialize_week_schedule(
        cls, week: dict[str, list[ScheduleBlock]]
    ) -> tuple[tuple[str, tuple[Any, ...]], ...]:
        return tuple(
            (day, cls._serialize_day_blocks(week.get(day, []))) for day in DAYS_OF_WEEK
        )

    @staticmethod
    def _parse_finite_float(raw: Any) -> float | None:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (ValueError, TypeError):
            return None
        return val if math.isfinite(val) else None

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
        if self._unloaded or self.status == ButlerStatus.ERROR:
            return []

        async with self._baseline_poll_lock:
            for sid, fp_val in pending_to_commit.items():
                # Only commit if no newer edit arrived while replanning
                if self._pending_baseline_fingerprints.get(sid) == fp_val:
                    self._baseline_schedule_fingerprints[sid] = fp_val
                    self._dirty_baseline_spaces.discard(sid)
                    self._pending_baseline_fingerprints.pop(sid, None)
        return changed_spaces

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
        indoor_temp_degraded: bool = False,
    ) -> dict[str, Any]:
        """Build a per-space context fingerprint for anti-spam lease checks."""
        planned_schedules: dict[str, tuple[Any, ...]] = {
            current_day: self._serialize_day_blocks(unsliced_today_blocks)
        }
        if planned_tomorrow is not None:
            tom_day, tom_blocks = planned_tomorrow
            planned_schedules[tom_day] = self._serialize_day_blocks(tom_blocks)
        return {
            "current_day": current_day,
            "unsliced_schedule": planned_schedules[current_day],
            "planned_schedules": planned_schedules,
            "alarm": alarm_state,
            "calendar": [
                (
                    ev.get("summary"),
                    ev.get("start"),
                    ev.get("end"),
                    ev.get("spaces"),
                    ev.get("people"),
                    ev.get("playbook"),
                )
                for ev in calendar_events
            ],
            "watched": self.watch_manager.get_watched_state_signature(
                space_id, now_utc=now_utc
            ),
            "indoor_temp": indoor_temp,
            "indoor_temp_degraded": bool(indoor_temp_degraded),
            "outdoor_temp": outdoor_temp,
        }

    @staticmethod
    def _is_fingerprint_materially_unchanged(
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

        for key in ("alarm", "calendar", "watched"):
            if prev.get(key) != curr.get(key):
                return False

        prev_deg = bool(prev.get("indoor_temp_degraded", False))
        curr_deg = bool(curr.get("indoor_temp_degraded", False))
        if prev_deg != curr_deg:
            return False

        if not curr_deg:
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
                    {
                        "space_id": w.space_id,
                        "matched_trigger": w.matched_trigger,
                        "watching_summary": w.watch.watching_summary,
                    }
                    for w in recheck_wakes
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
            trigger = {
                "type": TriggerType.WATCH_TRIGGERED.value,
                "space_id": w0.space_id,
                "reason": w0.reason.value,
                "matched_trigger": w0.matched_trigger,
                "watching_summary": w0.watch.watching_summary,
            }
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
                "rechecks": [
                    {
                        "space_id": w.space_id,
                        "matched_trigger": w.matched_trigger,
                        "watching_summary": w.watch.watching_summary,
                    }
                    for w in recheck_wakes
                ],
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
        bypass = wake_event.certainty.occupied >= 50
        if not bypass:
            remaining = self._cooldown_remaining_seconds(s_id)
            if remaining > 0:
                self._schedule_deferred_watch_recheck(s_id, remaining + 1.0)
                return

        trigger = {
            "type": TriggerType.WATCH_TRIGGERED.value,
            "space_id": s_id,
            "reason": wake_event.reason.value,
            "matched_trigger": wake_event.matched_trigger,
            "watching_summary": wake_event.watch.watching_summary,
        }
        self._spawn_task(
            self._async_dispatch_watch_intraday(
                s_id, trigger=trigger, bypass_cooldown=bypass
            )
        )

    async def _async_dispatch_watch_intraday(
        self, space_id: str, *, trigger: dict[str, Any], bypass_cooldown: bool
    ) -> None:
        """Run watch-triggered intraday revision and guarantee the space stays armed."""
        try:
            await self.async_run_intraday_revision(
                trigger_event=trigger,
                target_space_ids=[space_id],
                bypass_cooldown=bypass_cooldown,
            )
        finally:
            if not self._unloaded and space_id not in self._deferred_cancels:
                self.watch_manager.ensure_timer_armed(space_id)

    async def _async_handle_lease_expired(self, wake_event: WatchWakeEvent) -> None:
        """Anti-spam guard for safety-ceiling expirations: silently renew if nothing changed."""
        if self._unloaded:
            return
        s_id = wake_event.space_id
        space_conf = self._get_spaces_by_id().get(s_id)
        if space_conf is None:
            return

        try:
            now_local = dt_util.now()
            now_utc = dt_util.as_utc(now_local)
            current_day = DAYS_OF_WEEK[now_local.weekday()]
            tomorrow_day = DAYS_OF_WEEK[(now_local.weekday() + 1) % 7]
            butler_eid = self.butler_schedules.get(s_id)
            butler_week = (
                await async_read_schedule(self.hass, butler_eid)
                if butler_eid
                else {day: [] for day in DAYS_OF_WEEK}
            )
            if self._unloaded:
                return
            today_blocks = butler_week.get(current_day, [])
            tomorrow_blocks = butler_week.get(tomorrow_day, [])
            next_bnd_utc = self._next_schedule_boundary_utc(
                today_blocks, now_local, tomorrow_blocks=tomorrow_blocks
            )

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
                    parsed_out = self._parse_finite_float(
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
                    s_id, next_boundary_utc=next_bnd_utc, now_utc=datetime.now(UTC)
                )
                return

            remaining = self._cooldown_remaining_seconds(s_id)
            if remaining > 0:
                self._schedule_deferred_watch_recheck(s_id, remaining + 1.0)
                return

            trigger = {
                "type": TriggerType.WATCH_TRIGGERED.value,
                "space_id": s_id,
                "reason": wake_event.reason.value,
                "matched_trigger": wake_event.matched_trigger,
                "watching_summary": wake_event.watch.watching_summary,
            }
            await self.async_run_intraday_revision(
                trigger_event=trigger,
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
        weather_entities = self.configured_weather_entities
        if not weather_entities:
            self._weather_source = WeatherSource.UNAVAILABLE
            self._weather_active_entity = None
            self._weather_degraded = False
            self._disarm_weather_recovery_listener()
            self._record_weather_success()
            return {"current": {}}, None

        current_temp: float | None = None
        current_condition: str | None = None
        current_wind: float | None = None
        current_eid: str | None = None
        current_idx: int | None = None

        forecast_entries: list[dict[str, Any]] = []
        forecast_eid: str | None = None
        forecast_idx: int | None = None

        for idx, weather_eid in enumerate(weather_entities):
            state = self.hass.states.get(weather_eid)
            state_valid = (
                state is not None
                and str(state.state).strip().lower() not in INVALID_ENTITY_STATES
            )
            if state_valid and state is not None:
                parsed_temp = self._parse_finite_float(
                    state.attributes.get("temperature")
                )
                parsed_wind = self._parse_finite_float(
                    state.attributes.get("wind_speed")
                )
                if current_eid is None:
                    current_eid = weather_eid
                    current_idx = idx
                    current_condition = state.state
                    current_temp = parsed_temp
                    current_wind = parsed_wind
                else:
                    if current_temp is None and parsed_temp is not None:
                        current_temp = parsed_temp
                    if current_wind is None and parsed_wind is not None:
                        current_wind = parsed_wind

            # Skip forecast calls on entities explicitly marked unavailable/unknown
            if not forecast_entries and (state is None or state_valid):
                for forecast_type in (ForecastType.HOURLY, ForecastType.DAILY):
                    try:
                        resp = await self.hass.services.async_call(
                            Platform.WEATHER,
                            "get_forecasts",
                            {"entity_id": weather_eid, "type": forecast_type.value},
                            blocking=True,
                            return_response=True,
                        )
                        if isinstance(resp, dict):
                            entity_data = resp.get(weather_eid, resp)
                            entries = (
                                entity_data.get("forecast")
                                if isinstance(entity_data, dict)
                                else None
                            )
                            if isinstance(entries, (list, tuple)) and entries:
                                forecast_entries = list(entries)
                                forecast_eid = weather_eid
                                forecast_idx = idx
                                break
                    except Exception as err:
                        _LOGGER.debug(
                            "Weather %s forecast (%s) unavailable: %s",
                            weather_eid,
                            forecast_type,
                            err,
                        )

            if (
                current_eid is not None
                and current_temp is not None
                and forecast_entries
            ):
                break

        if not forecast_entries and current_eid is None:
            self._weather_source = WeatherSource.UNAVAILABLE
            self._weather_active_entity = None
            self._record_weather_failure()
            return {
                "status": WeatherStatus.UNAVAILABLE.value,
                "note": (
                    "Live weather and forecast are currently unavailable; do not assume "
                    "or invent weather conditions—stick to tuned baselines, calendar events, "
                    "and standing notes."
                ),
                "current": {},
            }, None

        active_idx = forecast_idx if forecast_idx is not None else current_idx
        active_eid = forecast_eid or current_eid
        source = WeatherSource.PRIMARY if active_idx == 0 else WeatherSource.FALLBACK
        if source == WeatherSource.FALLBACK and (
            self._weather_source != WeatherSource.FALLBACK
            or self._weather_active_entity != active_eid
        ):
            _LOGGER.warning(
                "Primary weather entity %s unavailable/incomplete; failing over to %s",
                weather_entities[0],
                active_eid,
            )
        self._weather_source = source
        self._weather_active_entity = active_eid
        if forecast_entries:
            self._record_weather_success()
        else:
            self._record_weather_failure()

        summary = summarize_forecast(
            forecast_entries,
            current_temp=current_temp,
            current_condition=current_condition,
            current_wind_speed=current_wind,
            tomorrow_date_str=tomorrow_date_str,
        )
        summary["current"]["entity_id"] = current_eid or active_eid
        summary["source"] = source.value
        if forecast_entries:
            summary["status"] = WeatherStatus.OK.value
        else:
            summary["status"] = WeatherStatus.PARTIAL.value
            summary["note"] = (
                "Weather forecast is currently unavailable; only current conditions are "
                "available—do not assume or invent tomorrow's forecast."
            )
        return summary, current_temp

    @staticmethod
    def _validate_briefing_emission(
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
                    scope_str.lower()
                    not in (NotebookScope.HOUSE, NotebookScope.PLAYBOOK)
                    and valid_space_ids
                    and scope_str not in valid_space_ids
                ):
                    errors.append(
                        f"note_actions[{idx}].scope {scope_str!r} must be 'house', 'playbook', or one of {sorted(valid_space_ids)}"
                    )
            triggers = act.get("triggers")
            if isinstance(triggers, dict) and isinstance(
                triggers.get("conditions"), list
            ):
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

        return errors

    @staticmethod
    def _validate_triage_emission(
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
        """Validate AI-emitted per-space `watch` objects (optional `recheck_at`)."""
        ai_spaces = parsed.get("spaces")
        if not isinstance(ai_spaces, dict):
            return [
                f"top-level 'spaces' object is required covering {sorted(space_ids)}"
            ]
        ref_utc = reference_utc or datetime.now(UTC)
        errors: list[str] = []
        for sid in space_ids:
            entry = ai_spaces.get(sid)
            if not isinstance(entry, dict):
                errors.append(
                    f"spaces[{sid!r}] object is required with a valid 'watch'"
                )
                continue
            errors.extend(
                validate_watch_emission(
                    entry.get("watch"),
                    space_id=sid,
                    now_utc=ref_utc,
                    known_entities=lambda eid, _sid=sid: (
                        self.watch_manager.is_known_entity(eid, space_id=_sid)
                    ),
                    known_areas=self.watch_manager.is_known_area,
                )
            )
        return errors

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
            service_data["entity_id"] = ai_entity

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
                if use_direct_api and self._is_tool_unsupported_error(err):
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
            else:
                if validator is not None:
                    validation_errors = validator(parsed)
                    if validation_errors and attempt < total_attempts - 1:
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

    @staticmethod
    def _is_tool_unsupported_error(err: Exception) -> bool:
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

    def _get_climate_info(
        self, climate_eid: str
    ) -> tuple[float | None, str | None, list[str], bool]:
        """Return (current_temp, active_preset, supported_hvac_modes, is_locked)."""
        state = self.hass.states.get(climate_eid)
        if state is None:
            return None, None, list(DEFAULT_HVAC_MODES), False

        attrs = state.attributes
        curr_temp = self._parse_finite_float(attrs.get("current_temperature"))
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
            low = self._parse_finite_float(raw_range[0])
            high = self._parse_finite_float(raw_range[1])
            if low is not None and high is not None:
                conf_range = [round(min(low, high), 1), round(max(low, high), 1)]
        return True, conf_range

    async def async_run_nightly_plan(
        self, *, manual: bool = False, weather_recovered: bool = False
    ) -> bool:
        """Run the 21:00 Nightly Macro-Planner across all configured spaces."""
        async with self._nightly_plan_lock:
            if self._unloaded:
                return False
            if weather_recovered and not self._weather_degraded:
                return False
            self._disarm_weather_recovery_listener()
            return await self._async_run_nightly_plan_locked(
                manual=manual, weather_recovered=weather_recovered
            )

    async def _async_run_nightly_plan_locked(
        self, *, manual: bool = False, weather_recovered: bool = False
    ) -> bool:
        """Execute the serialized Nightly Macro-Planner body."""
        if not self.spaces:
            self.status = ButlerStatus.IDLE
            self.daily_plan_summary = "No spaces configured."
            self._notify_entities()
            return False

        now_local = dt_util.now()
        tonight_day = DAYS_OF_WEEK[now_local.weekday()]
        tomorrow_dt = now_local + timedelta(days=1)
        tomorrow_day = DAYS_OF_WEEK[tomorrow_dt.weekday()]
        is_weekend_tomorrow = tomorrow_dt.weekday() >= 5
        # When run before 21:00 (e.g. daytime manual button press), plan full today (00:00–24:00)
        # plus tomorrow so the current day is populated immediately rather than left blank.
        tonight_start_min = (
            NIGHTLY_PLAN_HOUR * 60 if now_local.hour >= NIGHTLY_PLAN_HOUR else 0
        )
        today_start_time = minutes_to_time_str(tonight_start_min)

        self.status = ButlerStatus.PLANNING
        self._notify_entities()

        weather_summary, outdoor_temp = await self._async_get_weather_context(
            tomorrow_dt.date().isoformat()
        )
        weather_degraded = bool(
            self.configured_weather_entities
            and weather_summary.get("status")
            in (WeatherStatus.UNAVAILABLE.value, WeatherStatus.PARTIAL.value)
        )

        space_contexts: list[SpaceNightlyContext] = []
        space_meta: dict[str, dict[str, Any]] = {}

        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            occ_eid = space_conf.get(CONF_OCCUPIED_SCHEDULE)
            unocc_eid = space_conf.get(CONF_UNOCCUPIED_SCHEDULE) or ""
            if not climate_eid or not occ_eid:
                continue

            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            curr_temp, preset, modes, is_locked = self._get_climate_info(climate_eid)
            temp_degraded, temp_range = self._get_climate_temp_quality(climate_eid)
            default_mode = space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED)

            occ_week = await async_read_schedule(self.hass, occ_eid)
            unocc_week = (
                await async_read_schedule(self.hass, unocc_eid)
                if unocc_eid
                else {day: [] for day in DAYS_OF_WEEK}
            )

            occ_tonight = slice_blocks_to_window(
                occ_week[tonight_day], tonight_start_min, 1440
            )
            occ_tomorrow = slice_blocks_to_window(occ_week[tomorrow_day], 0, 1440)
            unocc_tonight = (
                slice_blocks_to_window(unocc_week[tonight_day], tonight_start_min, 1440)
                if unocc_eid
                else []
            )
            unocc_tomorrow = (
                slice_blocks_to_window(unocc_week[tomorrow_day], 0, 1440)
                if unocc_eid
                else []
            )

            use_unocc = default_mode != MODE_OCCUPIED and bool(unocc_eid)
            space_contexts.append(
                SpaceNightlyContext(
                    space_id=space_id,
                    name=space_name,
                    default_mode=default_mode if use_unocc else MODE_OCCUPIED,
                    current_temp=curr_temp,
                    active_preset=preset,
                    occupied_tonight=occ_tonight,
                    occupied_tomorrow=occ_tomorrow,
                    unoccupied_tonight=unocc_tonight,
                    unoccupied_tomorrow=unocc_tomorrow,
                    supported_hvac_modes=modes,
                    space_notes=self.notebook_store.format_notes_for_scope(space_id),
                    temp_sensor_degraded=temp_degraded,
                    temp_confidence_range=temp_range,
                )
            )
            space_meta[space_id] = {
                "name": space_name,
                "climate_eid": climate_eid,
                "curr_temp": curr_temp,
                "temp_degraded": temp_degraded,
                "default_mode": default_mode,
                "modes": set(modes),
                "is_locked": is_locked,
                "baseline_tonight": unocc_tonight if use_unocc else occ_tonight,
                "baseline_tomorrow": unocc_tomorrow if use_unocc else occ_tomorrow,
                "reference_tonight": [*occ_week[tonight_day], *unocc_week[tonight_day]],
                "reference_tomorrow": [
                    *occ_week[tomorrow_day],
                    *unocc_week[tomorrow_day],
                ],
                "baseline_fp": (
                    (
                        self._serialize_week_schedule(occ_week),
                        self._serialize_week_schedule(unocc_week),
                    )
                    if any(occ_week.values())
                    and (not unocc_eid or any(unocc_week.values()))
                    else None
                ),
            }

        if not space_contexts:
            self.status = ButlerStatus.IDLE
            self.daily_plan_summary = "No spaces with baseline schedules configured."
            self._notify_entities()
            return False

        location_context = self._get_location_context()

        tonight_start_dt = now_local.replace(
            hour=tonight_start_min // 60,
            minute=tonight_start_min % 60,
            second=0,
            microsecond=0,
        )
        tomorrow_end_dt = (now_local + timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        event_window_start = max(tonight_start_dt, now_local)
        nightly_events = self.calendar_store.get_events_in_range(
            event_window_start, tomorrow_end_dt
        )
        nightly_calendar_events = [ev.to_planner_dict() for ev in nightly_events]
        nightly_playbooks = self.notebook_store.get_reference_playbooks(
            active_events=nightly_events, weather_summary=weather_summary
        )

        ctx = NightlyPlanContext(
            timestamp_iso=now_local.isoformat(),
            tonight_day=tonight_day,
            tomorrow_day=tomorrow_day,
            is_weekend_tomorrow=is_weekend_tomorrow,
            weather_summary=weather_summary,
            spaces=space_contexts,
            today_start_time=today_start_time,
            location_context=location_context,
            house_notes=self.notebook_store.format_notes_for_scope(NotebookScope.HOUSE),
            calendar_events=nightly_calendar_events,
            reference_playbooks=nightly_playbooks,
        )
        prompt = build_nightly_prompt(ctx, self.guardrails)

        ai_json: dict[str, Any] | None = None
        ai_spaces: dict[str, Any] = {}
        ai_failed = False
        unlocked_space_ids = [
            sid for sid, meta in space_meta.items() if not meta["is_locked"]
        ]
        nightly_prompt_utc = datetime.now(UTC)
        try:
            ai_json = await self._async_call_ai_task(
                "hvac_butler_nightly_plan",
                prompt,
                validator=lambda res: self._validate_spaces_watches(
                    res, unlocked_space_ids, reference_utc=nightly_prompt_utc
                ),
                enable_lookup_tools=True,
            )
            ai_spaces = ai_json.get("spaces", {}) if isinstance(ai_json, dict) else {}
            self.last_error = None
        except Exception as err:
            ai_failed = True
            self.last_error = str(err).splitlines()[0][:240]
            _LOGGER.warning(
                "Nightly plan AI task failed, using deterministic heuristic fallback: %s",
                err,
            )
            ai_json = build_heuristic_nightly_plan(ctx, self.guardrails)
            ai_spaces = ai_json.get("spaces", {})

        if self._unloaded:
            return

        any_guardrail_fallback = False
        any_write_failed = False
        summaries: dict[str, str] = {}
        journal_spaces: dict[str, dict[str, Any]] = {}
        spaces_modified = 0
        guardrails = self.guardrails

        for space_id, meta in space_meta.items():
            if meta["is_locked"]:
                summaries[space_id] = "Skipped (schedule currently being edited)."
                journal_spaces[space_id] = {
                    "name": meta["name"],
                    "changed": False,
                    "summary": summaries[space_id],
                    "fallback": False,
                    "locked": True,
                    "comfort_boost": None,
                    "guardrail_notes": [],
                    "before_blocks": {
                        tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                        tomorrow_day: [
                            b.to_ha_dict() for b in meta["baseline_tomorrow"]
                        ],
                    },
                    "after_blocks": {
                        tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                        tomorrow_day: [
                            b.to_ha_dict() for b in meta["baseline_tomorrow"]
                        ],
                    },
                }
                continue

            ai_entry = (
                ai_spaces.get(space_id, {}) if isinstance(ai_spaces, dict) else {}
            )
            tonight_res = validate_and_clamp_blocks(
                ai_entry.get("tonight_remaining"),
                meta["baseline_tonight"],
                tonight_start_min,
                1440,
                guardrails,
                outdoor_temp_f=outdoor_temp,
                supported_hvac_modes=meta["modes"],
                reference_blocks=meta["reference_tonight"],
            )
            tomorrow_res = validate_and_clamp_blocks(
                ai_entry.get("tomorrow"),
                meta["baseline_tomorrow"],
                0,
                1440,
                guardrails,
                outdoor_temp_f=outdoor_temp,
                supported_hvac_modes=meta["modes"],
                reference_blocks=meta["reference_tomorrow"],
            )
            used_fallback = tonight_res.used_fallback or tomorrow_res.used_fallback
            blocks_changed = (
                tonight_res.blocks != meta["baseline_tonight"]
                or tomorrow_res.blocks != meta["baseline_tomorrow"]
            )
            if used_fallback and not ai_failed:
                any_guardrail_fallback = True

            butler_schedule_eid = self.butler_schedules.get(space_id)
            if not butler_schedule_eid:
                butler_schedule_eid = await async_ensure_butler_schedule(
                    self.hass, space_id, meta["name"]
                )
                if butler_schedule_eid:
                    self.butler_schedules[space_id] = butler_schedule_eid

            write_ok = True
            post_write_today: list[ScheduleBlock] = tonight_res.blocks
            if butler_schedule_eid:
                async with self._schedule_write_lock:
                    if self._unloaded:
                        return
                    tonight_write_blocks = tonight_res.blocks
                    if tonight_start_min > 0:
                        existing_butler_week = await async_read_schedule(
                            self.hass, butler_schedule_eid
                        )
                        existing_today = existing_butler_week.get(tonight_day, [])
                        if existing_today:
                            tonight_write_blocks = merge_intraday_blocks(
                                existing_today,
                                tonight_res.blocks,
                                split_min=tonight_start_min,
                            )
                    week_payload = build_butler_week_payload(
                        tonight_day=tonight_day,
                        tonight_blocks=tonight_write_blocks,
                        tomorrow_day=tomorrow_day,
                        tomorrow_blocks=tomorrow_res.blocks,
                    )
                    wrote = await async_write_butler_schedule(
                        self.hass,
                        butler_schedule_eid,
                        f"{meta['name']} Butler",
                        week_payload,
                    )
                    write_ok = wrote is not False
                    if write_ok:
                        post_write_today = tonight_write_blocks
            if not write_ok:
                blocks_changed = False
                any_write_failed = True
            if blocks_changed and not used_fallback:
                spaces_modified += 1

            if not write_ok:
                summaries[space_id] = "Schedule write failed; plan not applied."
            elif used_fallback:
                summaries[space_id] = "Fallback to baseline schedule."
            else:
                summaries[space_id] = str(
                    ai_entry.get("daily_plan_summary") or "Plan updated."
                )

            guardrail_notes: list[str] = []
            if not write_ok:
                guardrail_notes.append("Schedule write failed; blocks not applied.")
            if tonight_res.warnings:
                guardrail_notes.extend(tonight_res.warnings)
            if tonight_res.fallback_reason:
                guardrail_notes.append(
                    f"Tonight fallback: {tonight_res.fallback_reason}"
                )
            if tomorrow_res.warnings:
                guardrail_notes.extend(tomorrow_res.warnings)
            if tomorrow_res.fallback_reason:
                guardrail_notes.append(
                    f"Tomorrow fallback: {tomorrow_res.fallback_reason}"
                )

            recorded_tonight = (
                tonight_res.blocks if write_ok else meta["baseline_tonight"]
            )
            recorded_tomorrow = (
                tomorrow_res.blocks if write_ok else meta["baseline_tomorrow"]
            )
            if self._unloaded:
                return
            post_ai_utc = datetime.now(UTC)
            post_ai_local = dt_util.now()
            next_bnd_utc = self._next_schedule_boundary_utc(
                post_write_today,
                post_ai_local,
                tomorrow_blocks=recorded_tomorrow,
            )
            if ai_failed:
                self.watch_manager.arm_retry_lease(
                    space_id, delay=AI_FAILED_RETRY_LEASE, now_utc=post_ai_utc
                )
            else:
                self.watch_manager.install_watch(
                    space_id,
                    ai_entry.get("watch"),
                    next_boundary_utc=next_bnd_utc,
                    now_utc=post_ai_utc,
                )
                if write_ok:
                    if meta.get("baseline_fp") is not None:
                        async with self._baseline_poll_lock:
                            self._baseline_schedule_fingerprints[space_id] = meta[
                                "baseline_fp"
                            ]
                            if (
                                self._pending_baseline_fingerprints.get(space_id)
                                == meta["baseline_fp"]
                            ):
                                self._dirty_baseline_spaces.discard(space_id)
                                self._pending_baseline_fingerprints.pop(space_id, None)
                    end_of_today_plan = (post_ai_local + timedelta(days=1)).replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                    today_cal_plan = [
                        ev.to_planner_dict()
                        for ev in self.calendar_store.get_events_in_range(
                            post_ai_local, end_of_today_plan
                        )
                    ]
                    self._last_ai_fingerprint_by_space[space_id] = (
                        self._build_space_fingerprint(
                            space_id=space_id,
                            current_day=tonight_day,
                            unsliced_today_blocks=post_write_today,
                            alarm_state=self._get_current_alarm_state(),
                            calendar_events=today_cal_plan,
                            indoor_temp=meta.get("curr_temp"),
                            outdoor_temp=outdoor_temp,
                            now_utc=post_ai_utc,
                            planned_tomorrow=(tomorrow_day, recorded_tomorrow),
                            indoor_temp_degraded=bool(meta.get("temp_degraded", False)),
                        )
                    )
            active_watch = self.watch_manager.get_space_watch(space_id)
            journal_spaces[space_id] = {
                "name": meta["name"],
                "changed": bool(blocks_changed and not used_fallback),
                "summary": summaries[space_id],
                "fallback": bool(used_fallback),
                "locked": False,
                "comfort_boost": None,
                "guardrail_notes": guardrail_notes,
                **(
                    {"watch": active_watch.to_dict()}
                    if active_watch is not None
                    else {}
                ),
                "before_blocks": {
                    tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                    tomorrow_day: [b.to_ha_dict() for b in meta["baseline_tomorrow"]],
                },
                "after_blocks": {
                    tonight_day: [b.to_ha_dict() for b in recorded_tonight],
                    tomorrow_day: [b.to_ha_dict() for b in recorded_tomorrow],
                },
            }

        if self._unloaded:
            return

        total_spaces = len(space_meta)
        if ai_failed:
            self.daily_plan_headline = (
                f"Heuristic fallback ({spaces_modified} of {total_spaces} spaces adjusted)"
                if spaces_modified
                else f"Heuristic fallback (all {total_spaces} spaces match baseline)"
            )
        elif spaces_modified == 0:
            self.daily_plan_headline = f"All {total_spaces} spaces match baseline"
        else:
            self.daily_plan_headline = (
                f"{spaces_modified} of {total_spaces} spaces differ from baseline"
            )
        self.space_daily_summaries = summaries
        self.daily_plan_summary = " | ".join(
            f"{space_meta[s]['name']}: {txt}" for s, txt in summaries.items()
        )
        self.last_nightly_run = now_local.isoformat()
        self.status = (
            ButlerStatus.ERROR
            if any_write_failed
            else ButlerStatus.FALLBACK
            if (ai_failed or any_guardrail_fallback)
            else ButlerStatus.OK
        )
        self._weather_degraded = weather_degraded
        if weather_degraded:
            self._arm_weather_recovery_listener()
        else:
            self._disarm_weather_recovery_listener()

        trigger_type = (
            TriggerType.WEATHER_RECOVERED.value
            if weather_recovered
            else TriggerType.MANUAL_PLAN.value
            if manual
            else TriggerType.SCHEDULED_PLAN.value
        )
        await self.journal.async_append(
            {
                "timestamp": now_local.isoformat(),
                "kind": JournalKind.PLAN.value,
                "status": self.status,
                "heuristic": bool(ai_failed),
                "weather_degraded": weather_degraded,
                "trigger": {
                    "type": trigger_type,
                    "label": "Weather Recovery Plan" if weather_recovered else "Plan",
                    "manual": manual,
                },
                "target_days": [tonight_day, tomorrow_day],
                "weather_snapshot": weather_summary,
                "headline": self.daily_plan_headline,
                "error": self.last_error,
                "spaces": journal_spaces,
                "raw_response": ai_json,
            }
        )
        if not self._unloaded:
            self.reschedule_calendar_boundary()
        self._notify_entities()
        return True

    async def async_run_intraday_revision(
        self,
        trigger_event: dict[str, Any],
        target_space_ids: list[str] | None = None,
        bypass_cooldown: bool = False,
    ) -> bool:
        """Run event-driven Intraday Plan-Revision for affected space(s)."""
        now_local = dt_util.now()
        now_utc = dt_util.as_utc(now_local)
        current_day = DAYS_OF_WEEK[now_local.weekday()]
        # Quantize now to current minute (clamped < 1440)
        now_min = min(1439, now_local.hour * 60 + now_local.minute)
        now_time_str = minutes_to_time_str(now_min)

        weather_summary, outdoor_temp = await self._async_get_weather_context(
            now_local.date().isoformat()
        )

        alarm_eid = self.config.get(CONF_ALARM_ENTITY)
        current_alarm_state: str | None = None
        if alarm_eid:
            alarm_st = self.hass.states.get(alarm_eid)
            if (
                alarm_st is not None
                and str(alarm_st.state).lower() not in INVALID_ENTITY_STATES
            ):
                current_alarm_state = str(alarm_st.state).lower()

        latest_plan_spaces = self._get_valid_latest_plan_spaces(now_utc)

        space_contexts: list[SpaceIntradayContext] = []
        space_meta: dict[str, dict[str, Any]] = {}

        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            occ_eid = space_conf.get(CONF_OCCUPIED_SCHEDULE)
            unocc_eid = space_conf.get(CONF_UNOCCUPIED_SCHEDULE) or ""
            if not climate_eid or not occ_eid:
                continue

            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            if target_space_ids is not None and space_id not in target_space_ids:
                continue

            if not bypass_cooldown:
                last_ts = self._last_intraday_by_space.get(space_id)
                if (
                    last_ts is not None
                    and (now_utc - dt_util.as_utc(last_ts)) < INTRADAY_COOLDOWN_PERIOD
                ):
                    _LOGGER.debug(
                        "Skipping intraday revision for %s (cooldown active)", space_id
                    )
                    continue

            curr_temp, preset, modes, is_locked = self._get_climate_info(climate_eid)
            temp_degraded, temp_range = self._get_climate_temp_quality(climate_eid)
            default_mode = space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED)

            occ_week = await async_read_schedule(self.hass, occ_eid)
            unocc_week = (
                await async_read_schedule(self.hass, unocc_eid)
                if unocc_eid
                else {day: [] for day in DAYS_OF_WEEK}
            )
            butler_schedule_eid = self.butler_schedules.get(space_id)
            butler_week = (
                await async_read_schedule(self.hass, butler_schedule_eid)
                if butler_schedule_eid
                else {day: [] for day in DAYS_OF_WEEK}
            )

            occ_rem = slice_blocks_to_window(occ_week[current_day], now_min, 1440)
            unocc_rem = (
                slice_blocks_to_window(unocc_week[current_day], now_min, 1440)
                if unocc_eid
                else []
            )
            butler_rem = slice_blocks_to_window(butler_week[current_day], now_min, 1440)
            planned_rem = []
            plan_rec = latest_plan_spaces.get(space_id)
            if isinstance(plan_rec, dict):
                raw_plan_day = (plan_rec.get("after_blocks") or {}).get(current_day)
                if isinstance(raw_plan_day, list) and raw_plan_day:
                    try:
                        candidate_planned = slice_blocks_to_window(
                            parse_ha_blocks(raw_plan_day), now_min, 1440
                        )
                        if (
                            candidate_planned
                            and candidate_planned[0].start_min == now_min
                            and candidate_planned[-1].end_min == 1440
                            and all(
                                a.end_min == b.start_min
                                for a, b in itertools.pairwise(candidate_planned)
                            )
                        ):
                            planned_rem = candidate_planned
                    except (ValueError, KeyError, TypeError):
                        planned_rem = []

            live_cert = self.watch_manager.get_space_certainty(
                space_id, now_utc=now_utc
            )
            trigger_type = trigger_event.get("type")
            if trigger_type in (
                TriggerType.WATCH_TRIGGERED,
                TriggerType.PRESENCE_CHANGE,
                TriggerType.MANUAL_INTRADAY,
            ):
                if current_alarm_state in AWAY_ALARM_STATES:
                    wants_unocc = True
                elif live_cert.occupied >= 55:
                    wants_unocc = False
                elif live_cert.unoccupied >= 75 and live_cert.occupied < 50:
                    wants_unocc = True
                elif (
                    trigger_type == TriggerType.PRESENCE_CHANGE
                    and str(
                        trigger_event.get("to") or trigger_event.get("state") or ""
                    ).lower()
                    == STATE_OFF
                ):
                    wants_unocc = True
                else:
                    wants_unocc = default_mode != MODE_OCCUPIED
            elif str(trigger_event.get("to") or "").lower() in AWAY_ALARM_STATES or (
                trigger_type != TriggerType.ALARM_CHANGE
                and current_alarm_state in AWAY_ALARM_STATES
            ):
                wants_unocc = True
            else:
                # On disarmed / armed_home, each space reverts to its own default_mode
                wants_unocc = default_mode != MODE_OCCUPIED
            space_contexts.append(
                SpaceIntradayContext(
                    space_id=space_id,
                    name=space_name,
                    default_mode=default_mode,
                    current_temp=curr_temp,
                    active_preset=preset,
                    occupied_remaining=occ_rem,
                    unoccupied_remaining=unocc_rem,
                    current_butler_remaining=butler_rem,
                    planned_remaining=planned_rem,
                    supported_hvac_modes=modes,
                    space_notes=self.notebook_store.format_notes_for_scope(space_id),
                    presence_sensors=self.watch_manager.get_space_sensor_states(
                        space_id
                    ),
                    occupancy_certainty=live_cert.to_dict(include_contributions=True),
                    previous_watch_warnings=list(
                        self.watch_manager.get_previous_watch_warnings(space_id)
                    ),
                    temp_sensor_degraded=temp_degraded,
                    temp_confidence_range=temp_range,
                )
            )
            space_meta[space_id] = {
                "name": space_name,
                "climate_eid": climate_eid,
                "curr_temp": curr_temp,
                "temp_degraded": temp_degraded,
                "preset": preset,
                "modes": set(modes),
                "is_locked": is_locked,
                "existing_butler_today": butler_week[current_day],
                "existing_butler_week": butler_week,
                "current_butler_remaining": butler_rem,
                "baseline_remaining": (
                    unocc_rem if (wants_unocc and unocc_rem) else occ_rem
                ),
                "reference_today": [*occ_week[current_day], *unocc_week[current_day]],
            }

        if not space_contexts:
            return True

        self.status = ButlerStatus.REVISING
        self._notify_entities()

        raw_trigger_type = str(trigger_event.get("type", JournalKind.INTRADAY))
        deterministic_trigger_label = (
            (
                "Recheck"
                if trigger_event.get("reason") == WatchWakeReason.RECHECK_AT
                else "Watch"
            )
            if raw_trigger_type == TriggerType.WATCH_TRIGGERED
            else "Presence"
            if raw_trigger_type == TriggerType.PRESENCE_CHANGE
            else "Arm/Disarm"
            if raw_trigger_type == TriggerType.ALARM_CHANGE
            else "Calendar"
            if raw_trigger_type == TriggerType.CALENDAR_EVENT
            else "Notebook"
            if raw_trigger_type == TriggerType.NOTEBOOK_UPDATED
            else "Schedule Edit"
            if raw_trigger_type == TriggerType.BASELINE_SCHEDULE_CHANGED
            else "Manual Check"
            if raw_trigger_type == TriggerType.MANUAL_INTRADAY
            else "Weather Recovery"
            if raw_trigger_type == TriggerType.WEATHER_RECOVERED
            else raw_trigger_type.replace("_", " ").title()
        )
        journal_trigger = {
            **trigger_event,
            "type": raw_trigger_type,
            "label": deterministic_trigger_label,
        }

        recent_events = self.journal.get_recent_context_since_keyframe(
            target_space_ids=list(space_meta.keys())
        )
        end_of_today_dt = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        intraday_events = self.calendar_store.get_events_in_range(
            now_local, end_of_today_dt
        )
        intraday_calendar_events = [ev.to_planner_dict() for ev in intraday_events]
        intraday_playbooks = self.notebook_store.get_reference_playbooks(
            active_events=intraday_events, weather_summary=weather_summary
        )
        intraday_weather: dict[str, Any] = dict(weather_summary.get("current") or {})
        if weather_summary.get("status") is not None:
            intraday_weather["status"] = weather_summary["status"]
        if weather_summary.get("source") is not None:
            intraday_weather["source"] = weather_summary["source"]
        if weather_summary.get("note"):
            intraday_weather["note"] = weather_summary["note"]
        ctx = IntradayPlanContext(
            timestamp_iso=now_local.isoformat(),
            current_day=current_day,
            now_time=now_time_str,
            trigger_event=trigger_event,
            current_weather=intraday_weather,
            spaces=space_contexts,
            current_alarm_state=current_alarm_state,
            recent_events=recent_events,
            house_notes=self.notebook_store.format_notes_for_scope(NotebookScope.HOUSE),
            calendar_events=intraday_calendar_events,
            reference_playbooks=intraday_playbooks,
        )
        prompt = build_intraday_prompt(ctx, self.guardrails)

        ai_json: dict[str, Any] | None = None
        ai_failed = False
        target_watch_space_ids = list(space_meta.keys())
        intraday_prompt_utc = datetime.now(UTC)
        try:
            ai_json = await self._async_call_ai_task(
                "hvac_butler_intraday_revision",
                prompt,
                validator=lambda res: self._validate_spaces_watches(
                    res, target_watch_space_ids, reference_utc=intraday_prompt_utc
                ),
                enable_lookup_tools=True,
            )
            ai_spaces = ai_json.get("spaces", {}) if isinstance(ai_json, dict) else {}
            self.last_error = None
        except Exception as err:
            ai_failed = True
            self.last_error = str(err).splitlines()[0][:240]
            _LOGGER.warning(
                "Intraday revision AI task failed, using deterministic heuristic fallback: %s",
                err,
            )
            ai_json = build_heuristic_intraday_revision(ctx, self.guardrails)
            ai_spaces = ai_json.get("spaces", {})

        if self._unloaded:
            return not ai_failed

        explanations: dict[str, str] = {}
        journal_spaces: dict[str, dict[str, Any]] = {}
        spaces_changed = 0
        any_guardrail_fallback = False
        any_write_failed = False
        guardrails = self.guardrails
        has_comfort_boost = self.hass.services.has_service(
            "hvac_fusion", "comfort_boost"
        )

        for space_id, meta in space_meta.items():
            self._last_intraday_by_space[space_id] = now_utc
            ai_entry = (
                ai_spaces.get(space_id, {}) if isinstance(ai_spaces, dict) else {}
            )
            explanations[space_id] = str(
                ai_entry.get("intraday_explanation") or "No change needed."
            )

            before_remaining = meta["current_butler_remaining"]
            after_remaining = before_remaining
            blocks_changed = False
            used_fallback = False
            guardrail_notes: list[str] = []

            # 1. Apply schedule_updates if proposed and not edit-locked
            raw_updates = ai_entry.get("schedule_updates")
            post_write_today: list[ScheduleBlock] = meta["existing_butler_today"]
            if raw_updates and not meta["is_locked"]:
                res = validate_and_clamp_blocks(
                    raw_updates,
                    meta["baseline_remaining"],
                    now_min,
                    1440,
                    guardrails,
                    outdoor_temp_f=outdoor_temp,
                    supported_hvac_modes=meta["modes"],
                    reference_blocks=meta["reference_today"],
                )
                after_remaining = res.blocks
                used_fallback = bool(res.used_fallback)
                if res.warnings:
                    guardrail_notes.extend(res.warnings)
                if res.fallback_reason:
                    guardrail_notes.append(f"Fallback: {res.fallback_reason}")
                if used_fallback:
                    any_guardrail_fallback = True
                blocks_changed = after_remaining != before_remaining
                butler_schedule_eid = self.butler_schedules.get(space_id)
                write_ok = True
                merged_today_result: list[ScheduleBlock] = merge_intraday_blocks(
                    meta["existing_butler_today"], res.blocks, split_min=now_min
                )
                if butler_schedule_eid:
                    tomorrow_day = DAYS_OF_WEEK[(now_local.weekday() + 1) % 7]
                    async with self._schedule_write_lock:
                        if self._unloaded:
                            return not ai_failed
                        fresh_week = await async_read_schedule(
                            self.hass, butler_schedule_eid
                        )
                        fresh_today = (
                            fresh_week.get(current_day) or meta["existing_butler_today"]
                        )
                        merged_today_result = merge_intraday_blocks(
                            fresh_today, res.blocks, split_min=now_min
                        )
                        # Preserve tomorrow if already populated (e.g. after 21:00)
                        tomorrow_existing = fresh_week.get(tomorrow_day) or meta[
                            "existing_butler_week"
                        ].get(tomorrow_day, [])
                        week_payload = build_butler_week_payload(
                            tonight_day=current_day,
                            tonight_blocks=merged_today_result,
                            tomorrow_day=tomorrow_day if tomorrow_existing else None,
                            tomorrow_blocks=tomorrow_existing
                            if tomorrow_existing
                            else None,
                        )
                        wrote = await async_write_butler_schedule(
                            self.hass,
                            butler_schedule_eid,
                            f"{meta['name']} Butler",
                            week_payload,
                        )
                        write_ok = wrote is not False
                if not write_ok:
                    blocks_changed = False
                    any_write_failed = True
                    after_remaining = before_remaining
                    guardrail_notes.append("Schedule write failed; blocks not applied.")
                else:
                    post_write_today = merged_today_result
                if blocks_changed:
                    spaces_changed += 1

            # 2. Progressive enhancement: dispatch hvac_fusion.comfort_boost only if space is on "Butler"
            boost = validate_comfort_boost(ai_entry.get("comfort_boost"))
            boost_applied = False
            if (
                not self._unloaded
                and boost
                and has_comfort_boost
                and meta["preset"] == BUTLER_PRESET_NAME
            ):
                boost_applied = True
                await self.hass.services.async_call(
                    "hvac_fusion",
                    "comfort_boost",
                    {"entity_id": meta["climate_eid"], **boost},
                    blocking=False,
                )

            if self._unloaded:
                return not ai_failed

            # 3. Install ephemeral watch (or arm retry lease on AI outage) & update anti-spam fingerprint
            post_ai_utc = datetime.now(UTC)
            post_ai_local = dt_util.now()
            tomorrow_day_idx = DAYS_OF_WEEK[(post_ai_local.weekday() + 1) % 7]
            tomorrow_existing_blocks = meta["existing_butler_week"].get(
                tomorrow_day_idx, []
            )
            next_bnd_utc = self._next_schedule_boundary_utc(
                post_write_today,
                post_ai_local,
                tomorrow_blocks=tomorrow_existing_blocks or None,
            )
            if ai_failed:
                self.watch_manager.arm_retry_lease(
                    space_id, delay=AI_FAILED_RETRY_LEASE, now_utc=post_ai_utc
                )
            else:
                self.watch_manager.install_watch(
                    space_id,
                    ai_entry.get("watch"),
                    next_boundary_utc=next_bnd_utc,
                    now_utc=post_ai_utc,
                )
                if not meta["is_locked"] and (not raw_updates or write_ok):
                    self._last_ai_fingerprint_by_space[space_id] = (
                        self._build_space_fingerprint(
                            space_id=space_id,
                            current_day=current_day,
                            unsliced_today_blocks=post_write_today,
                            alarm_state=current_alarm_state,
                            calendar_events=intraday_calendar_events,
                            indoor_temp=meta.get("curr_temp"),
                            outdoor_temp=outdoor_temp,
                            now_utc=post_ai_utc,
                            indoor_temp_degraded=bool(meta.get("temp_degraded", False)),
                        )
                    )

            active_watch = self.watch_manager.get_space_watch(space_id)
            journal_spaces[space_id] = {
                "name": meta["name"],
                "changed": bool(blocks_changed or boost_applied),
                "summary": explanations[space_id],
                "fallback": bool(used_fallback),
                "locked": bool(meta["is_locked"]),
                "comfort_boost": (
                    {**boost, "applied": boost_applied} if boost else None
                ),
                "guardrail_notes": guardrail_notes,
                **(
                    {"watch": active_watch.to_dict()}
                    if active_watch is not None
                    else {}
                ),
                "before_blocks": {
                    current_day: [b.to_ha_dict() for b in before_remaining]
                },
                "after_blocks": {
                    current_day: [b.to_ha_dict() for b in after_remaining]
                },
            }

        if self._unloaded:
            return not ai_failed

        trigger_label = str(trigger_event.get("type", "event")).replace("_", " ")
        if ai_failed:
            self.intraday_headline = (
                f"Heuristic fallback: {spaces_changed} of {len(space_meta)} spaces revised ({trigger_label})"
                if spaces_changed
                else f"Heuristic fallback: no schedule changes ({trigger_label})"
            )
        else:
            self.intraday_headline = (
                f"{spaces_changed} of {len(space_meta)} spaces revised ({trigger_label})"
                if spaces_changed
                else f"No schedule changes ({trigger_label})"
            )
        self.space_intraday_explanations = explanations
        self.intraday_explanation = " | ".join(
            f"{space_meta[s]['name']}: {txt}" for s, txt in explanations.items()
        )
        self.last_trigger = trigger_event
        self.last_intraday_run = now_local.isoformat()
        self.status = (
            ButlerStatus.ERROR
            if any_write_failed
            else ButlerStatus.FALLBACK
            if (ai_failed or any_guardrail_fallback)
            else ButlerStatus.OK
        )
        await self.journal.async_append(
            {
                "timestamp": now_local.isoformat(),
                "kind": JournalKind.INTRADAY.value,
                "status": self.status,
                "heuristic": bool(ai_failed),
                "trigger": journal_trigger,
                "target_days": [current_day],
                "weather_snapshot": weather_summary,
                "headline": self.intraday_headline,
                "error": self.last_error if ai_failed else None,
                "spaces": journal_spaces,
                "raw_response": ai_json,
            }
        )
        if not self._unloaded:
            self.reschedule_calendar_boundary()
        self._notify_entities()
        return True
        return not ai_failed
