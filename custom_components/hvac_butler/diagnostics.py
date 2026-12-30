"""Diagnostics support for HVAC Butler."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import HvacButlerCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for the HVAC Butler config entry."""
    domain_data = hass.data.get(DOMAIN)
    coordinator: HvacButlerCoordinator | None = (
        domain_data.get(entry.entry_id) if isinstance(domain_data, dict) else None
    )

    payload: dict[str, Any] = {
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
        }
    }
    if coordinator is None:
        payload["runtime"] = {"loaded": False}
        return payload

    spaces_summary = coordinator.get_spaces_summary()
    diag_spaces: list[dict[str, Any]] = []
    occupancy_snapshot: dict[str, Any] = {}
    for sp in spaces_summary:
        s_id = sp["space_id"]
        sp_entry = dict(sp)
        climate_eid = str(sp.get("climate_entity") or "").strip()
        if climate_eid:
            _rooms_ctx, active_ovs, _valid_r, _standby_r = (
                coordinator._get_climate_room_context(climate_eid)
            )
            if active_ovs:
                sp_entry["active_room_overrides"] = active_ovs
        diag_spaces.append(sp_entry)
        watch = coordinator.watch_manager.get_space_watch(s_id)
        certainty = coordinator.watch_manager.get_space_certainty(s_id)
        occupancy_snapshot[s_id] = {
            "certainty": certainty.to_dict(),
            "watch": watch.to_dict() if watch is not None else None,
            "previous_watch_warnings": list(
                coordinator.watch_manager.get_previous_watch_warnings(s_id)
            ),
            "sensors": coordinator.watch_manager.get_space_sensor_states(s_id),
        }

    recent_entries = [
        {k: v for k, v in item.items() if k != "raw_response"}
        for item in coordinator.journal.get_entries(limit=25)
    ]

    payload["runtime"] = {
        "loaded": True,
        "status": coordinator.status,
        "last_nightly_run": coordinator.last_nightly_run,
        "last_intraday_run": coordinator.last_intraday_run,
        "last_error": coordinator.last_error,
        "ai_outage": coordinator.get_ai_outage_status(),
        "weather": coordinator.get_weather_status(),
        "health_issues": coordinator.get_health_status(),
        "lookup_api_enabled": coordinator.lookup_api_supported,
        "last_trigger": coordinator.last_trigger,
        "butler_schedules": dict(coordinator.butler_schedules),
        "configured_calendars": coordinator.configured_calendars,
        "guardrails": coordinator.guardrails.to_dict(),
        "spaces": diag_spaces,
    }
    payload["occupancy"] = occupancy_snapshot
    payload["notebook"] = [
        n.to_storage_dict() for n in coordinator.notebook_store.notes
    ]
    payload["almanac"] = [e.to_dict() for e in coordinator.almanac_store.entries]
    payload["calendar_events"] = [
        asdict(ev) for ev in coordinator.calendar_store.events
    ]
    payload["external_calendars"] = {
        "dashboard_path": coordinator.external_calendars.dashboard_path,
        "pending_questions": [
            r.to_question_dict()
            for r in coordinator.external_calendars.get_pending_questions(
                datetime.now(UTC)
            )
        ],
        "records": [asdict(r) for r in coordinator.external_calendars.records.values()],
    }
    payload["recent_journal"] = recent_entries
    payload["recent_briefings"] = coordinator.journal.get_briefings(limit=25)
    payload["telemetry"] = coordinator.telemetry.get_dual_window_summary()
    return payload
