"""Proactive Home Assistant Repair Issue monitoring for HVAC Butler dependencies."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_ALARM_ENTITY,
    CONF_CALENDARS,
    CONF_CLIMATE_ENTITY,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    DOMAIN,
    HEALTH_ENTITIES_ISSUE_ID,
    HEALTH_MISSING_ENTITY_THRESHOLD,
    HEALTH_MISSING_SCHEDULE_THRESHOLD,
    HEALTH_MISSING_SCHEDULES_ISSUE_ID,
    HEALTH_STARTUP_GRACE,
    HEALTH_STUCK_EDIT_LOCK_ISSUE_ID,
    HEALTH_STUCK_LOCK_THRESHOLD,
    HEALTH_UNAVAILABLE_ENTITY_THRESHOLD,
    INVALID_ENTITY_STATES,
    NOTEBOOK_ENTITY_DOMAINS,
    EntityHealthFault,
    HealthIssueKind,
)

_LOGGER = logging.getLogger(__name__)

_NOTEBOOK_ENTITY_RE = re.compile(
    r"(?<![a-z0-9_])("
    + "|".join(re.escape(domain) for domain in NOTEBOOK_ENTITY_DOMAINS)
    + r")\.([a-z0-9_]+)(?![a-z0-9_])"
)


def extract_entity_ids_from_texts(texts: Iterable[str]) -> list[str]:
    """Return sorted unique HA entity_ids explicitly referenced in plain-text strings."""
    found: set[str] = set()
    for raw in texts:
        if not isinstance(raw, str) or "." not in raw:
            continue
        for match in _NOTEBOOK_ENTITY_RE.finditer(raw):
            found.add(f"{match.group(1)}.{match.group(2)}")
    return sorted(found)


def extract_notebook_entity_ids(notes: list[Any]) -> list[str]:
    """Return sorted unique HA entity_ids explicitly referenced in Notebook notes."""
    texts: list[str] = []
    for note in notes:
        for attr in ("name", "text"):
            raw = getattr(note, attr, None)
            if isinstance(raw, str):
                texts.append(raw)
    return extract_entity_ids_from_texts(texts)


class HealthMonitor:
    """Monitors configured/Notebook entities, baseline schedules, and stuck edit locks.

    Raises debounced, auto-clearing Home Assistant Repair Issues without adding extra
    polling timers (checked on the existing 5-minute baseline poll interval after a
    10-minute startup grace window):

    - ``entities_unavailable`` (``HealthIssueKind.ENTITIES_UNAVAILABLE``): Configured
      global/space entities (alarm, calendars, climate entities, presence sensors) or
      entities explicitly referenced in Butler's Notebook that are missing/renamed for
      at least ``HEALTH_MISSING_ENTITY_THRESHOLD`` (30m) or continuously
      ``unavailable``/``unknown`` for at least ``HEALTH_UNAVAILABLE_ENTITY_THRESHOLD``
      (6h). Weather and AI task outages are tracked separately by ``WeatherRuntime``
      and ``HvacButlerCoordinator``.
    - ``missing_schedules`` (``HealthIssueKind.MISSING_SCHEDULES``): Configured
      ``occupied_schedule`` or ``unoccupied_schedule`` entities missing or
      ``unavailable``/``unknown`` for at least ``HEALTH_MISSING_SCHEDULE_THRESHOLD``
      (30m).
    - ``stuck_edit_lock`` (``HealthIssueKind.STUCK_EDIT_LOCK``): Configured space
      climate entities reporting ``schedule_editing: true`` continuously for at least
      ``HEALTH_STUCK_LOCK_THRESHOLD`` (30m), well past HVAC Fusion's 5m edit-lock TTL.

    Each issue clears automatically as soon as the underlying fault recovers or the
    affected entity/schedule is removed from configuration or Notebook.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str,
        get_config: Callable[[], dict[str, Any]],
        get_notebook_notes: Callable[[], list[Any]],
        is_unloaded: Callable[[], bool],
        utc_now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._get_config = get_config
        self._get_notebook_notes = get_notebook_notes
        self._is_unloaded = is_unloaded
        self._utc_now_fn = utc_now_fn

        self._started_at_utc: datetime = self._now_utc()
        # {entity_id: (fault_kind, first_seen_utc)}
        self._entity_faults: dict[str, tuple[EntityHealthFault, datetime]] = {}
        # {schedule_entity_id: first_seen_utc}
        self._missing_schedules: dict[str, datetime] = {}
        # {climate_entity_id: first_seen_utc}
        self._stuck_locks: dict[str, datetime] = {}

        self._active_issues: set[str] = set()
        self._verified_clear: set[str] = set()

    def _now_utc(self) -> datetime:
        return self._utc_now_fn() if self._utc_now_fn is not None else datetime.now(UTC)

    def reset_startup_clock(self) -> None:
        """Mark the startup grace window start time."""
        self._started_at_utc = self._now_utc()

    def clear_tracking(self) -> None:
        """Clear in-memory fault timers on unload without deleting persisted issues."""
        self._entity_faults.clear()
        self._missing_schedules.clear()
        self._stuck_locks.clear()

    def _linked_entry_id(self) -> str | None:
        if (
            self.entry_id
            and self.hass.config_entries.async_get_entry(self.entry_id) is not None
        ):
            return self.entry_id
        return None

    def _create_or_update_issue(
        self,
        issue_id: str,
        *,
        placeholders: dict[str, str],
    ) -> None:
        if self._is_unloaded():
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self._linked_entry_id(),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue_id,
            translation_placeholders=placeholders,
        )
        self._active_issues.add(issue_id)
        self._verified_clear.discard(issue_id)

    def _clear_issue(self, issue_id: str) -> None:
        if issue_id in self._active_issues or issue_id not in self._verified_clear:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._active_issues.discard(issue_id)
            self._verified_clear.add(issue_id)

    def _collect_targets(
        self,
    ) -> tuple[set[str], set[str], set[str]]:
        """Collect (monitored_entities, baseline_schedules, climate_entities)."""
        config = self._get_config() or {}
        monitored_entities: set[str] = set()
        baseline_schedules: set[str] = set()
        climate_entities: set[str] = set()

        alarm_eid = str(config.get(CONF_ALARM_ENTITY) or "").strip()
        if alarm_eid:
            monitored_entities.add(alarm_eid)

        raw_calendars = config.get(CONF_CALENDARS) or []
        if isinstance(raw_calendars, str):
            raw_calendars = [raw_calendars]
        for cal in raw_calendars:
            cleaned = str(cal or "").strip()
            if cleaned:
                monitored_entities.add(cleaned)

        for space_conf in config.get(CONF_SPACES) or []:
            if not isinstance(space_conf, dict):
                continue
            climate_eid = str(space_conf.get(CONF_CLIMATE_ENTITY) or "").strip()
            if climate_eid:
                monitored_entities.add(climate_eid)
                climate_entities.add(climate_eid)
            for sensor_eid in space_conf.get(CONF_PRESENCE_SENSORS) or []:
                cleaned = str(sensor_eid or "").strip()
                if cleaned:
                    monitored_entities.add(cleaned)
            for sched_key in (CONF_OCCUPIED_SCHEDULE, CONF_UNOCCUPIED_SCHEDULE):
                sched_eid = str(space_conf.get(sched_key) or "").strip()
                if sched_eid:
                    baseline_schedules.add(sched_eid)

        # Notebook-referenced entities (exclude baseline schedules tracked separately)
        for nb_eid in extract_notebook_entity_ids(self._get_notebook_notes()):
            if nb_eid not in baseline_schedules:
                monitored_entities.add(nb_eid)

        return monitored_entities, baseline_schedules, climate_entities

    def check_health(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Evaluate entity, baseline-schedule, and edit-lock health; sync Repair Issues."""
        if self._is_unloaded():
            return self.get_status()

        now = now_utc if now_utc is not None else self._now_utc()
        if (now - self._started_at_utc) < HEALTH_STARTUP_GRACE:
            return self.get_status()

        monitored_entities, baseline_schedules, climate_entities = (
            self._collect_targets()
        )

        # 1. Configured & Notebook-referenced entities (missing or persistently unavailable)
        self._entity_faults = {
            eid: pair
            for eid, pair in self._entity_faults.items()
            if eid in monitored_entities
        }
        failing_entities: list[str] = []
        for eid in sorted(monitored_entities):
            state = self.hass.states.get(eid)
            fault: EntityHealthFault | None = None
            if state is None:
                fault = EntityHealthFault.MISSING
            elif str(state.state).strip().lower() in INVALID_ENTITY_STATES:
                fault = EntityHealthFault.UNAVAILABLE

            if fault is None:
                self._entity_faults.pop(eid, None)
                continue

            prev = self._entity_faults.get(eid)
            if prev is None or prev[0] != fault:
                self._entity_faults[eid] = (fault, now)
                since = now
            else:
                since = prev[1]

            threshold: timedelta = (
                HEALTH_MISSING_ENTITY_THRESHOLD
                if fault is EntityHealthFault.MISSING
                else HEALTH_UNAVAILABLE_ENTITY_THRESHOLD
            )
            if (now - since) >= threshold:
                suffix = (
                    "missing/renamed"
                    if fault is EntityHealthFault.MISSING
                    else "unavailable"
                )
                failing_entities.append(f"{eid} ({suffix})")

        if failing_entities:
            self._create_or_update_issue(
                HEALTH_ENTITIES_ISSUE_ID,
                placeholders={
                    "count": str(len(failing_entities)),
                    "entities": ", ".join(failing_entities),
                },
            )
        else:
            self._clear_issue(HEALTH_ENTITIES_ISSUE_ID)

        # 2. Missing or unavailable baseline schedules
        self._missing_schedules = {
            sid: since
            for sid, since in self._missing_schedules.items()
            if sid in baseline_schedules
        }
        failing_schedules: list[str] = []
        for sched_eid in sorted(baseline_schedules):
            state = self.hass.states.get(sched_eid)
            is_bad = (
                state is None
                or str(state.state).strip().lower() in INVALID_ENTITY_STATES
            )
            if not is_bad:
                self._missing_schedules.pop(sched_eid, None)
                continue
            since = self._missing_schedules.setdefault(sched_eid, now)
            if (now - since) >= HEALTH_MISSING_SCHEDULE_THRESHOLD:
                failing_schedules.append(sched_eid)

        if failing_schedules:
            self._create_or_update_issue(
                HEALTH_MISSING_SCHEDULES_ISSUE_ID,
                placeholders={
                    "count": str(len(failing_schedules)),
                    "schedules": ", ".join(failing_schedules),
                },
            )
        else:
            self._clear_issue(HEALTH_MISSING_SCHEDULES_ISSUE_ID)

        # 3. Stuck schedule_editing locks on space climate entities
        self._stuck_locks = {
            cid: since
            for cid, since in self._stuck_locks.items()
            if cid in climate_entities
        }
        stuck_lock_entities: list[str] = []
        max_lock_minutes = 0
        for climate_eid in sorted(climate_entities):
            state = self.hass.states.get(climate_eid)
            is_locked = bool(
                state is not None and state.attributes.get("schedule_editing", False)
            )
            if not is_locked:
                self._stuck_locks.pop(climate_eid, None)
                continue
            since = self._stuck_locks.setdefault(climate_eid, now)
            elapsed = now - since
            if elapsed >= HEALTH_STUCK_LOCK_THRESHOLD:
                stuck_lock_entities.append(climate_eid)
                max_lock_minutes = max(
                    max_lock_minutes, max(1, int(elapsed.total_seconds() // 60))
                )

        if stuck_lock_entities:
            self._create_or_update_issue(
                HEALTH_STUCK_EDIT_LOCK_ISSUE_ID,
                placeholders={
                    "entities": ", ".join(stuck_lock_entities),
                    "minutes": str(max_lock_minutes),
                },
            )
        else:
            self._clear_issue(HEALTH_STUCK_EDIT_LOCK_ISSUE_ID)

        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        """Return current tracked health faults and raised Repair Issue flags."""
        registry = ir.async_get(self.hass)
        raised_issues = sorted(
            kind.value
            for kind in HealthIssueKind
            if kind.value in self._active_issues
            or registry.async_get_issue(DOMAIN, kind.value) is not None
        )
        return {
            "raised_issues": raised_issues,
            "tracked_entity_faults": {
                eid: {
                    "fault": fault.value,
                    "since_utc": since.isoformat(),
                }
                for eid, (fault, since) in sorted(self._entity_faults.items())
            },
            "tracked_missing_schedules": {
                sid: since.isoformat()
                for sid, since in sorted(self._missing_schedules.items())
            },
            "tracked_stuck_locks": {
                cid: since.isoformat()
                for cid, since in sorted(self._stuck_locks.items())
            },
        }
