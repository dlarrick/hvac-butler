"""Native Home Assistant LLM / MCP tools for HVAC Butler (LLM_API_HOME_ASSISTANT)."""

from __future__ import annotations

from typing import Any, override

import probatio
from homeassistant.components.llm import LLMTools
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)

from .advisor_store import async_get_advisor_guide
from .butler_mcp_io import (
    DEFAULT_MAX_HISTORY_EVENTS,
    MAX_HISTORY_EVENTS_CAP,
    async_build_butler_snapshot,
    async_export_config_backup,
    async_get_presence_history,
    async_get_space_schedules,
    async_restore_config_backup,
    async_update_space_config,
    async_update_space_schedule,
    async_update_weather_hierarchy,
    get_active_config_entry,
    get_coordinator,
)
from .const import (
    CONF_ADVISOR_BASE_URL,
    DAYS_OF_WEEK,
    DEFAULT_ADVISOR_BASE_URL,
    DOMAIN,
    HA_WEATHER_CONDITIONS,
    VALID_HVAC_MODES,
    AlmanacAction,
    AlmanacActor,
    CrudAction,
    SpaceDefaultMode,
)
from .coordinator import HvacButlerCoordinator
from .ui_structure import async_get_ui_structure

_NON_EMPTY_STRING = probatio.All(str, probatio.Strip, probatio.NonEmpty())

_SCHEDULE_BLOCK_SCHEMA = probatio.Schema(
    {
        probatio.Required(
            "from",
            description="Block start time in HH:MM or HH:MM:SS (e.g. '00:00:00').",
        ): _NON_EMPTY_STRING,
        probatio.Required(
            "to",
            description=(
                "Block end time in HH:MM or HH:MM:SS (up to '24:00:00'; "
                "must satisfy from < to with no overlaps)."
            ),
        ): _NON_EMPTY_STRING,
        probatio.Required(
            "data",
            description=(
                "HVAC setpoint payload matching the thermostat's supported "
                "hvac_mode from hvac_butler__get_space_schedules (omit cool_to "
                "on heat-only or heat_to on cool-only systems)."
            ),
        ): probatio.Schema(
            {
                probatio.Required(
                    "hvac_mode",
                    description="Target HVAC mode for this block.",
                ): probatio.In(sorted(VALID_HVAC_MODES)),
                probatio.Optional(
                    "heat_to",
                    description=(
                        "Heating setpoint in °F (within configured guardrails; "
                        "keep at least guardrails.min_deadband below cool_to in heat_cool)."
                    ),
                ): float,
                probatio.Optional(
                    "cool_to",
                    description=(
                        "Cooling setpoint in °F (within configured guardrails; "
                        "keep at least guardrails.min_deadband above heat_to in heat_cool)."
                    ),
                ): float,
            }
        ),
    }
)

_SCHEDULE_DAYS_SCHEMA = probatio.Schema(
    {
        probatio.Optional(
            day,
            description=f"Complete ordered block list for {day} (omit day to preserve unchanged).",
        ): [_SCHEDULE_BLOCK_SCHEMA]
        for day in DAYS_OF_WEEK
    }
)

_PLAYBOOK_TRIGGERS_SCHEMA = probatio.Schema(
    {
        probatio.Optional(
            "conditions",
            description="Optional list of Home Assistant weather condition slugs (OR match).",
        ): probatio.Any(None, [probatio.In(list(HA_WEATHER_CONDITIONS))]),
        probatio.Optional(
            "temp_below_f",
            description="Optional outdoor temperature ceiling in °F (match when <= value).",
        ): probatio.Any(None, float, int),
        probatio.Optional(
            "temp_above_f",
            description="Optional outdoor temperature floor in °F (match when >= value).",
        ): probatio.Any(None, float, int),
        probatio.Optional(
            "wind_above_mph",
            description="Optional wind speed floor in mph (match when >= value).",
        ): probatio.Any(None, float, int),
    }
)

_NOTEBOOK_ACTION_SCHEMA = probatio.Schema(
    {
        probatio.Required(
            "action",
            description="'add' a new note, 'update' an existing note by uid, or 'delete' by uid.",
        ): probatio.In([a.value for a in CrudAction]),
        probatio.Optional(
            "uid",
            description="Existing note uid (required for 'update' and 'delete').",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "scope",
            description="Note scope: 'house', a configured '<space_id>', or 'playbook' (required for 'add').",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "name",
            description="Short playbook title (applies only when scope is 'playbook').",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "triggers",
            description=(
                "Optional weather-gate object {conditions, temp_below_f, temp_above_f, "
                "wind_above_mph} gating playbook inclusion (applies only when scope is 'playbook'; "
                "set null or omit for calendar-only playbooks or regular notes)."
            ),
        ): probatio.Any(None, _PLAYBOOK_TRIGGERS_SCHEMA),
        probatio.Optional(
            "text",
            description=(
                "Concise active-season tactical rule with exact entity_ids "
                "(required for 'add' and 'update')."
            ),
        ): _NON_EMPTY_STRING,
    }
)

_ALMANAC_ACTION_SCHEMA = probatio.Schema(
    {
        probatio.Required(
            "action",
            description="'upsert' to create/replace an entry, or 'delete' to remove it.",
        ): probatio.In([a.value for a in AlmanacAction]),
        probatio.Required(
            "slug",
            description="Lowercase slug matching ^[a-z0-9][a-z0-9_-]{0,63}$ (e.g. 'layout').",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "title",
            description="Human-readable entry title (required for 'upsert').",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "summary",
            description="1-sentence summary shown in Call Butler's compact Almanac index.",
        ): str,
        probatio.Optional(
            "content",
            description=(
                "Full plain-Markdown body replacing the entry (required for 'upsert'). "
                "Keep it clean and human-readable—homeowners browse it on sensor.hvac_butler_house_almanac."
            ),
        ): str,
    }
)

_CHECKIN_ACTION_SCHEMA = probatio.Schema(
    {
        probatio.Required(
            "action",
            description="'upsert' to schedule/update a check-in, or 'delete' to complete/remove one.",
        ): probatio.In([a.value for a in AlmanacAction]),
        probatio.Optional(
            "uid",
            description="Existing check-in uid (required for 'delete', optional for 'upsert' updates).",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "summary",
            description="Short title for the reminder (required for 'upsert').",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "description",
            default="",
            description="Concise description of what to cover at this check-in.",
        ): str,
        probatio.Optional(
            "start",
            description=(
                "Start date 'YYYY-MM-DD' (or ISO datetime), required for 'upsert'. "
                "Anchor seasonal check-ins to local climate transitions (ideally on weekends) "
                "rather than drifting fixed offsets."
            ),
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "end",
            description="Optional exclusive end date/datetime.",
        ): _NON_EMPTY_STRING,
        probatio.Optional(
            "all_day",
            default=True,
            description="Whether the reminder is an all-day calendar entry (default true).",
        ): bool,
        probatio.Optional(
            "advisor_topic",
            description=(
                "Recommended Advisor guide slug from hvac_butler__get_advisor_guide(topic='index') "
                "(e.g. 'butler_habit_and_tuneup_review')."
            ),
        ): _NON_EMPTY_STRING,
    }
)

_ADVISOR_PROMPT = (
    "HVAC Butler advisor tools are available on this API. Call "
    "hvac_butler__get_advisor_guide(topic='index') to fetch workflow guides "
    "before running a House Tour, habit/telemetry tune-up, seasonal check-in, "
    "or 7-day baseline schedule audit. Call hvac_butler__get_ui_structure when "
    "guiding the user through GUI-only menus (ai_task_entity, hard temperature "
    "safety bounds, adding/deleting spaces). Before making config or memory "
    "changes, consider calling hvac_butler__export_config_backup."
)


def _resolve_advisor_base_url(hass: HomeAssistant) -> str:
    coord = get_coordinator(hass)
    if coord is not None and coord.config.get(CONF_ADVISOR_BASE_URL):
        return str(coord.config[CONF_ADVISOR_BASE_URL])
    return DEFAULT_ADVISOR_BASE_URL


class _ButlerToolBase(Tool):
    """Shared base for HVAC Butler MCP tools with uniform argument validation & error handling."""

    integration = DOMAIN
    parameters = probatio.Schema({})

    @staticmethod
    def _error(message: str) -> ToolResult:
        return ToolResult(data={"error": message}, error=True)

    @staticmethod
    def _result(data: dict[str, Any]) -> ToolResult:
        return ToolResult(data=data, error="error" in data)

    @classmethod
    def _require_coordinator(
        cls, hass: HomeAssistant
    ) -> tuple[HvacButlerCoordinator | None, ToolResult | None]:
        coord = get_coordinator(hass)
        if coord is None:
            return None, cls._error("HVAC Butler is not currently loaded.")
        return coord, None

    @classmethod
    def _require_entry(
        cls, hass: HomeAssistant
    ) -> tuple[ConfigEntry | None, ToolResult | None]:
        entry = get_active_config_entry(hass)
        if entry is None:
            return None, cls._error("No HVAC Butler config entry found.")
        return entry, None

    @classmethod
    def _require_entry_and_coordinator(
        cls, hass: HomeAssistant
    ) -> tuple[ConfigEntry | None, HvacButlerCoordinator | None, ToolResult | None]:
        entry = get_active_config_entry(hass)
        coord = get_coordinator(hass)
        if entry is None or coord is None:
            return None, None, cls._error("HVAC Butler is not currently loaded.")
        return entry, coord, None

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        try:
            args = self.parameters(tool_input.tool_args)
        except probatio.Invalid as err:
            return self._error(str(err))
        return await self._async_execute(hass, args, llm_context)

    async def _async_execute(
        self,
        hass: HomeAssistant,
        args: dict[str, Any],
        llm_context: LLMContext,
    ) -> ToolResult:
        raise NotImplementedError


class GetAdvisorGuideTool(_ButlerToolBase):
    """Fetch hosted (ETag-cached) or bundled HVAC Butler Advisor guides."""

    name = "hvac_butler__get_advisor_guide"
    title = "Get HVAC Butler advisor guide"
    description = (
        "Retrieve an HVAC Butler Advisor guide in Markdown (or call with "
        "topic='index' to list available guides). Uses ETag-cached hosted guides "
        "with a bundled local fallback."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=True
    )
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "topic",
                default="index",
                description=(
                    "Guide slug to fetch (e.g. 'butler_house_tour', "
                    "'butler_habit_and_tuneup_review', 'schedule_efficiency_audit'), "
                    "or 'index' to list all compatible guides."
                ),
            ): _NON_EMPTY_STRING,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        result = await async_get_advisor_guide(
            hass, topic=args["topic"], base_url=_resolve_advisor_base_url(hass)
        )
        return self._result(result)


class GetUiStructureTool(_ButlerToolBase):
    """Return the live HVAC Butler Options Flow UI tree generated from strings.json."""

    name = "hvac_butler__get_ui_structure"
    title = "Get HVAC Butler Options Flow UI structure"
    description = (
        "Return a structured JSON map of the installed HVAC Butler Options Flow UI "
        "(entry path, verbatim menu/field labels, Save & Finish commit requirement, "
        "and quick click-paths for GUI-only tasks)."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        return ToolResult(data=await async_get_ui_structure(hass))


class GetSnapshotTool(_ButlerToolBase):
    """Return full HVAC Butler config, Notebook, Almanac, calendar, watches & telemetry."""

    name = "hvac_butler__get_snapshot"
    title = "Get HVAC Butler diagnostic snapshot"
    description = (
        "Return HVAC Butler's current config, spaces, weather status, Notebook, "
        "House Almanac entries, upcoming calendar events, Advisor check-ins, "
        "pending questions, active watches, recent journal/briefing summaries, "
        "and 30-day/90-day rolling prompt/tool telemetry in a single call."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "include_journal_details",
                default=False,
                description=(
                    "When true, include full before_blocks and after_blocks on each "
                    "recent_journal entry (default false omits verbose block diffs)."
                ),
            ): bool,
            probatio.Optional(
                "include_briefing_transcripts",
                default=False,
                description=(
                    "When true, include full Call Butler chat transcripts in recent_briefings "
                    "(default false returns compact metadata and latest turn summaries)."
                ),
            ): bool,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        result = await async_build_butler_snapshot(
            hass,
            coord,
            include_journal_details=bool(args["include_journal_details"]),
            include_briefing_transcripts=bool(args["include_briefing_transcripts"]),
        )
        return ToolResult(data=result)


class GetPresenceHistoryTool(_ButlerToolBase):
    """Query Recorder state history strictly for configured presence, alarm & climate entities."""

    name = "hvac_butler__get_presence_history"
    title = "Get HVAC Butler presence and alarm history"
    description = (
        "Query Home Assistant Recorder state transitions strictly for configured "
        "HVAC Butler presence sensors, person.* trackers, alarm control panel, and "
        "space climate entities (fills the non-numeric state history gap in "
        "history__get_history). Optionally includes recent_journal entries."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "start_time",
                description="ISO-8601 start timestamp (UTC or offset-aware). Max 14-day window.",
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "end_time",
                description="Optional ISO-8601 end timestamp (defaults to now).",
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "entity_ids",
                description=(
                    "Optional subset of configured presence/person/alarm/climate entity IDs. "
                    "When omitted, defaults to configured presence sensors, person.* trackers, "
                    "and alarm panel; pass space climate.* entity IDs explicitly to inspect "
                    "thermostat/preset overrides."
                ),
            ): [_NON_EMPTY_STRING],
            probatio.Optional(
                "max_events",
                default=DEFAULT_MAX_HISTORY_EVENTS,
                description=f"Max deduplicated transitions across queried entities (1-{MAX_HISTORY_EVENTS_CAP}).",
            ): probatio.All(int, probatio.Range(min=1, max=MAX_HISTORY_EVENTS_CAP)),
            probatio.Optional(
                "include_journal_days",
                default=0,
                description="Optional number of recent Butler journal days to include under recent_journal (0-7).",
            ): probatio.All(int, probatio.Range(min=0, max=7)),
            probatio.Optional(
                "include_journal_details",
                default=False,
                description=(
                    "When true (with include_journal_days > 0), include full before_blocks "
                    "and after_blocks on each recent_journal entry (default false)."
                ),
            ): bool,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        result = await async_get_presence_history(
            hass,
            coord,
            start_time=args["start_time"],
            end_time=args.get("end_time"),
            entity_ids=args.get("entity_ids"),
            max_events=args["max_events"],
            include_journal_days=args["include_journal_days"],
            include_journal_details=bool(args["include_journal_details"]),
        )
        return self._result(result)


class GetSpaceSchedulesTool(_ButlerToolBase):
    """Read 7-day native baseline and Butler schedules for configured spaces."""

    name = "hvac_butler__get_space_schedules"
    title = "Get HVAC Butler space schedules"
    description = (
        "Read 7-day native Home Assistant schedule blocks (occupied, unoccupied, "
        "and read-only Butler schedules) for configured HVAC Butler spaces, with "
        "editability and lock metadata."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "space_id",
                description="Optional space_id to filter to a single configured space.",
            ): _NON_EMPTY_STRING,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        return self._result(
            await async_get_space_schedules(hass, coord, space_id=args.get("space_id"))
        )


class UpdateSpaceScheduleTool(_ButlerToolBase):
    """Update an editable 7-day native baseline schedule bound to an HVAC Butler space."""

    name = "hvac_butler__update_space_schedule"
    title = "Update HVAC Butler baseline space schedule"
    description = (
        "Update one or more weekday block lists on an editable native Home Assistant "
        "occupied or unoccupied baseline schedule bound to an HVAC Butler space. "
        "Untouched weekdays are preserved automatically. Enforces Butler guardrails "
        "and min_deadband; refuses writes to Butler-owned, YAML, foreign, or locked schedules."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id",
                description="Target native baseline schedule entity_id (e.g. 'schedule.living_room_occupied').",
            ): _NON_EMPTY_STRING,
            probatio.Required(
                "days",
                description=(
                    "Weekday updates ('monday'..'sunday'); include only weekdays you are "
                    "changing—omitted weekdays are preserved."
                ),
            ): _SCHEDULE_DAYS_SCHEMA,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        return self._result(
            await async_update_space_schedule(
                hass, coord, entity_id=args["entity_id"], days=args["days"]
            )
        )


class UpdateAlmanacTool(_ButlerToolBase):
    """Atomically upsert or delete one or more named plain-Markdown entries in the House Almanac."""

    name = "hvac_butler__update_almanac"
    title = "Update HVAC Butler House Almanac"
    description = (
        "Atomically apply one or more 'upsert' or 'delete' actions on named "
        "plain-Markdown entries in the co-managed House Almanac. Soft starter slugs "
        "include 'layout', 'household', 'equipment', 'sensors', 'seasonal_guidance', "
        "'calibration_log', 'schedule_rationale', and 'blind_spots'."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "actions",
                description="Ordered list of upsert/delete actions to apply atomically to the House Almanac.",
            ): [_ALMANAC_ACTION_SCHEMA],
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        if not args["actions"]:
            return self._error("'actions' must be a non-empty list.")
        try:
            counts, affected = await coord.almanac_store.async_apply_actions(
                args["actions"],
                updated_by=AlmanacActor.MCP,
                strict=True,
            )
        except ValueError as val_err:
            return self._error(str(val_err))
        coord.notify_state_changed()
        return ToolResult(
            data={
                "counts": counts,
                "affected": [e.to_dict() for e in affected],
                "total_entries": len(coord.almanac_store.entries),
            }
        )


class UpdateNotebookTool(_ButlerToolBase):
    """Add, update, or delete distilled tactical entries in Butler's Notebook."""

    name = "hvac_butler__update_notebook"
    title = "Update HVAC Butler Notebook"
    description = (
        "Add, update, or delete concise, tactical active-season rules or playbooks "
        "in Butler's Notebook (injected into Nightly & Intraday prompts). Keep "
        "bulky structural/historical rationale in the House Almanac instead. "
        "When writing notes or playbooks that instruct Butler to emit `hvac_fusion` "
        "`room_overrides` with a named `override_id`, always use the `'butler:<slug>'` "
        "prefix (e.g. `'butler:cold_day_2f_warmup'`; Butler rejects unprefixed IDs)."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "actions",
                description="Ordered list of add/update/delete actions to apply to Butler's Notebook.",
            ): [_NOTEBOOK_ACTION_SCHEMA],
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        valid_space_ids = set(coord._get_spaces_by_id().keys())
        counts, affected = await coord.notebook_store.async_apply_actions(
            args["actions"], valid_space_ids=valid_space_ids
        )
        coord.notify_state_changed()
        return ToolResult(
            data={
                "counts": counts,
                "affected": [n.to_prompt_dict() for n in affected],
                "total_notes": len(coord.notebook_store.notes),
            }
        )


class UpdateAdvisorCheckinsTool(_ButlerToolBase):
    """Atomically schedule, update, or complete/delete Advisor check-in reminders."""

    name = "hvac_butler__update_advisor_checkins"
    title = "Manage HVAC Butler Advisor check-in reminders"
    description = (
        "Atomically apply one or more 'upsert' or 'delete' actions on Advisor "
        "review/tune-up reminders (e.g. seasonal climate-transition tune-ups or "
        "initial post-setup check-ins) on calendar.hvac_butler_notes. These "
        "reminders are ignored by HVAC planners—do not use this tool for household "
        "occupancy, guest, or travel events. Completing/deleting a due check-in "
        "also dismisses its Home Assistant persistent notification."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "actions",
                description="Ordered list of upsert/delete actions to apply atomically to Advisor check-ins.",
            ): [_CHECKIN_ACTION_SCHEMA],
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        coord, err = self._require_coordinator(hass)
        if err is not None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        try:
            (
                counts,
                affected,
            ) = await coord.calendar_store.async_apply_advisor_checkin_actions(
                args["actions"]
            )
        except ValueError as val_err:
            return self._error(str(val_err))
        await coord.async_sync_advisor_checkin_notification()
        coord.notify_state_changed()
        return ToolResult(
            data={
                "counts": counts,
                "affected": affected,
                "total_checkins": len(coord.calendar_store.get_advisor_checkins()),
            }
        )


class UpdateWeatherHierarchyTool(_ButlerToolBase):
    """Update HVAC Butler's primary and fallback weather.* entities."""

    name = "hvac_butler__update_weather_hierarchy"
    title = "Update HVAC Butler weather hierarchy"
    description = (
        "Update HVAC Butler's primary weather_entity and/or ordered "
        "weather_fallback_entities list (validates existing weather.* entities "
        "and reloads HVAC Butler)."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "weather_entity",
                description="Primary weather.* entity_id (or empty string to clear).",
            ): str,
            probatio.Optional(
                "weather_fallback_entities",
                description=(
                    "Complete replacement ordered list of fallback weather.* entity IDs "
                    "(omit to leave unchanged; include all entries you intend to keep, or [] to clear)."
                ),
            ): [str],
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        entry, err = self._require_entry(hass)
        if err is not None or entry is None:
            return err or self._error("No HVAC Butler config entry found.")
        return self._result(
            await async_update_weather_hierarchy(
                hass,
                entry,
                weather_entity=args.get("weather_entity"),
                weather_fallback_entities=args.get("weather_fallback_entities"),
            )
        )


class UpdateSpaceConfigTool(_ButlerToolBase):
    """Update curated presence sensors, default_mode, or baseline schedules on an existing space."""

    name = "hvac_butler__update_space_config"
    title = "Update HVAC Butler space configuration"
    description = (
        "Update presence_sensors, default_mode ('occupied'|'unoccupied'), "
        "occupied_schedule, or unoccupied_schedule on an existing configured space "
        "and reload HVAC Butler. Adding/deleting spaces or changing climate_entity is GUI-only."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "space_id",
                description="Canonical space_id from hvac_butler__get_snapshot.",
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "presence_sensors",
                description=(
                    "Complete replacement list of presence, occupancy, motion, or activity entity IDs "
                    "(e.g. binary_sensor.*, light.*, media_player.*, switch.*); omit to leave unchanged, "
                    "or include all existing sensors you intend to keep."
                ),
            ): [str],
            probatio.Optional(
                "default_mode",
                description="'occupied' or 'unoccupied'.",
            ): probatio.In([m.value for m in SpaceDefaultMode]),
            probatio.Optional(
                "occupied_schedule",
                description="Native schedule.* entity_id for occupied baseline.",
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "unoccupied_schedule",
                description="Native schedule.* entity_id for unoccupied baseline (or '' to clear).",
            ): str,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        entry, coord, err = self._require_entry_and_coordinator(hass)
        if err is not None or entry is None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        return self._result(
            await async_update_space_config(
                hass,
                entry,
                coord,
                space_id=args["space_id"],
                presence_sensors=args.get("presence_sensors"),
                default_mode=args.get("default_mode"),
                occupied_schedule=args.get("occupied_schedule"),
                unoccupied_schedule=args.get("unoccupied_schedule"),
            )
        )


class ExportConfigBackupTool(_ButlerToolBase):
    """Export a version-stamped JSON backup of HVAC Butler options, Notebook & Almanac."""

    name = "hvac_butler__export_config_backup"
    title = "Export HVAC Butler config backup"
    description = (
        "Export a version-stamped JSON backup covering HVAC Butler options, "
        "Notebook entries, and House Almanac entries before making session edits."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        entry, coord, err = self._require_entry_and_coordinator(hass)
        if err is not None or entry is None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        return ToolResult(data=await async_export_config_backup(hass, entry, coord))


class RestoreConfigBackupTool(_ButlerToolBase):
    """Restore a version-matched backup while strictly preserving GUI-only safety fields."""

    name = "hvac_butler__restore_config_backup"
    title = "Restore HVAC Butler config backup"
    description = (
        "Restore an HVAC Butler backup exported by hvac_butler__export_config_backup. "
        "Strictly refuses version mismatches and preserves current GUI-only fields "
        "(ai_task_entity, hard temperature safety bounds, and space climate_entity membership)."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "backup",
                description="Backup JSON object previously returned by hvac_butler__export_config_backup.",
            ): dict,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: LLMContext
    ) -> ToolResult:
        entry, coord, err = self._require_entry_and_coordinator(hass)
        if err is not None or entry is None or coord is None:
            return err or self._error("HVAC Butler is not currently loaded.")
        return self._result(
            await async_restore_config_backup(hass, entry, coord, args["backup"])
        )


_ADMIN_TOOLS: tuple[Tool, ...] = (
    GetAdvisorGuideTool(),
    GetUiStructureTool(),
    GetSnapshotTool(),
    GetPresenceHistoryTool(),
    GetSpaceSchedulesTool(),
    UpdateSpaceScheduleTool(),
    UpdateAlmanacTool(),
    UpdateNotebookTool(),
    UpdateAdvisorCheckinsTool(),
    UpdateWeatherHierarchyTool(),
    UpdateSpaceConfigTool(),
    ExportConfigBackupTool(),
    RestoreConfigBackupTool(),
)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Expose HVAC Butler admin MCP tools strictly on LLM_API_HOME_ASSISTANT."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None
    return LLMTools(
        prompt=_ADVISOR_PROMPT,
        tools=list(_ADMIN_TOOLS),
    )
