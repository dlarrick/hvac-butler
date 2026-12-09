"""Diagnostics support for HVAC Butler."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import HvacButlerCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for the HVAC Butler config entry."""
    domain_data = hass.data.get(DOMAIN, {})
    coordinator: HvacButlerCoordinator | None = domain_data.get(entry.entry_id)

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
    rules_diag = coordinator.get_rules_diagnostics()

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
        "last_trigger": coordinator.last_trigger,
        "butler_schedules": dict(coordinator.butler_schedules),
        "configured_calendars": coordinator.configured_calendars,
        "guardrails": asdict(coordinator.guardrails),
        "spaces": spaces_summary,
    }
    payload["occupancy"] = rules_diag["occupancy"]
    payload["rules"] = {
        "occupancy_rules": rules_diag["occupancy_rules"],
        "action_rules": rules_diag["action_rules"],
        "pending_proposals": rules_diag["pending_proposals"],
        "last_ai_snapshot": rules_diag["last_ai_snapshot"],
    }
    payload["notebook"] = [
        n.to_storage_dict() for n in coordinator.notebook_store.notes
    ]
    payload["calendar_events"] = [
        asdict(ev) for ev in coordinator.calendar_store.events
    ]
    payload["external_calendars"] = {
        "dashboard_path": coordinator.external_calendars.dashboard_path,
        "pending_questions": [
            r.to_question_dict()
            for r in coordinator.external_calendars.get_pending_questions(dt_util.now())
        ],
        "records": [asdict(r) for r in coordinator.external_calendars.records.values()],
    }
    payload["recent_journal"] = recent_entries
    return payload
