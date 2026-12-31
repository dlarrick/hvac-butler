"""I/O helpers backing HVAC Butler's admin MCP tools (`LLM_API_HOME_ASSISTANT`).

Enforces strict safety boundaries:
- Read-only snapshot, scoped presence history, guarded baseline schedule R/W
- Bounded updates for weather failover hierarchy and existing space configs
- Version-gated config/Notebook/Almanac backup & restore that preserves strictly
  GUI-only fields (`ai_task_entity`, hard temperature safety bounds, space climate
  entity membership)
"""

from __future__ import annotations

import copy
import logging
import re
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from typing import Any

from homeassistant.components.climate import HVACMode
from homeassistant.components.person import DOMAIN as PERSON_DOMAIN
from homeassistant.components.schedule.const import (
    CONF_DATA,
    CONF_FROM,
    CONF_TO,
)
from homeassistant.components.schedule.const import (
    DOMAIN as SCHEDULE_DOMAIN,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ICON, CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .advisor_store import async_get_installed_butler_version_str
from .butler_llm_api import entity_exists
from .const import (
    CONF_AI_TASK_ENTITY,
    CONF_ALARM_ENTITY,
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
    CONFIG_BACKUP_SCHEMA_VERSION,
    DAYS_OF_WEEK,
    DOMAIN,
    MODE_OCCUPIED,
    MODE_UNOCCUPIED,
    VALID_HVAC_MODES,
    ChatRole,
    PresenceHistoryRole,
    ScheduleOrigin,
    ScheduleRole,
    SpaceDefaultMode,
    is_hvac_fusion_installed,
)
from .coordinator import HvacButlerCoordinator, derive_space_id_and_name
from .guardrails import GuardrailConfig
from .schedule_store import (
    BUTLER_SCHEDULE_ICON,
    get_schedule_storage_collection,
    resolve_storage_id,
)
from .store_utils import as_utc, parse_finite_float, parse_utc_timestamp

_LOGGER = logging.getLogger(__name__)

MAX_HISTORY_WINDOW_DAYS = 14
DEFAULT_MAX_HISTORY_EVENTS = 300
MAX_HISTORY_EVENTS_CAP = 1000
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\Z")
_MIN_SETPOINT_F = 45.0
_MAX_SETPOINT_F = 90.0
_KNOWN_HVAC_DATA_KEYS: frozenset[str] = frozenset(
    {
        "hvac_mode",
        "heat_to",
        "cool_to",
        "temperature",
        "target_temp_low",
        "target_temp_high",
    }
)
_GUI_ONLY_GLOBAL_KEYS: tuple[str, ...] = (
    CONF_AI_TASK_ENTITY,
    CONF_MIN_HEAT_TEMP,
    CONF_MAX_HEAT_TEMP,
    CONF_MIN_COOL_TEMP,
    CONF_MAX_COOL_TEMP,
    CONF_MAX_AI_DELTA_F,
)
_LEGACY_GLOBAL_OPTION_KEYS: tuple[str, ...] = ("house_notes",)
_LEGACY_SPACE_OPTION_KEYS: tuple[str, ...] = ("space_notes",)


def _strip_legacy_option_keys(opts: dict[str, Any]) -> dict[str, Any]:
    """Remove obsolete pre-Notebook option keys (`house_notes`, `spaces[*].space_notes`)."""
    for key in _LEGACY_GLOBAL_OPTION_KEYS:
        opts.pop(key, None)
    spaces = opts.get(CONF_SPACES)
    if isinstance(spaces, list):
        for sc in spaces:
            if isinstance(sc, dict):
                for s_key in _LEGACY_SPACE_OPTION_KEYS:
                    sc.pop(s_key, None)
    return opts


def _format_journal_entry_for_mcp(
    item: dict[str, Any], *, include_details: bool = False
) -> dict[str, Any]:
    """Format a journal entry for MCP (always strips `raw_response`; omits block diffs unless requested)."""
    out = {k: v for k, v in item.items() if k != "raw_response"}
    if not include_details and isinstance(out.get("spaces"), dict):
        compact_spaces: dict[str, Any] = {}
        for sid, sdata in out["spaces"].items():
            if isinstance(sdata, dict):
                compact_spaces[sid] = {
                    sk: sv
                    for sk, sv in sdata.items()
                    if sk not in ("before_blocks", "after_blocks")
                }
            else:
                compact_spaces[sid] = sdata
        out["spaces"] = compact_spaces
    return out


def _format_briefing_for_mcp(
    item: dict[str, Any], *, include_transcripts: bool = False
) -> dict[str, Any]:
    """Format a Call Butler briefing record for MCP (metadata summary unless transcripts requested)."""
    if include_transcripts:
        return dict(item)
    raw_messages = item.get("messages")
    messages = raw_messages if isinstance(raw_messages, list) else []
    last_user: str | None = None
    last_assistant: str | None = None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        clipped = content if len(content) <= 240 else f"{content[:237]}..."
        if role == ChatRole.USER.value:
            last_user = clipped
        elif role == ChatRole.ASSISTANT.value:
            last_assistant = clipped
    out = {k: v for k, v in item.items() if k != "messages"}
    out["message_count"] = len(messages)
    if last_user is not None:
        out["last_user_message"] = last_user
    if last_assistant is not None:
        out["last_assistant_reply"] = last_assistant
    return out


def get_active_config_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Return the active HVAC Butler ConfigEntry, if configured."""
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


def get_coordinator(hass: HomeAssistant) -> HvacButlerCoordinator | None:
    """Return the loaded HvacButlerCoordinator instance, if any."""
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    for val in domain_data.values():
        if isinstance(val, HvacButlerCoordinator):
            return val
    return None


def _merged_entry_options(entry: ConfigEntry) -> dict[str, Any]:
    """Return deep copy of effective config (`entry.data` overlaid by `entry.options`)."""
    merged = copy.deepcopy(dict(entry.data))
    merged.update(copy.deepcopy(dict(entry.options)))
    return _strip_legacy_option_keys(merged)


async def async_build_butler_snapshot(
    hass: HomeAssistant,
    coordinator: HvacButlerCoordinator,
    *,
    include_journal_details: bool = False,
    include_briefing_transcripts: bool = False,
) -> dict[str, Any]:
    """Build a single comprehensive read-only snapshot for Tier-4 MCP sessions."""
    now_local = dt_util.now()
    now_utc = datetime.now(UTC)
    version = await async_get_installed_butler_version_str(hass)
    has_fusion = is_hvac_fusion_installed(hass)

    spaces_summary = coordinator.get_spaces_summary()
    spaces_by_id = coordinator._get_spaces_by_id()
    spaces_out: list[dict[str, Any]] = []
    for sp in spaces_summary:
        sid = sp["space_id"]
        s_conf = spaces_by_id.get(sid) or {}
        watch = coordinator.watch_manager.get_space_watch(sid)
        certainty = coordinator.watch_manager.get_space_certainty(sid, now_utc=now_utc)
        spaces_out.append(
            {
                **sp,
                "occupied_schedule": s_conf.get(CONF_OCCUPIED_SCHEDULE) or None,
                "unoccupied_schedule": s_conf.get(CONF_UNOCCUPIED_SCHEDULE) or None,
                "presence_sensors": list(s_conf.get(CONF_PRESENCE_SENSORS) or []),
                "certainty": certainty.to_dict(),
                "watch": watch.to_dict() if watch is not None else None,
                "previous_watch_warnings": list(
                    coordinator.watch_manager.get_previous_watch_warnings(sid)
                ),
            }
        )

    upcoming_hvac = [
        ev.to_prompt_dict()
        for ev in coordinator.calendar_store.get_upcoming_events(now_local, days=31)
    ]
    due_uids = {
        ev.uid for ev in coordinator.calendar_store.get_due_advisor_checkins(now_utc)
    }
    advisor_checkins = [
        {**ev.to_checkin_dict(), "due": ev.uid in due_uids}
        for ev in coordinator.calendar_store.get_advisor_checkins()
    ]
    recent_journal = [
        _format_journal_entry_for_mcp(item, include_details=include_journal_details)
        for item in coordinator.journal.get_entries(limit=15)
    ]
    recent_briefings = [
        _format_briefing_for_mcp(item, include_transcripts=include_briefing_transcripts)
        for item in coordinator.journal.get_briefings(limit=10)
    ]

    return {
        "integration": DOMAIN,
        "version": version,
        "timestamp_utc": now_utc.isoformat(),
        "hvac_fusion_installed": has_fusion,
        "status": coordinator.status,
        "last_nightly_run": coordinator.last_nightly_run,
        "last_intraday_run": coordinator.last_intraday_run,
        "last_error": coordinator.last_error,
        "weather_status": coordinator.get_weather_status(),
        "ai_outage": coordinator.get_ai_outage_status(),
        "health_issues": coordinator.get_health_status(),
        "config": {
            "weather_entity": coordinator.config.get(CONF_WEATHER_ENTITY) or "",
            "weather_fallback_entities": list(
                coordinator.config.get(CONF_WEATHER_FALLBACK_ENTITIES) or []
            ),
            "alarm_entity": coordinator.config.get(CONF_ALARM_ENTITY) or "",
            "calendars": coordinator.configured_calendars,
            "guardrails": coordinator.guardrails.to_dict(),
            "spaces": spaces_out,
        },
        "notebook": [n.to_prompt_dict() for n in coordinator.notebook_store.notes],
        "almanac": {
            "count": len(coordinator.almanac_store.entries),
            "index": coordinator.almanac_store.get_index(),
            "entries": [e.to_dict() for e in coordinator.almanac_store.entries],
        },
        "calendar_events": upcoming_hvac,
        "advisor_checkins": advisor_checkins,
        "pending_calendar_questions": coordinator.get_pending_questions_payload(),
        "recent_journal": recent_journal,
        "recent_briefings": recent_briefings,
        "telemetry": coordinator.telemetry.get_dual_window_summary(),
    }


def get_scoped_presence_entities(
    hass: HomeAssistant, coordinator: HvacButlerCoordinator
) -> dict[str, PresenceHistoryRole]:
    """Return allowed entity_ids -> PresenceHistoryRole strictly scoped to Butler config + person.*."""
    scoped: dict[str, PresenceHistoryRole] = {}
    alarm_eid = str(coordinator.config.get(CONF_ALARM_ENTITY) or "").strip()
    if alarm_eid:
        scoped[alarm_eid] = PresenceHistoryRole.ALARM
    for person_eid in sorted(hass.states.async_entity_ids(PERSON_DOMAIN)):
        if person_eid:
            scoped.setdefault(person_eid, PresenceHistoryRole.PERSON)
    for s_conf in coordinator.spaces:
        if not isinstance(s_conf, dict):
            continue
        climate_eid = str(s_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
        if climate_eid:
            scoped.setdefault(climate_eid, PresenceHistoryRole.CLIMATE)
        for sensor_eid in s_conf.get(CONF_PRESENCE_SENSORS) or []:
            clean = str(sensor_eid or "").strip()
            if clean:
                scoped.setdefault(clean, PresenceHistoryRole.PRESENCE_SENSOR)
    return scoped


def _compact_presence_row(entity_id: str, state_obj: Any) -> dict[str, Any]:
    if isinstance(state_obj, dict):
        raw_state = state_obj.get("state")
        raw_attrs = state_obj.get("attributes") or {}
        raw_ts = state_obj.get("last_updated") or state_obj.get("last_changed")
    else:
        raw_state = getattr(state_obj, "state", None)
        raw_attrs = getattr(state_obj, "attributes", None) or {}
        raw_ts = getattr(state_obj, "last_updated", None) or getattr(
            state_obj, "last_changed", None
        )

    if isinstance(raw_ts, datetime):
        ts_str = as_utc(raw_ts).isoformat()
    else:
        ts_str = str(raw_ts) if raw_ts is not None else ""

    row: dict[str, Any] = {"ts": ts_str, "state": raw_state}
    if entity_id.startswith(f"{Platform.CLIMATE}.") and isinstance(raw_attrs, dict):
        attrs = {
            k: raw_attrs[k]
            for k in (
                "preset_mode",
                "current_temperature",
                "current_boost",
                "hvac_action",
            )
            if k in raw_attrs and raw_attrs[k] is not None
        }
        if attrs:
            row["attributes"] = attrs
    return row


async def async_get_presence_history(
    hass: HomeAssistant,
    coordinator: HvacButlerCoordinator,
    start_time: str,
    end_time: str | None = None,
    entity_ids: list[str] | None = None,
    max_events: int = DEFAULT_MAX_HISTORY_EVENTS,
    include_journal_days: int = 0,
    include_journal_details: bool = False,
) -> dict[str, Any]:
    """Query Recorder state transitions strictly for Butler presence/person/alarm/climate entities."""
    try:
        start_dt = parse_utc_timestamp(start_time, "start_time")
        end_dt = (
            parse_utc_timestamp(end_time, "end_time")
            if end_time is not None and str(end_time).strip()
            else datetime.now(UTC)
        )
    except ValueError as err:
        return {"error": str(err)}

    if start_dt >= end_dt:
        return {"error": "'start_time' must be strictly before 'end_time'."}
    if (end_dt - start_dt) > timedelta(days=MAX_HISTORY_WINDOW_DAYS):
        return {
            "error": (
                f"History window cannot exceed {MAX_HISTORY_WINDOW_DAYS} days "
                "(query in smaller chunks)."
            )
        }
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        return {"error": "'max_events' must be an integer."}
    clamped_max = max(1, min(MAX_HISTORY_EVENTS_CAP, max_events))

    scoped_map = get_scoped_presence_entities(hass, coordinator)
    if not scoped_map:
        return {
            "error": "No presence, person, alarm, or space climate entities are configured."
        }

    if entity_ids is not None:
        if not isinstance(entity_ids, list) or not entity_ids:
            return {"error": "'entity_ids' must be a non-empty list of entity IDs."}
        cleaned = [str(e).strip() for e in entity_ids if str(e).strip()]
        if not cleaned:
            return {"error": "'entity_ids' must be a non-empty list of entity IDs."}
        disallowed = [e for e in cleaned if e not in scoped_map]
        if disallowed:
            return {
                "error": (
                    "Requested entity_ids outside HVAC Butler scope: "
                    f"{', '.join(disallowed)}."
                ),
                "allowed_entities": {
                    eid: role.value for eid, role in sorted(scoped_map.items())
                },
            }
        target_entities = list(dict.fromkeys(cleaned))
    else:
        default_roles = {
            PresenceHistoryRole.PRESENCE_SENSOR,
            PresenceHistoryRole.PERSON,
            PresenceHistoryRole.ALARM,
        }
        target_entities = sorted(
            eid for eid, role in scoped_map.items() if role in default_roles
        )
        if not target_entities:
            target_entities = sorted(scoped_map.keys())

    try:
        from homeassistant.components.recorder import get_instance, history

        recorder_instance = get_instance(hass)
    except Exception as err:  # noqa: BLE001 - recorder may not be loaded
        return {"error": f"Home Assistant Recorder is unavailable: {err}"}

    try:
        raw_history = (
            await recorder_instance.async_add_executor_job(
                history.get_significant_states,
                hass,
                start_dt,
                end_dt,
                target_entities,
                None,
                True,
                False,
                False,
                False,
            )
            or {}
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Recorder presence history query failed: %s", err)
        return {"error": f"Recorder query failed: {err}"}

    # Deduplicate per entity and enforce global max_events cap with fair baseline reservation
    per_entity_rows: dict[str, list[dict[str, Any]]] = {}
    for eid in target_entities:
        states = raw_history.get(eid) or []
        rows: list[dict[str, Any]] = []
        prev_sig: tuple[Any, Any] | None = None
        for st in states:
            row = _compact_presence_row(eid, st)
            sig = (row.get("state"), row.get("attributes"))
            if sig == prev_sig:
                continue
            prev_sig = sig
            rows.append(row)
        rows.sort(key=lambda r: r.get("ts") or "")
        per_entity_rows[eid] = rows

    non_empty_eids = [eid for eid in target_entities if per_entity_rows[eid]]
    reserved_slots = (
        max(1, clamped_max // len(non_empty_eids)) if non_empty_eids else clamped_max
    )
    remaining_budget = clamped_max
    entities_out: dict[str, Any] = {}
    total_events = 0
    truncated = False

    # Pass 1: fair baseline per non-empty entity; Pass 2: distribute leftover budget
    allocated: dict[str, int] = {eid: 0 for eid in target_entities}
    for eid in non_empty_eids:
        take = min(len(per_entity_rows[eid]), reserved_slots, remaining_budget)
        allocated[eid] = take
        remaining_budget -= take
    if remaining_budget > 0:
        for eid in non_empty_eids:
            extra_avail = len(per_entity_rows[eid]) - allocated[eid]
            if extra_avail <= 0:
                continue
            add = min(extra_avail, remaining_budget)
            allocated[eid] += add
            remaining_budget -= add
            if remaining_budget <= 0:
                break

    for eid in target_entities:
        rows = per_entity_rows[eid]
        limit = allocated[eid]
        if len(rows) > limit:
            rows = rows[:limit]
            truncated = True
        total_events += len(rows)
        entities_out[eid] = {
            "role": scoped_map[eid].value,
            "event_count": len(rows),
            "events": rows,
        }

    result: dict[str, Any] = {
        "start_time_utc": start_dt.isoformat(),
        "end_time_utc": end_dt.isoformat(),
        "total_events": total_events,
        "truncated": truncated,
        "entities": entities_out,
    }
    if isinstance(include_journal_days, int) and include_journal_days > 0:
        clamped_days = min(7, include_journal_days)
        result["recent_journal"] = [
            _format_journal_entry_for_mcp(item, include_details=include_journal_details)
            for item in coordinator.journal.get_entries(days=clamped_days, limit=100)
        ]
    return result


# ---------------------------------------------------------------------------
# Guarded 7-day native schedule.* read/write (standalone-safe parity)
# ---------------------------------------------------------------------------


def _format_time_value(raw: Any, *, is_end: bool = False) -> str:
    if isinstance(raw, dt_time):
        if is_end and raw.hour == 23 and raw.minute == 59 and raw.second == 59:
            return "24:00:00"
        return raw.strftime("%H:%M:%S")
    text = str(raw)
    if is_end and text.startswith("23:59:59"):
        return "24:00:00"
    return text


def _parse_time_to_seconds(raw: Any, *, field: str) -> tuple[int, str]:
    if isinstance(raw, dt_time):
        secs = raw.hour * 3600 + raw.minute * 60 + raw.second
        return secs, raw.strftime("%H:%M:%S")
    if not isinstance(raw, str):
        raise ValueError(f"'{field}' must be a time string (HH:MM or HH:MM:SS).")  # noqa: TRY004
    match = _TIME_RE.match(raw.strip())
    if not match:
        raise ValueError(f"'{field}' value {raw!r} is not valid HH:MM or HH:MM:SS.")
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3) or 0)
    if hour == 24 and minute == 0 and second == 0:
        return 86400, "24:00:00"
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"'{field}' time {raw!r} is out of range.")
    return hour * 3600 + minute * 60 + second, f"{hour:02d}:{minute:02d}:{second:02d}"


def _parse_setpoint(
    raw: Any,
    field: str,
    *,
    min_temp: float = _MIN_SETPOINT_F,
    max_temp: float = _MAX_SETPOINT_F,
) -> float:
    val = parse_finite_float(raw)
    if val is None:
        raise ValueError(f"'{field}' must be a finite number: {raw!r}")
    if not (min_temp <= val <= max_temp):
        raise ValueError(
            f"'{field}' ({val}) must be between {min_temp} and {max_temp}°F."
        )
    return round(val, 1)


def _normalize_raw_blocks(raw_week: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for day in DAYS_OF_WEEK:
        blocks: list[dict[str, Any]] = []
        for item in raw_week.get(day) or []:
            if not isinstance(item, dict):
                continue
            blk: dict[str, Any] = {
                CONF_FROM: _format_time_value(item.get(CONF_FROM, ""), is_end=False),
                CONF_TO: _format_time_value(item.get(CONF_TO, ""), is_end=True),
            }
            if CONF_DATA in item and item[CONF_DATA] is not None:
                blk[CONF_DATA] = item[CONF_DATA]
            blocks.append(blk)
        out[day] = blocks
    return out


def is_foreign_schedule(days_blocks: dict[str, list[dict[str, Any]]]) -> bool:
    """Return True if a non-empty schedule carries non-HVAC payloads (blank 0-block = False)."""
    for day in DAYS_OF_WEEK:
        for blk in days_blocks.get(day) or []:
            data = blk.get(CONF_DATA)
            if not isinstance(data, dict):
                return True
            if not any(k in data for k in _KNOWN_HVAC_DATA_KEYS):
                return True
            raw_mode = data.get("hvac_mode")
            if (
                raw_mode is not None
                and str(raw_mode).strip().lower() not in VALID_HVAC_MODES
            ):
                return True
    return False


async def _async_read_raw_schedule_days(
    hass: HomeAssistant,
    entity_id: str,
    storage_item: dict[str, Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    if hass.services.has_service(SCHEDULE_DOMAIN, "get_schedule"):
        try:
            response = await hass.services.async_call(
                SCHEDULE_DOMAIN,
                "get_schedule",
                {"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )
            if isinstance(response, dict):
                if entity_id in response and isinstance(response[entity_id], dict):
                    return _normalize_raw_blocks(response[entity_id])
                if any(day in response for day in DAYS_OF_WEEK):
                    return _normalize_raw_blocks(response)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("schedule.get_schedule failed for %s: %s", entity_id, err)
    if isinstance(storage_item, dict):
        return _normalize_raw_blocks(storage_item)
    return {day: [] for day in DAYS_OF_WEEK}


def _collect_butler_schedule_bindings(
    hass: HomeAssistant, coordinator: HvacButlerCoordinator
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """Collect configured space schedule bindings plus Butler-owned & editable sets."""
    spaces_info: list[dict[str, Any]] = []
    butler_owned: set[str] = set()
    baseline_schedules: set[str] = set()

    for s_conf in coordinator.spaces:
        climate_eid = str(s_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
        if not climate_eid:
            continue
        sid, sname = derive_space_id_and_name(hass, climate_eid)
        _t, active_preset, supported_modes, is_locked = coordinator._get_climate_info(
            climate_eid
        )
        occ_eid = str(s_conf.get(CONF_OCCUPIED_SCHEDULE) or "").strip()
        unocc_eid = str(s_conf.get(CONF_UNOCCUPIED_SCHEDULE) or "").strip()
        butler_eid = str(coordinator.butler_schedules.get(sid) or "").strip()
        if occ_eid:
            baseline_schedules.add(occ_eid)
        if unocc_eid:
            baseline_schedules.add(unocc_eid)
        if butler_eid:
            butler_owned.add(butler_eid)
        spaces_info.append(
            {
                "space_id": sid,
                "name": sname,
                "climate_entity": climate_eid,
                "active_preset": active_preset,
                "supported_hvac_modes": list(supported_modes or []),
                "locked_for_editing": is_locked,
                "bindings": [
                    (role, eid)
                    for role, eid in (
                        (ScheduleRole.OCCUPIED.value, occ_eid),
                        (ScheduleRole.UNOCCUPIED.value, unocc_eid),
                        (ScheduleRole.BUTLER.value, butler_eid),
                    )
                    if eid
                ],
            }
        )
    return spaces_info, butler_owned, baseline_schedules


async def async_get_space_schedules(
    hass: HomeAssistant,
    coordinator: HvacButlerCoordinator,
    space_id: str | None = None,
) -> dict[str, Any]:
    """Read 7-day native schedules for configured Butler spaces."""
    spaces_info, butler_owned, _baseline = _collect_butler_schedule_bindings(
        hass, coordinator
    )
    if space_id is not None:
        spaces_info = [s for s in spaces_info if s["space_id"] == space_id]
        if not spaces_info:
            return {"error": f"Unknown space_id '{space_id}'."}

    collection = get_schedule_storage_collection(hass)
    spaces_out: list[dict[str, Any]] = []
    for sp in spaces_info:
        sched_list: list[dict[str, Any]] = []
        for role, sched_eid in sp["bindings"]:
            storage_id = resolve_storage_id(hass, collection, sched_eid, strict=True)
            storage_item = (
                collection.data.get(storage_id)
                if (collection is not None and storage_id is not None)
                else None
            )
            if storage_id is not None:
                origin = ScheduleOrigin.STORAGE
            elif hass.states.get(sched_eid) is not None:
                origin = ScheduleOrigin.YAML
            else:
                origin = ScheduleOrigin.UNKNOWN
            days = await _async_read_raw_schedule_days(hass, sched_eid, storage_item)
            foreign = is_foreign_schedule(days) or (
                isinstance(storage_item, dict)
                and is_foreign_schedule(_normalize_raw_blocks(storage_item))
            )
            is_butler = role == ScheduleRole.BUTLER.value or sched_eid in butler_owned
            editable = (
                origin == ScheduleOrigin.STORAGE
                and not is_butler
                and not foreign
                and not sp["locked_for_editing"]
            )
            sched_list.append(
                {
                    "role": role,
                    "entity_id": sched_eid,
                    "origin": origin.value,
                    "is_butler_owned": is_butler,
                    "is_yaml": origin == ScheduleOrigin.YAML,
                    "is_foreign": foreign,
                    "locked_for_editing": sp["locked_for_editing"],
                    "editable": editable,
                    "days": days,
                }
            )
        spaces_out.append(
            {
                "space_id": sp["space_id"],
                "name": sp["name"],
                "climate_entity": sp["climate_entity"],
                "active_preset": sp["active_preset"],
                "supported_hvac_modes": sp["supported_hvac_modes"],
                "schedules": sched_list,
            }
        )
    return {"spaces": spaces_out}


def _validate_schedule_days(
    days: dict[str, Any], *, guardrails: GuardrailConfig
) -> dict[str, list[dict[str, Any]]]:
    """Validate 7-day HVAC schedule blocks (non-overlapping, finite, guardrail & deadband safe)."""
    if not isinstance(days, dict):
        raise ValueError("'days' must be a dict mapping weekday names to block lists.")  # noqa: TRY004
    unknown_days = set(days.keys()) - set(DAYS_OF_WEEK)
    if unknown_days:
        raise ValueError(f"Unknown weekday key(s): {sorted(unknown_days)}.")

    min_heat = max(_MIN_SETPOINT_F, guardrails.min_heat_temp)
    max_heat = min(_MAX_SETPOINT_F, guardrails.max_heat_temp)
    min_cool = max(_MIN_SETPOINT_F, guardrails.min_cool_temp)
    max_cool = min(_MAX_SETPOINT_F, guardrails.max_cool_temp)
    min_deadband = guardrails.min_deadband

    validated: dict[str, list[dict[str, Any]]] = {}
    for day in DAYS_OF_WEEK:
        raw_list = days.get(day)
        if raw_list is None:
            continue
        if not isinstance(raw_list, list):
            raise ValueError(f"'{day}' must be a list of blocks.")  # noqa: TRY004
        parsed_day: list[tuple[int, int, dict[str, Any]]] = []
        for idx, blk in enumerate(raw_list):
            if not isinstance(blk, dict):
                raise ValueError(f"'{day}[{idx}]' must be an object.")  # noqa: TRY004
            f_sec, f_str = _parse_time_to_seconds(
                blk.get(CONF_FROM), field=f"{day}[{idx}].from"
            )
            t_sec, t_str = _parse_time_to_seconds(
                blk.get(CONF_TO), field=f"{day}[{idx}].to"
            )
            if f_sec >= t_sec:
                raise ValueError(
                    f"'{day}[{idx}]' must satisfy from < to ({f_str} >= {t_str})."
                )
            data = blk.get(CONF_DATA)
            if not isinstance(data, dict):
                raise ValueError(f"'{day}[{idx}].data' must be an HVAC payload dict.")  # noqa: TRY004
            mode = str(data.get("hvac_mode") or "").strip().lower()
            if mode not in VALID_HVAC_MODES:
                raise ValueError(
                    f"'{day}[{idx}].data.hvac_mode' must be one of {sorted(VALID_HVAC_MODES)}."
                )
            clean_data: dict[str, Any] = {"hvac_mode": mode}
            if mode in (HVACMode.HEAT.value, HVACMode.HEAT_COOL.value) or (
                data.get("heat_to") is not None
            ):
                clean_data["heat_to"] = _parse_setpoint(
                    data.get("heat_to"),
                    f"{day}[{idx}].data.heat_to",
                    min_temp=min_heat,
                    max_temp=max_heat,
                )
            if mode in (HVACMode.COOL.value, HVACMode.HEAT_COOL.value) or (
                data.get("cool_to") is not None
            ):
                clean_data["cool_to"] = _parse_setpoint(
                    data.get("cool_to"),
                    f"{day}[{idx}].data.cool_to",
                    min_temp=min_cool,
                    max_temp=max_cool,
                )
            if "heat_to" in clean_data and "cool_to" in clean_data:
                if clean_data["heat_to"] > clean_data["cool_to"]:
                    raise ValueError(
                        f"'{day}[{idx}]' heat_to ({clean_data['heat_to']}) cannot exceed cool_to ({clean_data['cool_to']})."
                    )
                if (
                    mode == HVACMode.HEAT_COOL.value
                    and clean_data["cool_to"] - clean_data["heat_to"] < min_deadband
                ):
                    raise ValueError(
                        f"'{day}[{idx}]' heat_cool requires at least {min_deadband}°F deadband."
                    )
            parsed_day.append(
                (
                    f_sec,
                    t_sec,
                    {CONF_FROM: f_str, CONF_TO: t_str, CONF_DATA: clean_data},
                )
            )
        parsed_day.sort(key=lambda item: (item[0], item[1]))
        for i in range(1, len(parsed_day)):
            if parsed_day[i][0] < parsed_day[i - 1][1]:
                raise ValueError(
                    f"Overlapping blocks on '{day}' between "
                    f"{parsed_day[i - 1][2]['from']}-{parsed_day[i - 1][2]['to']} and "
                    f"{parsed_day[i][2]['from']}-{parsed_day[i][2]['to']}."
                )
        validated[day] = [item[2] for item in parsed_day]
    return validated


async def async_update_space_schedule(
    hass: HomeAssistant,
    coordinator: HvacButlerCoordinator,
    entity_id: str,
    days: dict[str, Any],
) -> dict[str, Any]:
    """Validate and update a native storage baseline schedule bound to a Butler space."""
    eid = str(entity_id or "").strip()
    if not eid.startswith(f"{SCHEDULE_DOMAIN}."):
        return {"error": f"'{eid}' is not a valid schedule.* entity_id."}

    spaces_info, butler_owned, baseline_schedules = _collect_butler_schedule_bindings(
        hass, coordinator
    )
    if eid in butler_owned:
        return {
            "error": (
                f"Refusing to modify Butler-owned schedule '{eid}'. "
                "Edit the space's occupied or unoccupied baseline schedule instead."
            )
        }
    if eid not in baseline_schedules:
        return {
            "error": (
                f"Schedule '{eid}' is not bound as an occupied or unoccupied baseline "
                "schedule on any configured HVAC Butler space."
            )
        }

    for sp in spaces_info:
        if (
            any(b_eid == eid for _r, b_eid in sp["bindings"])
            and sp["locked_for_editing"]
        ):
            return {
                "error": (
                    f"Space '{sp['space_id']}' is currently locked for manual schedule "
                    "editing (`schedule_editing: true`). Try again once editing finishes."
                )
            }

    collection = get_schedule_storage_collection(hass)
    storage_id = resolve_storage_id(hass, collection, eid, strict=True)
    if collection is None or storage_id is None:
        return {
            "error": (
                f"Schedule '{eid}' could not be resolved to an editable Home Assistant "
                "storage schedule via Entity Registry unique_id (it may be YAML-defined)."
            )
        }

    existing_item = collection.data.get(storage_id) or {}
    if existing_item.get(CONF_ICON) == BUTLER_SCHEDULE_ICON and "butler" in eid.lower():
        return {"error": f"Refusing to modify Butler-owned schedule '{eid}'."}

    storage_days = _normalize_raw_blocks(existing_item)
    existing_days = await _async_read_raw_schedule_days(hass, eid, existing_item)
    if is_foreign_schedule(existing_days) or is_foreign_schedule(storage_days):
        return {
            "error": (
                f"Refusing to modify foreign (non-HVAC payload) schedule '{eid}'."
            )
        }

    try:
        validated_updates = _validate_schedule_days(
            days, guardrails=coordinator.guardrails
        )
    except ValueError as err:
        return {"error": str(err)}
    if not validated_updates:
        return {"error": "'days' must specify at least one weekday to update."}

    # Reject modes unsupported by owning space thermostat(s)
    for sp in spaces_info:
        if not any(b_eid == eid for _r, b_eid in sp["bindings"]):
            continue
        supported = set(sp.get("supported_hvac_modes") or [])
        if not supported:
            continue
        for day_name, blocks in validated_updates.items():
            for blk in blocks:
                blk_mode = (blk.get(CONF_DATA) or {}).get("hvac_mode")
                if blk_mode and blk_mode not in supported:
                    return {
                        "error": (
                            f"Space '{sp['space_id']}' does not support hvac_mode='{blk_mode}' "
                            f"(supported: {sorted(supported)}) on {day_name}."
                        )
                    }

    # Preserve untouched weekdays directly from storage (avoiding dt_time.max rounding)
    merged_days = {
        day: validated_updates.get(day, storage_days.get(day, []))
        for day in DAYS_OF_WEEK
    }
    update_payload: dict[str, Any] = {
        CONF_NAME: existing_item.get(CONF_NAME, eid),
        **merged_days,
    }
    if existing_item.get(CONF_ICON):
        update_payload[CONF_ICON] = existing_item[CONF_ICON]

    try:
        await collection.async_update_item(storage_id, update_payload)
    except Exception as err:  # noqa: BLE001
        return {"error": f"Failed to update schedule '{eid}': {err}"}

    return {
        "updated": True,
        "entity_id": eid,
        "updated_days": sorted(validated_updates.keys()),
        "days": merged_days,
    }


# ---------------------------------------------------------------------------
# Bounded Config Updates & Version-Gated Backup / Restore
# ---------------------------------------------------------------------------


async def async_update_weather_hierarchy(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    weather_entity: str | None = None,
    weather_fallback_entities: list[str] | None = None,
) -> dict[str, Any]:
    """Validate and update primary/fallback weather.* entities on the config entry."""
    if weather_entity is None and weather_fallback_entities is None:
        return {
            "error": "Provide at least one of 'weather_entity' or 'weather_fallback_entities'."
        }

    opts = _merged_entry_options(entry)
    before = {
        CONF_WEATHER_ENTITY: opts.get(CONF_WEATHER_ENTITY, ""),
        CONF_WEATHER_FALLBACK_ENTITIES: list(
            opts.get(CONF_WEATHER_FALLBACK_ENTITIES) or []
        ),
    }

    if weather_entity is not None:
        clean_primary = str(weather_entity).strip()
        if clean_primary:
            if not clean_primary.startswith(f"{Platform.WEATHER}."):
                return {
                    "error": f"weather_entity '{clean_primary}' must be a weather.* entity."
                }
            if not entity_exists(hass, clean_primary):
                return {
                    "error": f"Weather entity '{clean_primary}' does not exist or is disabled."
                }
        opts[CONF_WEATHER_ENTITY] = clean_primary

    if weather_fallback_entities is not None:
        cleaned_fallbacks: list[str] = []
        primary_now = opts.get(CONF_WEATHER_ENTITY, "")
        for raw_fb in weather_fallback_entities:
            fb = str(raw_fb or "").strip()
            if not fb:
                continue
            if not fb.startswith(f"{Platform.WEATHER}."):
                return {"error": f"Fallback entity '{fb}' must be a weather.* entity."}
            if not entity_exists(hass, fb):
                return {
                    "error": f"Weather entity '{fb}' does not exist or is disabled."
                }
            if fb != primary_now and fb not in cleaned_fallbacks:
                cleaned_fallbacks.append(fb)
        opts[CONF_WEATHER_FALLBACK_ENTITIES] = cleaned_fallbacks

    hass.config_entries.async_update_entry(entry, options=opts)
    await hass.config_entries.async_reload(entry.entry_id)

    after = {
        CONF_WEATHER_ENTITY: opts.get(CONF_WEATHER_ENTITY, ""),
        CONF_WEATHER_FALLBACK_ENTITIES: list(
            opts.get(CONF_WEATHER_FALLBACK_ENTITIES) or []
        ),
    }
    return {"updated": True, "before": before, "after": after}


async def async_update_space_config(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: HvacButlerCoordinator,
    *,
    space_id: str,
    presence_sensors: list[str] | None = None,
    default_mode: str | None = None,
    occupied_schedule: str | None = None,
    unoccupied_schedule: str | None = None,
) -> dict[str, Any]:
    """Validate and update bounded settings for an existing configured Butler space."""
    if all(
        v is None
        for v in (
            presence_sensors,
            default_mode,
            occupied_schedule,
            unoccupied_schedule,
        )
    ):
        return {"error": "Provide at least one field to update."}

    opts = _merged_entry_options(entry)
    spaces = list(opts.get(CONF_SPACES) or [])
    target_idx: int | None = None
    for idx, sc in enumerate(spaces):
        if not isinstance(sc, dict):
            continue
        c_eid = str(sc.get(CONF_CLIMATE_ENTITY) or "").strip()
        if c_eid and derive_space_id_and_name(hass, c_eid)[0] == space_id:
            target_idx = idx
            break

    if target_idx is None:
        valid_ids = [
            derive_space_id_and_name(hass, str(sc[CONF_CLIMATE_ENTITY]))[0]
            for sc in spaces
            if isinstance(sc, dict) and sc.get(CONF_CLIMATE_ENTITY)
        ]
        return {
            "error": f"Unknown space_id '{space_id}' (adding spaces is GUI-only).",
            "valid_space_ids": valid_ids,
        }

    target = copy.deepcopy(spaces[target_idx])
    before = {
        CONF_PRESENCE_SENSORS: list(target.get(CONF_PRESENCE_SENSORS) or []),
        CONF_DEFAULT_MODE: target.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
        CONF_OCCUPIED_SCHEDULE: target.get(CONF_OCCUPIED_SCHEDULE, ""),
        CONF_UNOCCUPIED_SCHEDULE: target.get(CONF_UNOCCUPIED_SCHEDULE, ""),
    }

    butler_owned = set(coordinator.butler_schedules.values())

    if presence_sensors is not None:
        cleaned_sensors: list[str] = []
        for raw_s in presence_sensors:
            s_eid = str(raw_s or "").strip()
            if not s_eid:
                continue
            if not entity_exists(hass, s_eid):
                return {
                    "error": f"Presence entity '{s_eid}' does not exist or is disabled."
                }
            if s_eid not in cleaned_sensors:
                cleaned_sensors.append(s_eid)
        target[CONF_PRESENCE_SENSORS] = cleaned_sensors

    if occupied_schedule is not None:
        occ = str(occupied_schedule).strip()
        if not occ.startswith(f"{SCHEDULE_DOMAIN}.") or not entity_exists(hass, occ):
            return {
                "error": f"occupied_schedule '{occ}' must be an existing schedule.* entity."
            }
        if occ in butler_owned:
            return {
                "error": f"Cannot bind Butler-owned schedule '{occ}' as occupied_schedule."
            }
        target[CONF_OCCUPIED_SCHEDULE] = occ

    if unoccupied_schedule is not None:
        unocc = str(unoccupied_schedule).strip()
        if unocc:
            if not unocc.startswith(f"{SCHEDULE_DOMAIN}.") or not entity_exists(
                hass, unocc
            ):
                return {
                    "error": f"unoccupied_schedule '{unocc}' must be an existing schedule.* entity."
                }
            if unocc in butler_owned:
                return {
                    "error": f"Cannot bind Butler-owned schedule '{unocc}' as unoccupied_schedule."
                }
        target[CONF_UNOCCUPIED_SCHEDULE] = unocc

    if default_mode is not None:
        dm = str(default_mode).strip().lower()
        if dm not in {m.value for m in SpaceDefaultMode}:
            return {
                "error": f"default_mode must be '{MODE_OCCUPIED}' or '{MODE_UNOCCUPIED}'."
            }
        target[CONF_DEFAULT_MODE] = dm

    if target.get(CONF_DEFAULT_MODE) == MODE_UNOCCUPIED and not target.get(
        CONF_UNOCCUPIED_SCHEDULE
    ):
        return {
            "error": "An unoccupied_schedule is required when default_mode is 'unoccupied'."
        }

    spaces[target_idx] = target
    opts[CONF_SPACES] = spaces
    hass.config_entries.async_update_entry(entry, options=opts)
    await hass.config_entries.async_reload(entry.entry_id)

    after = {
        CONF_PRESENCE_SENSORS: list(target.get(CONF_PRESENCE_SENSORS) or []),
        CONF_DEFAULT_MODE: target.get(CONF_DEFAULT_MODE, MODE_OCCUPIED),
        CONF_OCCUPIED_SCHEDULE: target.get(CONF_OCCUPIED_SCHEDULE, ""),
        CONF_UNOCCUPIED_SCHEDULE: target.get(CONF_UNOCCUPIED_SCHEDULE, ""),
    }
    return {"updated": True, "space_id": space_id, "before": before, "after": after}


async def async_export_config_backup(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: HvacButlerCoordinator
) -> dict[str, Any]:
    """Export a version-stamped backup envelope covering options, Notebook & Almanac."""
    version = await async_get_installed_butler_version_str(hass)
    return {
        "integration": DOMAIN,
        "schema_version": CONFIG_BACKUP_SCHEMA_VERSION,
        "version": version,
        "exported_at": datetime.now(UTC).isoformat(),
        "options": _merged_entry_options(entry),
        "notebook": [n.to_storage_dict() for n in coordinator.notebook_store.notes],
        "almanac": [e.to_dict() for e in coordinator.almanac_store.entries],
    }


async def async_restore_config_backup(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: HvacButlerCoordinator,
    backup: dict[str, Any],
) -> dict[str, Any]:
    """Restore a version-matched backup while strictly preserving GUI-only safety fields."""
    if not isinstance(backup, dict):
        return {
            "error": "'backup' must be a JSON object produced by export_config_backup."
        }
    if backup.get("integration") != DOMAIN:
        return {"error": f"Backup integration must be '{DOMAIN}'."}
    raw_schema_ver = backup.get("schema_version")
    if raw_schema_ver is not None and raw_schema_ver != CONFIG_BACKUP_SCHEMA_VERSION:
        return {
            "error": (
                f"Unsupported backup schema_version {raw_schema_ver!r} "
                f"(expected {CONFIG_BACKUP_SCHEMA_VERSION})."
            )
        }

    installed_version = await async_get_installed_butler_version_str(hass)
    backup_version = str(backup.get("version") or "").strip()
    if backup_version != installed_version:
        return {
            "error": (
                f"Version mismatch: backup version '{backup_version}' does not match "
                f"installed HVAC Butler version '{installed_version}'."
            )
        }

    backup_opts = backup.get("options")
    backup_notebook = backup.get("notebook")
    backup_almanac = backup.get("almanac")
    if (
        not isinstance(backup_opts, dict)
        or not isinstance(backup_notebook, list)
        or not isinstance(backup_almanac, list)
    ):
        return {
            "error": "Backup must contain dict 'options', list 'notebook', and list 'almanac'."
        }

    # Validate backup_opts container & value types before mutating anything
    for str_key in (CONF_WEATHER_ENTITY, CONF_ALARM_ENTITY):
        if str_key in backup_opts and not isinstance(backup_opts[str_key], str):
            return {"error": f"Backup options.{str_key} must be a string."}
    for list_key in (CONF_WEATHER_FALLBACK_ENTITIES, CONF_CALENDARS):
        if list_key in backup_opts:
            val = backup_opts[list_key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                return {
                    "error": f"Backup options.{list_key} must be a list of strings."
                }
    raw_backup_spaces = backup_opts.get(CONF_SPACES, [])
    if not isinstance(raw_backup_spaces, list):
        return {"error": "Backup options.spaces must be a list."}

    # Build restored options strictly preserving GUI-only globals and space membership
    current_opts = _merged_entry_options(entry)
    restored_opts = copy.deepcopy(current_opts)

    if CONF_WEATHER_ENTITY in backup_opts:
        clean_w = str(backup_opts[CONF_WEATHER_ENTITY]).strip()
        if clean_w and not clean_w.startswith(f"{Platform.WEATHER}."):
            return {
                "error": f"Backup options.weather_entity '{clean_w}' must be a weather.* entity."
            }
        restored_opts[CONF_WEATHER_ENTITY] = clean_w
    if CONF_WEATHER_FALLBACK_ENTITIES in backup_opts:
        cleaned_fbs: list[str] = []
        for raw_fb in backup_opts[CONF_WEATHER_FALLBACK_ENTITIES]:
            fb = raw_fb.strip()
            if not fb:
                continue
            if not fb.startswith(f"{Platform.WEATHER}."):
                return {
                    "error": f"Backup fallback entity '{fb}' must be a weather.* entity."
                }
            if fb not in cleaned_fbs:
                cleaned_fbs.append(fb)
        restored_opts[CONF_WEATHER_FALLBACK_ENTITIES] = cleaned_fbs
    if CONF_ALARM_ENTITY in backup_opts:
        clean_a = str(backup_opts[CONF_ALARM_ENTITY]).strip()
        if clean_a and not clean_a.startswith(f"{Platform.ALARM_CONTROL_PANEL}."):
            return {
                "error": f"Backup options.alarm_entity '{clean_a}' must be an alarm_control_panel.* entity."
            }
        restored_opts[CONF_ALARM_ENTITY] = clean_a
    if CONF_CALENDARS in backup_opts:
        cleaned_cals: list[str] = []
        for raw_cal in backup_opts[CONF_CALENDARS]:
            cal = raw_cal.strip()
            if not cal:
                continue
            if not cal.startswith(f"{Platform.CALENDAR}."):
                return {
                    "error": f"Backup calendar '{cal}' must be a calendar.* entity."
                }
            if cal not in cleaned_cals:
                cleaned_cals.append(cal)
        restored_opts[CONF_CALENDARS] = cleaned_cals

    # Re-apply GUI-only globals explicitly (defense in depth)
    for gui_key in _GUI_ONLY_GLOBAL_KEYS:
        if gui_key in current_opts:
            restored_opts[gui_key] = copy.deepcopy(current_opts[gui_key])

    # Restore MCP-editable fields only on currently configured spaces (preserve climate_entity membership)
    valid_modes = {m.value for m in SpaceDefaultMode}
    butler_owned = set(coordinator.butler_schedules.values())
    backup_spaces_by_climate: dict[str, dict[str, Any]] = {}
    for idx, b_sc in enumerate(raw_backup_spaces):
        if not isinstance(b_sc, dict):
            return {"error": f"Backup options.spaces[{idx}] must be an object."}
        if CONF_PRESENCE_SENSORS in b_sc:
            ps = b_sc[CONF_PRESENCE_SENSORS]
            if not isinstance(ps, list) or not all(isinstance(x, str) for x in ps):
                return {
                    "error": f"Backup options.spaces[{idx}].presence_sensors must be a list of strings."
                }
        if (
            CONF_DEFAULT_MODE in b_sc
            and str(b_sc[CONF_DEFAULT_MODE]) not in valid_modes
        ):
            return {
                "error": f"Backup options.spaces[{idx}].default_mode must be 'occupied' or 'unoccupied'."
            }
        for sk in (CONF_OCCUPIED_SCHEDULE, CONF_UNOCCUPIED_SCHEDULE):
            if sk in b_sc:
                if not isinstance(b_sc[sk], str):
                    return {
                        "error": f"Backup options.spaces[{idx}].{sk} must be a string."
                    }
                s_val = b_sc[sk].strip()
                if s_val:
                    if not s_val.startswith(f"{SCHEDULE_DOMAIN}."):
                        return {
                            "error": f"Backup options.spaces[{idx}].{sk} '{s_val}' must be a schedule.* entity."
                        }
                    if s_val in butler_owned:
                        return {
                            "error": f"Backup options.spaces[{idx}].{sk} cannot bind Butler-owned schedule '{s_val}'."
                        }
        if b_sc.get(CONF_CLIMATE_ENTITY):
            backup_spaces_by_climate[str(b_sc[CONF_CLIMATE_ENTITY])] = b_sc

    restored_spaces: list[dict[str, Any]] = []
    for cur_sc in current_opts.get(CONF_SPACES) or []:
        if not isinstance(cur_sc, dict):
            continue
        merged_sc = copy.deepcopy(cur_sc)
        c_eid = str(cur_sc.get(CONF_CLIMATE_ENTITY) or "")
        b_sc = backup_spaces_by_climate.get(c_eid)
        if b_sc is not None:
            for sp_key in (
                CONF_PRESENCE_SENSORS,
                CONF_DEFAULT_MODE,
                CONF_OCCUPIED_SCHEDULE,
                CONF_UNOCCUPIED_SCHEDULE,
            ):
                if sp_key in b_sc:
                    merged_sc[sp_key] = copy.deepcopy(b_sc[sp_key])
        restored_spaces.append(merged_sc)
    restored_opts[CONF_SPACES] = restored_spaces

    # Pre-validate BOTH Notebook and Almanac atomically before mutating either store
    try:
        coordinator.notebook_store.validate_notes(backup_notebook)
        coordinator.almanac_store.validate_entries(backup_almanac)
    except ValueError as err:
        return {"error": f"Backup payload invalid: {err}"}

    notebook_count = await coordinator.notebook_store.async_replace_all(backup_notebook)
    almanac_count = await coordinator.almanac_store.async_replace_all(backup_almanac)

    hass.config_entries.async_update_entry(entry, options=restored_opts)
    await hass.config_entries.async_reload(entry.entry_id)

    return {
        "restored": True,
        "version": installed_version,
        "notebook_entries_restored": notebook_count,
        "almanac_entries_restored": almanac_count,
        "preserved_gui_only_fields": list(_GUI_ONLY_GLOBAL_KEYS)
        + ["spaces[].climate_entity"],
    }
