"""HVAC Butler coordinator managing nightly planning and intraday event revisions."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from collections.abc import Callable, Coroutine
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.const import SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.area_registry import EVENT_AREA_REGISTRY_UPDATED
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .calendar_store import ButlerCalendarEvent, ButlerCalendarStore
from .const import (
    BUTLER_PRESET_NAME,
    COMFORT_BOOST_THROTTLE_PERIOD,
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
    DAYS_OF_WEEK,
    DEFAULT_MAX_AI_DELTA_F,
    DEFAULT_MAX_COOL_TEMP,
    DEFAULT_MAX_HEAT_TEMP,
    DEFAULT_MIN_COOL_TEMP,
    DEFAULT_MIN_HEAT_TEMP,
    EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_NEAR_SCAN_MINUTES,
    EXTERNAL_CALENDAR_RECURRENCE_LOOKAHEAD_DAYS,
    EXTERNAL_CALENDAR_URGENT_HOURS,
    INTRADAY_COOLDOWN_MINUTES,
    MIN_DEADBAND_F,
    MODE_OCCUPIED,
    NIGHTLY_PLAN_HOUR,
    NIGHTLY_PLAN_MINUTE,
    RULES_TICK_INTERVAL,
    STATE_CHANGE_COALESCE_PERIOD,
    UNAVAILABLE_GRACE_PERIOD,
)
from .external_calendars import (
    ExternalCalendarStore,
    ExternalEventState,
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
from .notebook_store import HOUSE_SCOPE, PLAYBOOK_SCOPE, ButlerNotebookStore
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
from .rules_engine import (
    INVALID_ENTITY_STATES,
    CalendarEventSnapshot,
    EntitySnapshot,
    EvaluationContext,
    LastAISnapshot,
    OccupancyEffect,
    RuleSchemaError,
    ScheduleMode,
    SpaceCertainty,
    SpaceThermalSnapshot,
    build_ai_snapshot,
    build_starter_rules,
    evaluate_actions,
    evaluate_occupancy,
    load_rule_templates,
    should_escalate_ai,
)
from .rules_linter import get_supported_alarm_states
from .rules_store import (
    RulesStore,
    build_area_entity_map_and_watched_ids,
    extract_numeric_thresholds,
    extract_predicate_references,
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

_LOGGER = logging.getLogger(__name__)

AI_RETRY_DELAYS_SECONDS: tuple[float, ...] = (5.0, 15.0)
_TRANSITION_RETENTION = timedelta(minutes=60)
_FAILED_ESCALATION_TTL = timedelta(minutes=60)
_PLAN_MAX_AGE = timedelta(hours=30)
_REGISTRY_REFRESH_DEBOUNCE_SECONDS = 1.5
_AWAY_ALARM_STATES = frozenset(
    {
        AlarmControlPanelState.ARMED_AWAY.value,
        AlarmControlPanelState.ARMED_VACATION.value,
    }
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
        self.status: str = "idle"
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

        # Listeners, rules engine state, throttles, and observer callbacks
        self._unloaded: bool = False
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._unsub_listeners: list[Callable[[], None]] = []
        self._rule_unsub: list[Callable[[], None]] = []
        self._last_intraday_by_space: dict[str, datetime] = {}
        self._last_comfort_boost_by_space: dict[str, datetime] = {}
        self._entity_listeners: list[Callable[[], None]] = []
        self._calendar_boundary_cancel: Callable[[], None] | None = None
        self._registry_refresh_cancel: Callable[[], None] | None = None
        self._coalesce_eval_cancel: Callable[[], None] | None = None
        self._coalesce_pending_trigger: str = ""
        self.rules_store = RulesStore(
            hass, on_rules_changed=self.refresh_rule_subscriptions
        )
        self._area_entity_map: dict[str, dict[str, list[str]]] = {}
        self._watched_entity_ids: set[str] = set()
        self._numeric_thresholds: dict[str, set[tuple[str, float]]] = {}
        self._threshold_entered_utc: dict[tuple[str, str, float], datetime] = {}
        self._entity_transitions: dict[str, deque[tuple[str, str, datetime]]] = {}
        self._last_valid_state: dict[str, str] = {}
        self._entity_unavailable_since_utc: dict[str, datetime] = {}
        self._last_certainties: dict[str, SpaceCertainty] = {}
        self._last_ai_snapshot: LastAISnapshot | None = None
        self._pending_failed_escalation: dict[str, Any] | None = None
        self._space_current_mode: dict[str, ScheduleMode] = {}
        self._space_mode_day: dict[str, date] = {}
        self._rules_eval_lock = asyncio.Lock()
        self._schedule_write_lock = asyncio.Lock()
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
            "hvac_butler_updated",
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

    def _get_space_mode(self, space_id: str, today: date) -> ScheduleMode:
        """Return tracked ScheduleMode for `space_id`, resetting to PLANNED on midnight rollover."""
        saved_day = self._space_mode_day.get(space_id)
        if saved_day is not None and saved_day != today:
            self._space_current_mode[space_id] = ScheduleMode.PLANNED
            self._space_mode_day[space_id] = today
        return self._space_current_mode.get(space_id, ScheduleMode.PLANNED)

    def _set_space_mode(self, space_id: str, mode: ScheduleMode, today: date) -> None:
        self._space_current_mode[space_id] = mode
        self._space_mode_day[space_id] = today

    def _get_valid_latest_plan_spaces(self, now_utc: datetime) -> dict[str, Any]:
        """Return latest nightly plan's spaces dict only if within active planning horizon."""
        latest_plan = self.journal.get_latest_plan()
        if not isinstance(latest_plan, dict):
            return {}
        raw_ts = latest_plan.get("timestamp")
        if isinstance(raw_ts, str) and raw_ts:
            parsed_ts = dt_util.parse_datetime(raw_ts)
            if (
                parsed_ts is not None
                and (now_utc - dt_util.as_utc(parsed_ts)) > _PLAN_MAX_AGE
            ):
                return {}
        spaces = latest_plan.get("spaces")
        return spaces if isinstance(spaces, dict) else {}

    def reschedule_calendar_boundary(self, *, after: datetime | None = None) -> None:
        """Schedule a single point-in-time trigger for the next calendar event boundary."""
        if self._calendar_boundary_cancel is not None:
            self._calendar_boundary_cancel()
            self._calendar_boundary_cancel = None

        nxt = self.calendar_store.get_next_boundaries(after or dt_util.utcnow())
        if nxt is None:
            return
        boundary_utc, boundary_items = nxt

        @callback
        def _on_boundary(
            _now: datetime,
            _bdt_utc: datetime = boundary_utc,
            _items: list[tuple[str, ButlerCalendarEvent]] = boundary_items,
        ) -> None:
            self._calendar_boundary_cancel = None
            eval_utc = max(dt_util.utcnow(), _bdt_utc)
            eval_local = dt_util.as_local(eval_utc)
            if any(not ev.spaces for _ph, ev in _items):
                target_spaces: list[str] | None = None
            else:
                target_spaces = sorted({sid for _ph, ev in _items for sid in ev.spaces})
            label = ",".join(f"{ph}:{ev.uid}" for ph, ev in _items)
            self._spawn_task(
                self.async_evaluate_rules(
                    trigger_event=f"calendar_boundary:{label}",
                    target_space_ids=target_spaces,
                    now_override=eval_local,
                )
            )
            self.reschedule_calendar_boundary(after=eval_utc)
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

        def _append_entity(entity_id: str, category: str, scope: str) -> None:
            st = self.hass.states.get(entity_id)
            attrs = st.attributes if st is not None else {}
            entry: dict[str, Any] = {
                "entity_id": entity_id,
                "name": str(attrs.get("friendly_name") or entity_id),
                "category": category,
                "scope": scope,
                "current_state": str(st.state) if st is not None else "unavailable",
            }
            if attrs.get("device_class"):
                entry["device_class"] = str(attrs["device_class"])
            unit = attrs.get("unit_of_measurement") or attrs.get("temperature_unit")
            if unit:
                entry["unit"] = str(unit)
            if category == "weather" and attrs.get("temperature") is not None:
                entry["temperature"] = attrs["temperature"]
            elif category == "climate":
                if attrs.get("current_temperature") is not None:
                    entry["current_temperature"] = attrs["current_temperature"]
                if attrs.get("preset_mode") is not None:
                    entry["preset_mode"] = str(attrs["preset_mode"])
            entities.append(entry)

        weather_eid = str(self.config.get(CONF_WEATHER_ENTITY) or "").strip()
        if weather_eid:
            _append_entity(weather_eid, "weather", HOUSE_SCOPE)

        alarm_eid = str(self.config.get(CONF_ALARM_ENTITY) or "").strip()
        if alarm_eid:
            _append_entity(alarm_eid, "alarm", HOUSE_SCOPE)

        for cal_eid in self.configured_calendars:
            _append_entity(cal_eid, "calendar", HOUSE_SCOPE)

        for space_conf in self.spaces:
            climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
            if not climate_eid:
                continue
            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            curr_temp, preset, modes, _is_locked = self._get_climate_info(climate_eid)
            spaces_info.append(
                {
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
            )
            _append_entity(climate_eid, "climate", space_id)
            for sensor_eid in space_conf.get(CONF_PRESENCE_SENSORS) or []:
                s_eid = str(sensor_eid or "").strip()
                if s_eid:
                    _append_entity(s_eid, "presence", space_id)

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
                    "type": "calendar_event",
                    "phase": "updated",
                    "summary": str(ev0.get("summary") or "Calendar updated"),
                }
            if removed:
                ev0 = removed[0]
                return {
                    "type": "calendar_event",
                    "phase": "deleted",
                    "summary": str(ev0.get("summary") or "Calendar event deleted"),
                }
            return {
                "type": "calendar_event",
                "phase": "updated",
                "summary": "Calendar updated",
            }

        standing_affected = [n for n in affected_notes if n.scope != PLAYBOOK_SCOPE]
        return {
            "type": "notebook_updated",
            "summary": (
                standing_affected[0].text[:80]
                if standing_affected
                else "Standing guidance updated"
            ),
        }

    async def async_replan_and_reconcile(
        self, *, trigger_event: dict[str, Any]
    ) -> None:
        """Re-run the macro-planner to refresh the Plan, then immediately reconcile live intraday state."""
        await self.async_run_nightly_plan()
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
            self.hass.async_create_task(
                self.async_replan_and_reconcile(trigger_event=trigger)
            )
        return True

    async def async_brief_butler(
        self,
        messages: list[dict[str, str]],
        *,
        finalize: bool = False,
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
            messages=messages,
            finalize=finalize,
        )
        parsed = await self._async_call_ai_task("hvac_butler_briefing", prompt)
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
    ) -> dict[str, Any]:
        """Finalize and commit calendar, standing notebook & question resolution actions."""
        actions = list(proposed_actions or [])
        note_actions = list(proposed_note_actions or [])
        q_resolutions = list(proposed_question_resolutions or [])
        summary_reply = ""
        has_user_msg = any(
            str(m.get("role", "")).lower() == "user"
            and str(m.get("content", "")).strip()
            for m in messages
        )
        if not actions and not note_actions and not q_resolutions and has_user_msg:
            final_res = await self.async_brief_butler(messages, finalize=True)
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

        counts, affected = await self.calendar_store.async_apply_actions(
            actions, now=now_local, valid_space_ids=valid_space_ids
        )
        note_counts, affected_notes = await self.notebook_store.async_apply_actions(
            note_actions, now=now_local, valid_space_ids=valid_space_ids
        )

        # Resolve any external calendar questions addressed in the briefing
        resolved_questions = 0
        if q_resolutions:
            # Map optional question_id hints from calendar_actions to newly affected events
            qid_to_butler_uid: dict[str, str] = {}
            for idx, act in enumerate(actions):
                if (
                    isinstance(act, dict)
                    and act.get("question_id")
                    and idx < len(affected)
                ):
                    qid_to_butler_uid[str(act["question_id"])] = affected[idx].uid

            for raw_res in q_resolutions:
                if not isinstance(raw_res, dict):
                    continue
                qid = str(raw_res.get("question_id") or "").strip()
                res_str = str(raw_res.get("resolution") or "").strip().lower()
                if not qid or res_str not in ("imported", "ignored"):
                    continue
                rec = self.external_calendars.get_by_question_id(qid)
                if rec is None:
                    continue
                linked_uid: str | None = None
                if res_str == "imported":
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
                            await self.calendar_store._async_save()
                self.external_calendars.resolve_question(
                    qid,
                    resolution=(
                        ExternalEventState.IMPORTED
                        if res_str == "imported"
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
        standing_notes_changed = any(n.scope != PLAYBOOK_SCOPE for n in affected_notes)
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
            self.hass.async_create_task(
                self.async_replan_and_reconcile(trigger_event=trigger)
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
            fetched = [
                ev
                for ev in lookahead_fetched
                if ev.end_dt() > window_start and ev.start_dt() < window_end
            ]
            mark_recurring_events(
                fetched, lookahead_fetched, self.external_calendars.records
            )
            stats["fetched"] = len(fetched)
            if not succeeded:
                return stats

            existing_butler_uids = {ev.uid for ev in self.calendar_store.events}
            butler_rrule_events = [
                ev
                for ev in self.calendar_store.events
                if ev.rrule and ev.source_calendar
            ]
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
                    spaces=list(b_ev.spaces),
                    playbook=b_ev.playbook,
                    occupancy_effects=dict(b_ev.occupancy_effects),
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
                try:
                    parsed = await self._async_call_ai_task(
                        "hvac_butler_calendar_triage", prompt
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
                valid_space_ids = {
                    derive_space_id_and_name(self.hass, str(sc[CONF_CLIMATE_ENTITY]))[0]
                    for sc in self.spaces
                    if sc.get(CONF_CLIMATE_ENTITY)
                }

                for dec in decisions:
                    if not isinstance(dec, dict):
                        continue
                    key = str(dec.get("event_key") or "").strip()
                    if key not in by_key:
                        continue
                    ev, existing_rec = by_key[key]
                    action = str(dec.get("decision") or "").strip().lower()
                    stats["triaged"] += 1

                    if action == "import":
                        curated_summary = str(dec.get("summary") or ev.summary).strip()
                        curated_desc = str(dec.get("description") or "").strip()
                        spaces = (
                            dec.get("spaces")
                            if isinstance(dec.get("spaces"), list)
                            else []
                        )
                        playbook = dec.get("playbook")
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
                                spaces=spaces,
                                playbook=str(playbook).strip() if playbook else None,
                                source_calendar=ev.calendar_entity_id,
                                source_event_key=ev.event_key,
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
                    elif action == "ask":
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
                    elif action == "ignore":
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
                self.hass.async_create_task(
                    self.async_replan_and_reconcile(trigger_event=trigger)
                )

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
            result.append(
                {
                    "space_id": space_id,
                    "name": space_name,
                    "climate_entity": climate_eid,
                    "butler_schedule": self.butler_schedules.get(space_id),
                    "default_mode": space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
                    "active_preset": preset,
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
        await self.rules_store.async_load()
        self.reschedule_calendar_boundary()
        # 1. Ensure native schedule.<space>_butler exists for each configured space
        spaces_cfg_map: dict[str, dict[str, Any]] = {}
        sensor_kinds: dict[str, str | None] = {}
        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
            self._space_current_mode.setdefault(space_id, ScheduleMode.PLANNED)
            sensors = [
                str(s) for s in (space_conf.get(CONF_PRESENCE_SENSORS) or []) if s
            ]
            spaces_cfg_map[space_id] = {
                "default_mode": space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
                "presence_sensors": sensors,
            }
            for eid in sensors:
                sensor_kinds[eid] = self._classify_sensor_kind(eid)

            explicit_sched = space_conf.get(CONF_BUTLER_SCHEDULE)
            butler_eid = explicit_sched or await async_ensure_butler_schedule(
                self.hass, space_id, space_name
            )
            if butler_eid:
                self.butler_schedules[space_id] = butler_eid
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
                            "schedule_entity": butler_eid,
                        },
                        blocking=True,
                    )
                    self._registered_fusion_climates.append(climate_eid)

        # 2. Pre-warm rule templates on executor & seed starter rules once on initial setup
        await self.hass.async_add_executor_job(load_rule_templates)
        alarm_eid = self.config.get(CONF_ALARM_ENTITY)
        if not self.rules_store.seeded and spaces_cfg_map:
            supported_alarm = (
                get_supported_alarm_states(self.hass, alarm_eid) if alarm_eid else None
            )
            starter_occ, starter_act = build_starter_rules(
                spaces_cfg_map,
                alarm_entity=alarm_eid,
                sensor_kinds=sensor_kinds,
                alarm_supported_states=supported_alarm,
            )
            await self.rules_store.async_seed_starter_rules(starter_occ, starter_act)

        # 3. Schedule nightly macro-planner at 21:00 local time
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass,
                self._handle_nightly_timer,
                hour=NIGHTLY_PLAN_HOUR,
                minute=NIGHTLY_PLAN_MINUTE,
                second=0,
            )
        )

        # 4. Subscribe dynamically to all entities/areas referenced by active rules
        self.refresh_rule_subscriptions()
        self._unsub_listeners.append(
            self.hass.bus.async_listen(
                EVENT_AREA_REGISTRY_UPDATED, self._handle_registry_updated
            )
        )
        self._unsub_listeners.append(
            self.hass.bus.async_listen(
                EVENT_DEVICE_REGISTRY_UPDATED, self._handle_registry_updated
            )
        )
        self._unsub_listeners.append(
            self.hass.bus.async_listen(
                EVENT_ENTITY_REGISTRY_UPDATED, self._handle_registry_updated
            )
        )

        # 5. Schedule 5-minute periodic deterministic rules evaluation tick
        self._unsub_listeners.append(
            async_track_time_interval(
                self.hass,
                self._handle_rules_tick,
                RULES_TICK_INTERVAL,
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
                self.hass.async_create_task(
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

        for unsub in self._rule_unsub:
            unsub()
        self._rule_unsub.clear()

        if self._startup_scan_cancel is not None:
            self._startup_scan_cancel()
            self._startup_scan_cancel = None

        if self._calendar_boundary_cancel is not None:
            self._calendar_boundary_cancel()
            self._calendar_boundary_cancel = None

        if self._registry_refresh_cancel is not None:
            self._registry_refresh_cancel()
            self._registry_refresh_cancel = None

        if self._coalesce_eval_cancel is not None:
            self._coalesce_eval_cancel()
            self._coalesce_eval_cancel = None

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

    def _classify_sensor_kind(self, entity_id: str) -> str | None:
        """Classify a configured presence sensor into a starter rule kind, or None."""
        domain = entity_id.split(".", 1)[0].lower() if "." in entity_id else ""
        if domain in ("switch", "media_player"):
            return "supplemental"
        if domain != "binary_sensor":
            return None
        st = self.hass.states.get(entity_id)
        dev_class = (
            str(st.attributes.get("device_class") or "").lower()
            if st is not None
            else ""
        )
        if dev_class == "motion":
            return "motion_pir"
        if dev_class == "presence":
            return "presence_mmwave"
        return "occupancy_slow"

    @callback
    def refresh_rule_subscriptions(self) -> None:
        """Re-resolve HA Area entities and re-subscribe to watched rule entities."""
        for unsub in self._rule_unsub:
            unsub()
        self._rule_unsub.clear()

        alarm_eid = self.config.get(CONF_ALARM_ENTITY)
        occ_rules = self.rules_store.get_occupancy_rules()
        act_rules = self.rules_store.get_action_rules()
        self._area_entity_map, self._watched_entity_ids = (
            build_area_entity_map_and_watched_ids(
                self.hass, occ_rules, act_rules, alarm_entity=alarm_eid
            )
        )
        self._numeric_thresholds = extract_numeric_thresholds(occ_rules, act_rules)
        now_utc = dt_util.utcnow()
        for eid, pairs in self._numeric_thresholds.items():
            st = self.hass.states.get(eid)
            if st is None:
                continue
            try:
                num_val = float(st.state)
            except (TypeError, ValueError):
                continue
            for op, thresh in pairs:
                key = (eid, op, thresh)
                satisfied = (num_val > thresh) if op == "above" else (num_val < thresh)
                if satisfied:
                    self._threshold_entered_utc.setdefault(
                        key,
                        dt_util.as_utc(st.last_changed)
                        if st.last_changed is not None
                        else now_utc,
                    )
                else:
                    self._threshold_entered_utc.pop(key, None)

        if self._watched_entity_ids and not self._unloaded:
            self._rule_unsub.append(
                async_track_state_change_event(
                    self.hass,
                    sorted(self._watched_entity_ids),
                    self._handle_watched_state_change,
                )
            )

    @callback
    def _handle_registry_updated(self, _event: Event) -> None:
        """Debounce HA area/device/entity registry updates before re-subscribing."""
        if self._registry_refresh_cancel is not None:
            self._registry_refresh_cancel()

        @callback
        def _do_refresh(_now: datetime) -> None:
            self._registry_refresh_cancel = None
            self.refresh_rule_subscriptions()

        self._registry_refresh_cancel = async_call_later(
            self.hass, _REGISTRY_REFRESH_DEBOUNCE_SECONDS, _do_refresh
        )

    async def _handle_rules_tick(self, _now: datetime) -> None:
        await self.async_evaluate_rules(trigger_event="periodic_tick")

    async def _handle_near_calendar_scan(self, _now: datetime) -> None:
        await self.async_scan_external_calendars(days=2)

    async def _handle_nightly_timer(self, now: datetime) -> None:
        await self.async_run_nightly_plan()
        if self.configured_calendars:
            await self.async_scan_external_calendars(
                days=EXTERNAL_CALENDAR_FAR_LOOKAHEAD_DAYS
            )

    @callback
    def _schedule_rules_eval(
        self, trigger_event: str, *, immediate: bool = False
    ) -> None:
        """Schedule deterministic rule evaluation (immediate for alarm, 5s coalesced for bursts)."""
        if self._unloaded:
            return
        if immediate:
            if self._coalesce_eval_cancel is not None:
                self._coalesce_eval_cancel()
                self._coalesce_eval_cancel = None
            self._spawn_task(self.async_evaluate_rules(trigger_event=trigger_event))
            return

        self._coalesce_pending_trigger = trigger_event
        if self._coalesce_eval_cancel is not None:
            self._coalesce_eval_cancel()

        @callback
        def _fire_coalesced(_now: datetime) -> None:
            self._coalesce_eval_cancel = None
            trig = self._coalesce_pending_trigger or "state_change"
            self._coalesce_pending_trigger = ""
            self._spawn_task(self.async_evaluate_rules(trigger_event=trig))

        self._coalesce_eval_cancel = async_call_later(
            self.hass,
            STATE_CHANGE_COALESCE_PERIOD.total_seconds(),
            _fire_coalesced,
        )

    @callback
    def _handle_watched_state_change(self, event: Event) -> None:
        """Record state/threshold transitions (surviving 1h unavailable blips) and evaluate."""
        entity_id = str(event.data.get("entity_id") or "").strip().lower()
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if not entity_id or old_state is None or new_state is None:
            return
        old_val = str(old_state.state).lower()
        new_val = str(new_state.state).lower()
        if new_val == old_val:
            return

        now_utc = dt_util.utcnow()
        alarm_eid = str(self.config.get(CONF_ALARM_ENTITY) or "").strip().lower()
        is_alarm = bool(alarm_eid and entity_id == alarm_eid)

        # Seed last_valid_state from old_val when valid
        if old_val not in INVALID_ENTITY_STATES:
            self._last_valid_state[entity_id] = old_val

        # Entity dropped offline -> start 1h grace window while holding last_valid_state
        if new_val in INVALID_ENTITY_STATES:
            if old_val in INVALID_ENTITY_STATES:
                return
            self._entity_unavailable_since_utc.setdefault(entity_id, now_utc)
            return

        # Entity recovered from unavailable/unknown
        effective_old = old_val
        record_transition = True
        if old_val in INVALID_ENTITY_STATES:
            self._entity_unavailable_since_utc.pop(entity_id, None)
            prev_valid = self._last_valid_state.get(entity_id)
            if prev_valid is None:
                self._last_valid_state[entity_id] = new_val
                return
            if prev_valid == new_val:
                # Same state as before blip -> still re-evaluate rules in case grace expired,
                # without recording a synthetic transition.
                record_transition = False
            else:
                effective_old = prev_valid
        else:
            self._entity_unavailable_since_utc.pop(entity_id, None)

        self._last_valid_state[entity_id] = new_val

        # Numeric threshold-zone tracking: ignore non-crossing wattage/value jitter
        if entity_id in self._numeric_thresholds:
            try:
                num_val = float(new_val)
            except (TypeError, ValueError):
                num_val = None
            if num_val is not None:
                crossed = False
                for op, thresh in self._numeric_thresholds[entity_id]:
                    key = (entity_id, op, thresh)
                    was_in = key in self._threshold_entered_utc
                    now_in = (num_val > thresh) if op == "above" else (num_val < thresh)
                    if now_in and not was_in:
                        self._threshold_entered_utc[key] = now_utc
                        crossed = True
                    elif not now_in and was_in:
                        self._threshold_entered_utc.pop(key, None)
                        crossed = True
                if not crossed and record_transition:
                    return

        if record_transition:
            hist = self._entity_transitions.setdefault(entity_id, deque(maxlen=20))
            hist.append((effective_old, new_val, now_utc))
            cutoff_utc = now_utc - _TRANSITION_RETENTION
            while hist and hist[0][2] < cutoff_utc:
                hist.popleft()

        self._schedule_rules_eval(
            f"state_change:{entity_id}:{effective_old}->{new_val}",
            immediate=is_alarm,
        )

    def _get_sun_times(
        self, now_local: datetime
    ) -> tuple[datetime | None, datetime | None]:
        """Return today's local (sunrise, sunset) datetimes via HA's astral helper."""
        sr = get_astral_event_date(self.hass, SUN_EVENT_SUNRISE, now_local.date())
        ss = get_astral_event_date(self.hass, SUN_EVENT_SUNSET, now_local.date())
        return (
            dt_util.as_local(sr) if sr is not None else None,
            dt_util.as_local(ss) if ss is not None else None,
        )

    def _build_entity_snapshot(
        self, entity_id: str, now_local: datetime
    ) -> EntitySnapshot | None:
        """Build an EntitySnapshot using UTC elapsed-time math and 1h unavailable grace."""
        eid_low = entity_id.strip().lower()
        st = self.hass.states.get(entity_id) or self.hass.states.get(eid_low)
        if st is None:
            return None
        now_utc = dt_util.as_utc(now_local)
        state_val = str(st.state)
        state_low = state_val.lower()

        # Hold last_valid_state across brief (<1h) unavailable/unknown blips
        if state_low in INVALID_ENTITY_STATES:
            prev_valid = self._last_valid_state.get(eid_low)
            unavail_since = self._entity_unavailable_since_utc.get(eid_low)
            if (
                prev_valid is not None
                and unavail_since is not None
                and (now_utc - unavail_since) < UNAVAILABLE_GRACE_PERIOD
            ):
                state_val = prev_valid
        else:
            self._last_valid_state.setdefault(eid_low, state_low)

        for_min = 0.0
        if st.last_changed is not None:
            for_min = max(
                0.0, (now_utc - dt_util.as_utc(st.last_changed)).total_seconds() / 60.0
            )

        thresh_for: dict[tuple[str, float], float] = {}
        for op, thresh in self._numeric_thresholds.get(eid_low, ()):
            entered = self._threshold_entered_utc.get((eid_low, op, thresh))
            if entered is not None:
                thresh_for[(op, thresh)] = max(
                    0.0, (now_utc - entered).total_seconds() / 60.0
                )

        hist = self._entity_transitions.get(eid_low)
        if hist:
            recent = tuple(
                (o, n, max(0.0, (now_utc - ts).total_seconds() / 60.0))
                for o, n, ts in hist
                if (now_utc - ts) <= _TRANSITION_RETENTION
            )
            if recent:
                last_from, last_to, last_ago = recent[-1]
                return EntitySnapshot(
                    entity_id=eid_low,
                    state=state_val,
                    for_minutes=for_min,
                    last_changed_from=last_from,
                    last_changed_to=last_to,
                    changed_minutes_ago=last_ago,
                    recent_transitions=recent,
                    threshold_for_minutes=thresh_for,
                )
        return EntitySnapshot(
            entity_id=eid_low,
            state=state_val,
            for_minutes=for_min,
            threshold_for_minutes=thresh_for,
        )

    def _get_space_sensor_states(self, space_id: str) -> dict[str, dict[str, Any]]:
        """Return live state metadata for all configured and rule-referenced entities of a space."""
        now_local = dt_util.now()
        entity_ids: list[str] = []
        seen: set[str] = set()

        def _add(eid: str) -> None:
            clean = eid.strip().lower()
            if clean and clean not in seen:
                seen.add(clean)
                entity_ids.append(clean)

        for space_conf in self.spaces:
            climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
            if not climate_eid:
                continue
            sid, _ = derive_space_id_and_name(self.hass, climate_eid)
            if sid != space_id:
                continue
            for eid in space_conf.get(CONF_PRESENCE_SENSORS) or []:
                _add(str(eid))

        for rule in self.rules_store.get_occupancy_rules():
            if not rule.enabled or rule.space_id not in (space_id, "$space", "*"):
                continue
            direct_eids, area_queries = extract_predicate_references(rule.when)
            for eid in sorted(direct_eids):
                _add(eid)
            for area, dom, excl in sorted(area_queries):
                excl_set = {e.lower() for e in excl}
                for eid in self._area_entity_map.get(area, {}).get(dom, []):
                    if eid.lower() not in excl_set:
                        _add(eid)

        out: dict[str, dict[str, Any]] = {}
        for eid in entity_ids:
            snap = self._build_entity_snapshot(eid, now_local)
            if snap is not None:
                out[eid] = {
                    "state": snap.state,
                    "for_minutes": round(snap.for_minutes, 1),
                    "profile": self._classify_sensor_kind(eid) or "custom",
                }
        return out

    def get_rules_diagnostics(self) -> dict[str, Any]:
        """Return active rules, pending proposals, live certainties & AI snapshot for Diagnostics."""
        occ_out: dict[str, Any] = {}
        for sp in self.get_spaces_summary():
            sid = sp["space_id"]
            cert = self._last_certainties.get(sid)
            occ_out[sid] = {
                "certainty": cert.to_dict() if cert is not None else None,
                "current_mode": self._space_current_mode.get(
                    sid, ScheduleMode.PLANNED
                ).value,
                "sensors": self._get_space_sensor_states(sid),
            }
        return {
            "occupancy": occ_out,
            "occupancy_rules": [
                r.to_dict() for r in self.rules_store.get_occupancy_rules()
            ],
            "action_rules": [r.to_dict() for r in self.rules_store.get_action_rules()],
            "pending_proposals": [
                p.to_dict() for p in self.rules_store.get_pending_proposals()
            ],
            "last_ai_snapshot": (
                self._last_ai_snapshot.to_dict()
                if self._last_ai_snapshot is not None
                else None
            ),
        }

    @staticmethod
    def _apply_offset_to_blocks(
        blocks: list[ScheduleBlock], offset_f: float
    ) -> list[dict[str, Any]]:
        """Shift heat_to/cool_to on non-off blocks by offset_f and return HA dicts."""
        out: list[dict[str, Any]] = []
        for blk in blocks:
            d = blk.to_ha_dict()
            if offset_f and blk.hvac_mode != "off":
                if "heat_to" in d["data"]:
                    d["data"]["heat_to"] = round(
                        float(d["data"]["heat_to"]) + offset_f, 1
                    )
                if "cool_to" in d["data"]:
                    d["data"]["cool_to"] = round(
                        float(d["data"]["cool_to"]) + offset_f, 1
                    )
            out.append(d)
        return out

    async def async_evaluate_rules(
        self,
        *,
        trigger_event: str = "periodic_tick",
        target_space_ids: list[str] | None = None,
        now_override: datetime | None = None,
    ) -> dict[str, Any]:
        """Run Occupancy Combiner Engine -> Action Decision Engine -> bounded actions."""
        if self._unloaded:
            return {"certainties": {}, "decisions": {}, "escalated": False}

        escalation_work: dict[str, Any] | None = None

        async with self._rules_eval_lock:
            now_local = dt_util.as_local(now_override or dt_util.now())
            now_utc = dt_util.as_utc(now_local)
            today_date = now_local.date()
            current_day = DAYS_OF_WEEK[now_local.weekday()]
            now_min = min(1439, now_local.hour * 60 + now_local.minute)

            occ_rules = self.rules_store.get_occupancy_rules()
            act_rules = self.rules_store.get_action_rules()
            alarm_eid = self.config.get(CONF_ALARM_ENTITY)
            if not self._watched_entity_ids and (occ_rules or act_rules or alarm_eid):
                self._area_entity_map, self._watched_entity_ids = (
                    build_area_entity_map_and_watched_ids(
                        self.hass, occ_rules, act_rules, alarm_entity=alarm_eid
                    )
                )
                self._numeric_thresholds = extract_numeric_thresholds(
                    occ_rules, act_rules
                )

            sunrise, sunset = self._get_sun_times(now_local)
            alarm_snap = (
                self._build_entity_snapshot(alarm_eid, now_local) if alarm_eid else None
            )
            entities_map: dict[str, EntitySnapshot] = {}
            for eid in self._watched_entity_ids:
                snap = self._build_entity_snapshot(eid, now_local)
                if snap is not None:
                    entities_map[eid] = snap

            weather_eid = self.config.get(CONF_WEATHER_ENTITY)
            outdoor_temp: float | None = None
            if weather_eid:
                w_st = self.hass.states.get(weather_eid)
                if w_st is not None and w_st.attributes.get("temperature") is not None:
                    try:
                        outdoor_temp = float(w_st.attributes["temperature"])
                    except (ValueError, TypeError):
                        pass

            active_cal_snaps: list[CalendarEventSnapshot] = []
            for ev in self.calendar_store.get_events_in_range(
                now_utc, now_utc + timedelta(seconds=1)
            ):
                parsed_effects: dict[str, OccupancyEffect] = {}
                for eff_sid, raw_eff in (ev.occupancy_effects or {}).items():
                    if isinstance(raw_eff, dict):
                        try:
                            parsed_effects[str(eff_sid)] = OccupancyEffect.from_dict(
                                raw_eff
                            )
                        except RuleSchemaError:
                            continue
                active_cal_snaps.append(
                    CalendarEventSnapshot(
                        event_id=ev.uid,
                        summary=ev.summary,
                        playbook=ev.playbook,
                        spaces=list(ev.spaces),
                        active=True,
                        occupancy_effects=parsed_effects,
                    )
                )

            latest_plan_spaces = self._get_valid_latest_plan_spaces(now_utc)

            space_snaps: dict[str, SpaceThermalSnapshot] = {}
            space_runtime: dict[str, dict[str, Any]] = {}
            for space_conf in self.spaces:
                climate_eid = space_conf.get(CONF_CLIMATE_ENTITY)
                occ_eid = space_conf.get(CONF_OCCUPIED_SCHEDULE)
                unocc_eid = space_conf.get(CONF_UNOCCUPIED_SCHEDULE) or ""
                if not climate_eid or not occ_eid:
                    continue
                space_id, space_name = derive_space_id_and_name(self.hass, climate_eid)
                if target_space_ids is not None and space_id not in target_space_ids:
                    continue

                curr_temp, preset, modes, is_locked = self._get_climate_info(
                    climate_eid
                )
                default_mode = space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED)
                butler_eid = self.butler_schedules.get(space_id)

                occ_week = await async_read_schedule(self.hass, occ_eid)
                unocc_week = (
                    await async_read_schedule(self.hass, unocc_eid)
                    if unocc_eid
                    else {day: [] for day in DAYS_OF_WEEK}
                )
                butler_week = (
                    await async_read_schedule(self.hass, butler_eid)
                    if butler_eid
                    else {day: [] for day in DAYS_OF_WEEK}
                )

                butler_rem = slice_blocks_to_window(
                    butler_week[current_day], now_min, 1440
                )
                occ_rem = slice_blocks_to_window(occ_week[current_day], now_min, 1440)
                unocc_rem = (
                    slice_blocks_to_window(unocc_week[current_day], now_min, 1440)
                    if unocc_eid
                    else []
                )
                planned_rem: list[ScheduleBlock] = []
                plan_rec = latest_plan_spaces.get(space_id)
                if isinstance(plan_rec, dict):
                    raw_plan_day = (plan_rec.get("after_blocks") or {}).get(current_day)
                    if isinstance(raw_plan_day, list) and raw_plan_day:
                        try:
                            cand_rem = slice_blocks_to_window(
                                parse_ha_blocks(raw_plan_day), now_min, 1440
                            )
                            if (
                                cand_rem
                                and cand_rem[0].start_min == now_min
                                and cand_rem[-1].end_min == 1440
                            ):
                                planned_rem = cand_rem
                        except (ValueError, KeyError, TypeError):
                            planned_rem = []

                # Use the UNSLICED block containing now_min for stable schedule_block_key
                unsliced_today = butler_week[current_day] or occ_week[current_day]
                unsliced_blk = next(
                    (b for b in unsliced_today if b.start_min <= now_min < b.end_min),
                    None,
                )
                active_blk = (
                    butler_rem[0] if butler_rem else (occ_rem[0] if occ_rem else None)
                )
                cur_mode = self._get_space_mode(space_id, today_date)
                # For normally-unoccupied spaces on PLANNED, comfort target is occ_rem[0]
                target_blk = (
                    occ_rem[0]
                    if (
                        occ_rem
                        and (
                            cur_mode == ScheduleMode.UNOCCUPIED
                            or (
                                cur_mode == ScheduleMode.PLANNED
                                and default_mode != MODE_OCCUPIED
                            )
                        )
                    )
                    else active_blk
                )
                block_key = (
                    f"{unsliced_blk.start_min}-{unsliced_blk.end_min}"
                    if unsliced_blk is not None
                    else ""
                )
                space_snaps[space_id] = SpaceThermalSnapshot(
                    space_id=space_id,
                    current_temp_f=curr_temp,
                    target_heat_f=target_blk.heat_to if target_blk else None,
                    target_cool_f=target_blk.cool_to if target_blk else None,
                    current_mode=cur_mode,
                    default_mode=default_mode,
                    has_unoccupied_schedule=bool(unocc_eid),
                    schedule_block_key=block_key,
                )
                space_runtime[space_id] = {
                    "name": space_name,
                    "climate_eid": climate_eid,
                    "butler_eid": butler_eid,
                    "preset": preset,
                    "modes": set(modes),
                    "is_locked": is_locked,
                    "default_mode": default_mode,
                    "occ_rem": occ_rem,
                    "unocc_rem": unocc_rem,
                    "planned_rem": planned_rem,
                    "butler_rem": butler_rem,
                    "existing_butler_today": butler_week[current_day],
                    "existing_butler_week": butler_week,
                    "reference_today": [
                        *occ_week[current_day],
                        *unocc_week[current_day],
                    ],
                }

            if not space_snaps:
                return {"certainties": {}, "decisions": {}, "escalated": False}

            ctx = EvaluationContext(
                now=now_local,
                sunrise=sunrise,
                sunset=sunset,
                alarm=alarm_snap,
                outside_temp_f=outdoor_temp,
                entities=entities_map,
                area_entities=self._area_entity_map,
                calendar_events=active_cal_snaps,
                spaces=space_snaps,
                trigger_event=trigger_event,
            )
            certainties = evaluate_occupancy(occ_rules, ctx)
            self._last_certainties.update(certainties)
            decisions = evaluate_actions(act_rules, ctx, certainties)

            has_comfort_boost = self.hass.services.has_service(
                "hvac_fusion", "comfort_boost"
            )
            guardrails = self.guardrails
            escalate_spaces: list[str] = []
            journal_spaces: dict[str, dict[str, Any]] = {}
            triggered_rules: dict[str, str] = {}
            any_change = False

            for space_id, decision in decisions.items():
                rt = space_runtime[space_id]
                cert = certainties[space_id]
                if decision.action == "no_op":
                    continue
                if decision.action == "escalate_ai":
                    escalate_spaces.append(space_id)
                    continue

                blocks_changed = False
                boost_applied = False
                before_rem = rt["butler_rem"]
                after_rem = before_rem
                guardrail_notes: list[str] = []

                if decision.action == "conform_schedule" and not rt["is_locked"]:
                    if decision.schedule == "unoccupied" and rt["unocc_rem"]:
                        target_blocks = rt["unocc_rem"]
                    elif decision.schedule == "planned" and rt["planned_rem"]:
                        target_blocks = rt["planned_rem"]
                    elif decision.schedule == "planned":
                        target_blocks = (
                            rt["unocc_rem"]
                            if (rt["default_mode"] != MODE_OCCUPIED and rt["unocc_rem"])
                            else rt["occ_rem"]
                        )
                    else:
                        target_blocks = rt["occ_rem"]

                    if target_blocks:
                        raw_updates = self._apply_offset_to_blocks(
                            target_blocks, decision.offset_f
                        )
                        val_res = validate_and_clamp_blocks(
                            raw_updates,
                            target_blocks,
                            now_min,
                            1440,
                            guardrails,
                            outdoor_temp_f=outdoor_temp,
                            supported_hvac_modes=rt["modes"],
                            reference_blocks=rt["reference_today"],
                        )
                        after_rem = val_res.blocks
                        if val_res.warnings:
                            guardrail_notes.extend(val_res.warnings)
                        blocks_changed = after_rem != before_rem
                        write_ok = True
                        if blocks_changed and rt["butler_eid"]:
                            merged_today = merge_intraday_blocks(
                                rt["existing_butler_today"],
                                after_rem,
                                split_min=now_min,
                            )
                            tomorrow_day = DAYS_OF_WEEK[(now_local.weekday() + 1) % 7]
                            tomorrow_existing = rt["existing_butler_week"].get(
                                tomorrow_day, []
                            )
                            week_payload = build_butler_week_payload(
                                tonight_day=current_day,
                                tonight_blocks=merged_today,
                                tomorrow_day=tomorrow_day
                                if tomorrow_existing
                                else None,
                                tomorrow_blocks=(
                                    tomorrow_existing if tomorrow_existing else None
                                ),
                            )
                            async with self._schedule_write_lock:
                                wrote = await async_write_butler_schedule(
                                    self.hass,
                                    rt["butler_eid"],
                                    f"{rt['name']} Butler",
                                    week_payload,
                                )
                            write_ok = wrote is not False
                            if not write_ok:
                                blocks_changed = False
                        if write_ok and decision.schedule and rt["butler_eid"]:
                            self._set_space_mode(
                                space_id, ScheduleMode(decision.schedule), today_date
                            )

                wants_boost = (
                    decision.action == "comfort_boost" or decision.request_comfort_boost
                )
                if (
                    wants_boost
                    and not rt["is_locked"]
                    and has_comfort_boost
                    and rt["preset"] == BUTLER_PRESET_NAME
                ):
                    last_boost = self._last_comfort_boost_by_space.get(space_id)
                    throttle_ok = (
                        last_boost is None
                        or (now_utc - dt_util.as_utc(last_boost))
                        >= COMFORT_BOOST_THROTTLE_PERIOD
                    )
                    if throttle_ok:
                        boost_applied = True
                        self._last_comfort_boost_by_space[space_id] = now_utc
                        await self.hass.services.async_call(
                            "hvac_fusion",
                            "comfort_boost",
                            {"entity_id": rt["climate_eid"]},
                            blocking=False,
                        )

                if blocks_changed or boost_applied:
                    any_change = True
                    outcome_str = (
                        f"{rt['name']}: {decision.action}"
                        + (f" ({decision.schedule})" if decision.schedule else "")
                        + (
                            " + comfort_boost"
                            if boost_applied and decision.action != "comfort_boost"
                            else ""
                        )
                    )
                    if decision.matched_rule_id:
                        triggered_rules[decision.matched_rule_id] = outcome_str
                    for occ_rid in cert.matched_rules:
                        if not occ_rid.startswith("calendar:"):
                            triggered_rules[occ_rid] = (
                                f"{rt['name']}: certainty {cert.occupied}/{cert.unoccupied}"
                            )
                    journal_spaces[space_id] = {
                        "name": rt["name"],
                        "changed": True,
                        "summary": f"{decision.reason} (certainty {cert.occupied}/{cert.unoccupied})",
                        "fallback": False,
                        "locked": bool(rt["is_locked"]),
                        "comfort_boost": {"applied": True} if boost_applied else None,
                        "guardrail_notes": guardrail_notes,
                        "matched_action_rule": {
                            "id": decision.matched_rule_id,
                            "name": decision.matched_rule_name,
                        },
                        "matched_occupancy_rules": list(cert.matched_rules),
                        "before_blocks": {
                            current_day: [b.to_ha_dict() for b in before_rem]
                        },
                        "after_blocks": {
                            current_day: [b.to_ha_dict() for b in after_rem]
                        },
                    }

            if any_change:
                rule_trigger = {
                    "type": "rule_evaluation",
                    "label": "Rules",
                    "detail": trigger_event,
                }
                self.intraday_headline = (
                    f"Rules: {len(journal_spaces)} space(s) updated ({trigger_event})"
                )
                self.space_intraday_explanations.update(
                    {sid: sp["summary"] for sid, sp in journal_spaces.items()}
                )
                self.intraday_explanation = " | ".join(
                    f"{sp['name']}: {sp['summary']}" for sp in journal_spaces.values()
                )
                self.last_trigger = rule_trigger
                self.last_intraday_run = now_local.isoformat()
                self.status = "ok"
                await self.rules_store.async_record_triggers(
                    triggered_rules, now_local.isoformat()
                )
                await self.journal.async_append(
                    {
                        "timestamp": now_local.isoformat(),
                        "kind": "intraday",
                        "status": "ok",
                        "deterministic_rule": True,
                        "trigger": rule_trigger,
                        "target_days": [current_day],
                        "headline": self.intraday_headline,
                        "spaces": journal_spaces,
                    }
                )
                self._notify_entities()

            # Prepare AI escalation outside _rules_eval_lock so slow LLM retries
            # never block deterministic armed_away / lighting evaluations.
            alarm_is_away = (
                alarm_snap is not None
                and alarm_snap.state.lower() in _AWAY_ALARM_STATES
            )
            pending_retry = self._pending_failed_escalation
            if pending_retry is not None:
                failed_at = pending_retry.get("timestamp")
                if (
                    alarm_is_away
                    or not isinstance(failed_at, datetime)
                    or (now_utc - dt_util.as_utc(failed_at)) > _FAILED_ESCALATION_TTL
                ):
                    self._pending_failed_escalation = None
                    pending_retry = None
                else:
                    for psid in pending_retry.get("spaces", []):
                        if psid in space_snaps and psid not in escalate_spaces:
                            escalate_spaces.append(psid)

            if escalate_spaces:
                current_snap = build_ai_snapshot(ctx, certainties)
                esc = should_escalate_ai(
                    current_snap,
                    self._last_ai_snapshot,
                    target_space_ids=escalate_spaces,
                )
                if esc.should_escalate or pending_retry is not None:
                    trig_payload: dict[str, Any] = {
                        "type": "rule_escalation",
                        "label": "Rule Escalation",
                        "detail": trigger_event,
                        "reasons": esc.reasons or ["retry_after_ai_outage"],
                    }
                    if pending_retry is not None:
                        trig_payload["prior_failed_trigger"] = {
                            "detail": pending_retry.get("detail"),
                            "reasons": pending_retry.get("reasons"),
                            "failed_at": pending_retry["timestamp"].isoformat(),
                        }
                    escalation_work = {
                        "spaces": list(escalate_spaces),
                        "trigger": trig_payload,
                        "snapshot": current_snap,
                        "reasons": list(esc.reasons),
                        "pending_retry": pending_retry,
                        "current_day": current_day,
                        "now_min": now_min,
                        "now_utc": now_utc,
                    }

        escalated = False
        if escalation_work is not None and not self._unloaded:
            escalated = True
            esc_spaces: list[str] = escalation_work["spaces"]
            ai_ok = await self.async_run_intraday_revision(
                trigger_event=escalation_work["trigger"],
                target_space_ids=esc_spaces,
                bypass_cooldown=True,
            )
            current_snap = escalation_work["snapshot"]
            if ai_ok is not False:
                # Refresh schedule_block_key AFTER AI writes so the AI's own split block
                # doesn't cause a spurious self-trigger 5 minutes later, while still
                # catching when an AI-created custom block later transitions.
                esc_day = escalation_work["current_day"]
                esc_min = escalation_work["now_min"]
                for sid in esc_spaces:
                    butler_eid = self.butler_schedules.get(sid)
                    if butler_eid and sid in current_snap.spaces:
                        post_week = await async_read_schedule(self.hass, butler_eid)
                        post_blk = next(
                            (
                                b
                                for b in post_week.get(esc_day, [])
                                if b.start_min <= esc_min < b.end_min
                            ),
                            None,
                        )
                        if post_blk is not None:
                            current_snap.spaces[
                                sid
                            ].schedule_block_key = (
                                f"{post_blk.start_min}-{post_blk.end_min}"
                            )
                self._pending_failed_escalation = None
                if self._last_ai_snapshot is None:
                    self._last_ai_snapshot = current_snap
                else:
                    merged_spaces = dict(self._last_ai_snapshot.spaces)
                    for sid in esc_spaces:
                        if sid in current_snap.spaces:
                            merged_spaces[sid] = current_snap.spaces[sid]
                    self._last_ai_snapshot = LastAISnapshot(
                        alarm_state=current_snap.alarm_state,
                        outside_temp_f=current_snap.outside_temp_f,
                        spaces=merged_spaces,
                    )
            else:
                prior = escalation_work["pending_retry"]
                self._pending_failed_escalation = {
                    "timestamp": (
                        prior["timestamp"]
                        if prior is not None
                        else escalation_work["now_utc"]
                    ),
                    "spaces": list(esc_spaces),
                    "detail": (
                        prior.get("detail") if prior is not None else trigger_event
                    ),
                    "reasons": (
                        prior.get("reasons")
                        if prior is not None
                        else escalation_work["reasons"]
                    ),
                }

        return {
            "certainties": certainties,
            "decisions": decisions,
            "escalated": escalated,
        }

    async def async_run_manual_intraday(self, *, space_id: str | None = None) -> None:
        """Run an on-demand intraday evaluation (live state is passed separately in context)."""
        target_ids = [space_id] if space_id else None
        trigger: dict[str, Any] = {
            "type": "manual_intraday",
            "label": "Manual Check",
        }
        if space_id:
            trigger["space_id"] = space_id

        await self.async_run_intraday_revision(
            trigger_event=trigger,
            target_space_ids=target_ids,
            bypass_cooldown=True,
        )

    async def _async_get_weather_context(
        self, tomorrow_date_str: str
    ) -> tuple[dict[str, Any], float | None]:
        """Fetch current weather and condensed forecast from configured weather.* entity."""
        weather_eid = self.config.get(CONF_WEATHER_ENTITY)
        if not weather_eid:
            return {"current": {}}, None

        state = self.hass.states.get(weather_eid)
        current_temp: float | None = None
        current_condition: str | None = None
        current_wind: float | None = None
        if state is not None:
            current_condition = state.state
            raw_temp = state.attributes.get("temperature")
            if raw_temp is not None:
                try:
                    current_temp = float(raw_temp)
                except (ValueError, TypeError):
                    pass
            raw_wind = state.attributes.get("wind_speed")
            if raw_wind is not None:
                try:
                    current_wind = float(raw_wind)
                except (ValueError, TypeError):
                    pass

        forecast_entries: list[dict[str, Any]] = []
        for forecast_type in ("hourly", "daily"):
            try:
                resp = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": weather_eid, "type": forecast_type},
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
                    if entries:
                        forecast_entries = list(entries)
                        break
            except Exception as err:
                _LOGGER.debug(
                    "Weather %s forecast (%s) unavailable: %s",
                    weather_eid,
                    forecast_type,
                    err,
                )

        summary = summarize_forecast(
            forecast_entries,
            current_temp=current_temp,
            current_condition=current_condition,
            current_wind_speed=current_wind,
            tomorrow_date_str=tomorrow_date_str,
        )
        return summary, current_temp

    async def _async_call_ai_task(
        self, task_name: str, instructions: str
    ) -> dict[str, Any]:
        """Call HA's ai_task.generate_data with non-blocking async backoff retries."""
        ai_entity = self.config.get(CONF_AI_TASK_ENTITY)
        service_data: dict[str, Any] = {
            "task_name": task_name,
            "instructions": instructions,
        }
        if ai_entity:
            service_data["entity_id"] = ai_entity

        last_err: Exception | None = None
        total_attempts = 1 + len(AI_RETRY_DELAYS_SECONDS)
        for attempt in range(total_attempts):
            try:
                resp = await self.hass.services.async_call(
                    "ai_task",
                    "generate_data",
                    service_data,
                    blocking=True,
                    return_response=True,
                )
                return _extract_json_object(resp)
            except Exception as err:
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
        assert last_err is not None
        raise last_err

    def _get_climate_info(
        self, climate_eid: str
    ) -> tuple[float | None, str | None, list[str], bool]:
        """Return (current_temp, active_preset, supported_hvac_modes, is_locked)."""
        state = self.hass.states.get(climate_eid)
        if state is None:
            return None, None, ["heat_cool", "heat", "cool", "off"], False

        attrs = state.attributes
        curr_temp: float | None = None
        if attrs.get("current_temperature") is not None:
            try:
                curr_temp = float(attrs["current_temperature"])
            except (ValueError, TypeError):
                pass
        preset = attrs.get("preset_mode")
        raw_modes = attrs.get("hvac_modes")
        modes = (
            [str(m).lower() for m in raw_modes]
            if isinstance(raw_modes, (list, tuple)) and raw_modes
            else ["heat_cool", "heat", "cool", "off"]
        )
        is_locked = bool(attrs.get("schedule_editing", False))
        return curr_temp, str(preset) if preset is not None else None, modes, is_locked

    async def async_run_nightly_plan(self, *, manual: bool = False) -> None:
        """Run the 21:00 Nightly Macro-Planner across all configured spaces."""
        if not self.spaces:
            self.status = "idle"
            self.daily_plan_summary = "No spaces configured."
            self._notify_entities()
            return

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

        self.status = "planning"
        self._notify_entities()

        weather_summary, outdoor_temp = await self._async_get_weather_context(
            tomorrow_dt.date().isoformat()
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
                )
            )
            space_meta[space_id] = {
                "name": space_name,
                "climate_eid": climate_eid,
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
            }

        if not space_contexts:
            self.status = "idle"
            self.daily_plan_summary = "No spaces with baseline schedules configured."
            self._notify_entities()
            return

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
            house_notes=self.notebook_store.format_notes_for_scope(HOUSE_SCOPE),
            calendar_events=nightly_calendar_events,
            reference_playbooks=nightly_playbooks,
        )
        prompt = build_nightly_prompt(ctx, self.guardrails)

        ai_json: dict[str, Any] | None = None
        ai_spaces: dict[str, Any] = {}
        ai_failed = False
        try:
            ai_json = await self._async_call_ai_task("hvac_butler_nightly_plan", prompt)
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

        any_guardrail_fallback = False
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
            if used_fallback:
                if not ai_failed:
                    any_guardrail_fallback = True
            elif blocks_changed:
                spaces_modified += 1

            butler_eid = self.butler_schedules.get(space_id)
            if not butler_eid:
                butler_eid = await async_ensure_butler_schedule(
                    self.hass, space_id, meta["name"]
                )
                if butler_eid:
                    self.butler_schedules[space_id] = butler_eid

            if butler_eid:
                tonight_write_blocks = tonight_res.blocks
                if tonight_start_min > 0:
                    existing_butler_week = await async_read_schedule(
                        self.hass, butler_eid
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
                async with self._schedule_write_lock:
                    if not self._unloaded:
                        wrote = await async_write_butler_schedule(
                            self.hass,
                            butler_eid,
                            f"{meta['name']} Butler",
                            week_payload,
                        )
                        if wrote is not False:
                            self._set_space_mode(
                                space_id, ScheduleMode.PLANNED, now_local.date()
                            )

            if used_fallback:
                summaries[space_id] = "Fallback to baseline schedule."
            else:
                summaries[space_id] = str(
                    ai_entry.get("daily_plan_summary") or "Plan updated."
                )

            guardrail_notes: list[str] = []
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

            journal_spaces[space_id] = {
                "name": meta["name"],
                "changed": bool(blocks_changed and not used_fallback),
                "summary": summaries[space_id],
                "fallback": bool(used_fallback),
                "locked": False,
                "comfort_boost": None,
                "guardrail_notes": guardrail_notes,
                "before_blocks": {
                    tonight_day: [b.to_ha_dict() for b in meta["baseline_tonight"]],
                    tomorrow_day: [b.to_ha_dict() for b in meta["baseline_tomorrow"]],
                },
                "after_blocks": {
                    tonight_day: [b.to_ha_dict() for b in tonight_res.blocks],
                    tomorrow_day: [b.to_ha_dict() for b in tomorrow_res.blocks],
                },
            }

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
        self.status = "fallback" if (ai_failed or any_guardrail_fallback) else "ok"
        await self.journal.async_append(
            {
                "timestamp": now_local.isoformat(),
                "kind": "plan",
                "status": self.status,
                "heuristic": bool(ai_failed),
                "trigger": {
                    "type": "manual_plan" if manual else "scheduled_plan",
                    "label": "Plan",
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
        self._notify_entities()

    async def async_run_intraday_revision(
        self,
        trigger_event: dict[str, Any],
        target_space_ids: list[str] | None = None,
        bypass_cooldown: bool = False,
    ) -> bool:
        """Run event-driven Intraday Plan-Revision for affected space(s)."""
        now_local = dt_util.now()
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

        latest_plan_spaces = self._get_valid_latest_plan_spaces(
            dt_util.as_utc(now_local)
        )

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
                    and (
                        dt_util.as_utc(now_local) - dt_util.as_utc(last_ts)
                    ).total_seconds()
                    < INTRADAY_COOLDOWN_MINUTES * 60
                ):
                    _LOGGER.debug(
                        "Skipping intraday revision for %s (cooldown active)", space_id
                    )
                    continue

            curr_temp, preset, modes, is_locked = self._get_climate_info(climate_eid)
            default_mode = space_conf.get(CONF_DEFAULT_MODE, MODE_OCCUPIED)

            occ_week = await async_read_schedule(self.hass, occ_eid)
            unocc_week = (
                await async_read_schedule(self.hass, unocc_eid)
                if unocc_eid
                else {day: [] for day in DAYS_OF_WEEK}
            )
            butler_eid = self.butler_schedules.get(space_id)
            butler_week = (
                await async_read_schedule(self.hass, butler_eid)
                if butler_eid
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
                        planned_rem = slice_blocks_to_window(
                            parse_ha_blocks(raw_plan_day), now_min, 1440
                        )
                    except (ValueError, KeyError, TypeError):
                        planned_rem = []

            cert = self._last_certainties.get(space_id)
            if cert is not None:
                if cert.occupied >= 70 and cert.unoccupied <= 30:
                    live_occ_str: str | None = "occupied"
                elif cert.unoccupied >= 85 and cert.occupied <= 30:
                    live_occ_str = "unoccupied"
                elif cert.occupied >= 45 and cert.unoccupied <= 30:
                    live_occ_str = "suspected_occupied"
                elif cert.unoccupied >= 50 and cert.occupied <= 30:
                    live_occ_str = "suspected_unoccupied"
                else:
                    live_occ_str = "ambiguous"
            else:
                live_occ_str = None

            trigger_type = trigger_event.get("type")
            if trigger_type == "presence_change":
                occ_val = str(
                    trigger_event.get("occupancy_state")
                    or trigger_event.get("to")
                    or trigger_event.get("state")
                    or ""
                ).lower()
                wants_unocc = occ_val in (
                    "unoccupied",
                    "suspected_unoccupied",
                    "off",
                ) or (occ_val == "suspected_occupied" and default_mode != MODE_OCCUPIED)
            elif trigger_type in ("manual_intraday", "rule_escalation"):
                if current_alarm_state == "armed_away":
                    wants_unocc = True
                elif live_occ_str is not None:
                    wants_unocc = live_occ_str in (
                        "unoccupied",
                        "suspected_unoccupied",
                    ) or (
                        live_occ_str == "suspected_occupied"
                        and default_mode != MODE_OCCUPIED
                    )
                else:
                    wants_unocc = default_mode != MODE_OCCUPIED
            elif trigger_event.get("to") == "armed_away":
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
                    presence_sensors=self._get_space_sensor_states(space_id),
                    occupancy_state=live_occ_str,
                )
            )
            space_meta[space_id] = {
                "name": space_name,
                "climate_eid": climate_eid,
                "preset": preset,
                "modes": set(modes),
                "is_locked": is_locked,
                "existing_butler_today": butler_week[current_day],
                "existing_butler_week": butler_week,
                "current_butler_remaining": butler_rem,
                "occ_remaining": occ_rem,
                "unocc_remaining": unocc_rem,
                "planned_remaining": planned_rem,
                "baseline_remaining": (
                    unocc_rem if (wants_unocc and unocc_rem) else occ_rem
                ),
                "reference_today": [*occ_week[current_day], *unocc_week[current_day]],
            }

        if not space_contexts:
            return True

        self.status = "revising"
        self._notify_entities()

        raw_trigger_type = str(trigger_event.get("type", "intraday"))
        deterministic_trigger_label = (
            "Presence"
            if raw_trigger_type == "presence_change"
            else "Arm/Disarm"
            if raw_trigger_type == "alarm_change"
            else "Calendar"
            if raw_trigger_type == "calendar_event"
            else "Notebook"
            if raw_trigger_type == "notebook_updated"
            else "Manual Check"
            if raw_trigger_type == "manual_intraday"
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
        ctx = IntradayPlanContext(
            timestamp_iso=now_local.isoformat(),
            current_day=current_day,
            now_time=now_time_str,
            trigger_event=trigger_event,
            current_weather=weather_summary.get("current", {}),
            spaces=space_contexts,
            current_alarm_state=current_alarm_state,
            recent_events=recent_events,
            house_notes=self.notebook_store.format_notes_for_scope(HOUSE_SCOPE),
            calendar_events=intraday_calendar_events,
            reference_playbooks=intraday_playbooks,
        )
        prompt = build_intraday_prompt(ctx, self.guardrails)

        ai_json: dict[str, Any] | None = None
        ai_failed = False
        try:
            ai_json = await self._async_call_ai_task(
                "hvac_butler_intraday_revision", prompt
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

        explanations: dict[str, str] = {}
        journal_spaces: dict[str, dict[str, Any]] = {}
        spaces_changed = 0
        any_guardrail_fallback = False
        guardrails = self.guardrails
        has_comfort_boost = self.hass.services.has_service(
            "hvac_fusion", "comfort_boost"
        )

        for space_id, meta in space_meta.items():
            self._last_intraday_by_space[space_id] = now_local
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
                if blocks_changed:
                    spaces_changed += 1
                merged_today = merge_intraday_blocks(
                    meta["existing_butler_today"], res.blocks, split_min=now_min
                )
                butler_eid = self.butler_schedules.get(space_id)
                if butler_eid:
                    # Preserve tomorrow if already populated (e.g. after 21:00)
                    tomorrow_day = DAYS_OF_WEEK[(now_local.weekday() + 1) % 7]
                    tomorrow_existing = meta["existing_butler_week"].get(
                        tomorrow_day, []
                    )
                    week_payload = build_butler_week_payload(
                        tonight_day=current_day,
                        tonight_blocks=merged_today,
                        tomorrow_day=tomorrow_day if tomorrow_existing else None,
                        tomorrow_blocks=tomorrow_existing
                        if tomorrow_existing
                        else None,
                    )
                    async with self._schedule_write_lock:
                        if not self._unloaded:
                            wrote = await async_write_butler_schedule(
                                self.hass,
                                butler_eid,
                                f"{meta['name']} Butler",
                                week_payload,
                            )
                            if wrote is False:
                                blocks_changed = False
                if blocks_changed:
                    if (
                        meta.get("unocc_remaining")
                        and after_remaining == meta["unocc_remaining"]
                    ):
                        self._set_space_mode(
                            space_id, ScheduleMode.UNOCCUPIED, now_local.date()
                        )
                    elif (
                        meta.get("planned_remaining")
                        and after_remaining == meta["planned_remaining"]
                    ):
                        self._set_space_mode(
                            space_id, ScheduleMode.PLANNED, now_local.date()
                        )
                    elif (
                        meta.get("occ_remaining")
                        and after_remaining == meta["occ_remaining"]
                    ):
                        self._set_space_mode(
                            space_id, ScheduleMode.OCCUPIED, now_local.date()
                        )

            # 2. Progressive enhancement: dispatch hvac_fusion.comfort_boost only if space is on "Butler"
            boost = validate_comfort_boost(ai_entry.get("comfort_boost"))
            boost_applied = False
            if boost and has_comfort_boost and meta["preset"] == BUTLER_PRESET_NAME:
                boost_applied = True
                await self.hass.services.async_call(
                    "hvac_fusion",
                    "comfort_boost",
                    {"entity_id": meta["climate_eid"], **boost},
                    blocking=False,
                )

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
                "before_blocks": {
                    current_day: [b.to_ha_dict() for b in before_remaining]
                },
                "after_blocks": {
                    current_day: [b.to_ha_dict() for b in after_remaining]
                },
            }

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
        self.status = "fallback" if (ai_failed or any_guardrail_fallback) else "ok"
        await self.journal.async_append(
            {
                "timestamp": now_local.isoformat(),
                "kind": "intraday",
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
        self._notify_entities()
        return not ai_failed
