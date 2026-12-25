"""HA Store-backed private calendar storage for HVAC Butler's self-maintained notes."""

from __future__ import annotations

import copy
import logging
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from dateutil.rrule import rrulestr
from homeassistant.components.calendar import CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DAYS_OF_WEEK,
    DOMAIN,
    INITIAL_CHECKIN_DELAY_DAYS,
    AlmanacAction,
    CalendarBoundaryPhase,
    CrudAction,
    EventKind,
    PersonPresenceStatus,
)

_LOGGER = logging.getLogger(__name__)
_RRULE_UNTIL_UTC_RE = re.compile(r"(UNTIL=)(\d{8}T\d{6})Z\b", re.IGNORECASE)

CALENDAR_STORAGE_VERSION = 1
CALENDAR_STORAGE_KEY = f"{DOMAIN}.calendar_notes"
CALENDAR_RETENTION_DAYS = 7
_VALID_PERSON_STATUSES = frozenset(s.value for s in PersonPresenceStatus)
_VALID_EVENT_KINDS = frozenset(k.value for k in EventKind)


def _localize_rrule_until(rrule_str: str) -> str:
    """Convert UTC `UNTIL=YYYYMMDDTHHMMSSZ` into naive local wall time for dateutil."""

    def _repl(m: re.Match[str]) -> str:
        utc_dt = datetime.strptime(m.group(2), "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
        local_naive = dt_util.as_local(utc_dt).replace(tzinfo=None)
        return f"{m.group(1)}{local_naive.strftime('%Y%m%dT%H%M%S')}"

    return _RRULE_UNTIL_UTC_RE.sub(_repl, rrule_str)


def normalize_event_spaces(
    raw_spaces: Any,
    *,
    valid_space_ids: set[str] | None = None,
) -> dict[str, str]:
    """Validate calendar event `spaces` into `{space_id: plain_english_note}`.

    Validates keys against `valid_space_ids` (used deterministically for boundary
    wakeup routing). Empty `{}` means whole-house.
    """
    out: dict[str, str] = {}

    def _valid_key(raw_key: Any) -> str | None:
        if not isinstance(raw_key, str):
            return None
        key = raw_key.strip()
        if not key or key == "*":
            return None
        if valid_space_ids is not None and key not in valid_space_ids:
            _LOGGER.warning("Ignoring unknown calendar event space_id %r", key)
            return None
        return key

    if isinstance(raw_spaces, dict):
        for sid, val in raw_spaces.items():
            key = _valid_key(sid)
            if key is None:
                continue
            if val is None:
                out[key] = ""
            elif isinstance(val, str):
                out[key] = val.strip()
            else:
                _LOGGER.warning(
                    "Ignoring non-string calendar note %r for space %r", val, key
                )
                out[key] = ""
    elif isinstance(raw_spaces, (list, tuple, set)):
        for item in raw_spaces:
            key = _valid_key(item)
            if key is not None:
                out.setdefault(key, "")
    elif raw_spaces is not None:
        _LOGGER.warning("Ignoring invalid calendar spaces payload: %r", raw_spaces)

    return out


def normalize_event_people(raw_people: Any) -> dict[str, str]:
    """Validate calendar event `people` into `{person_name: 'home' | 'away'}`."""
    if raw_people is None:
        return {}
    if not isinstance(raw_people, dict):
        _LOGGER.warning("Ignoring non-dict calendar people payload: %r", raw_people)
        return {}
    out: dict[str, str] = {}
    for raw_key, raw_status in raw_people.items():
        if not isinstance(raw_key, str):
            continue
        name = raw_key.strip()
        if not name:
            continue
        status = str(raw_status or "").strip().lower()
        if status not in _VALID_PERSON_STATUSES:
            _LOGGER.warning(
                "Ignoring invalid calendar person status %r for %r", raw_status, name
            )
            continue
        out[name] = status
    return out


@dataclass(slots=True)
class ButlerCalendarEvent:
    """Persisted Butler calendar note representing an upcoming or recurring event."""

    uid: str
    summary: str
    description: str
    start: str  # ISO datetime (with tz) or YYYY-MM-DD for all-day
    end: str  # ISO datetime (with tz) or YYYY-MM-DD (exclusive) for all-day
    all_day: bool = False
    spaces: dict[str, str] = field(default_factory=dict)
    people: dict[str, str] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    rrule: str | None = None
    exdates: list[str] = field(default_factory=list)
    playbook: str | None = None
    source_calendar: str | None = None
    source_event_key: str | None = None
    source_summary: str | None = None
    source_uid: str | None = None
    kind: str = EventKind.HVAC.value
    advisor_topic: str | None = None
    notified_at: str | None = None

    def __post_init__(self) -> None:
        """Coerce legacy list/dict spaces, validate people map, and normalize event kind."""
        if not isinstance(self.spaces, dict) or any(
            not isinstance(k, str)
            or not k.strip()
            or k == "*"
            or not isinstance(v, str)
            for k, v in self.spaces.items()
        ):
            self.spaces = normalize_event_spaces(self.spaces)
        if not isinstance(self.people, dict):
            self.people = {}
        elif self.people:
            self.people = normalize_event_people(self.people)
        raw_kind = str(self.kind or EventKind.HVAC.value).strip().lower()
        self.kind = raw_kind if raw_kind in _VALID_EVENT_KINDS else EventKind.HVAC.value

    @property
    def is_advisor_checkin(self) -> bool:
        """Return True when this event is an Advisor review reminder (ignored by HVAC planners)."""
        return self.kind == EventKind.ADVISOR_CHECKIN.value

    def affected_space_ids(self) -> list[str] | None:
        """Return sorted affected space IDs, or None when the event applies whole-house."""
        if not self.spaces or self.people:
            return None
        return sorted(self.spaces.keys())

    def last_modified_utc(self) -> datetime | None:
        """Return UTC timestamp of last creation/modification, if recorded."""
        raw = self.updated_at or self.created_at
        if not raw:
            return None
        parsed = dt_util.parse_datetime(raw)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return dt_util.as_utc(parsed)

    def start_dt(self) -> datetime:
        """Return timezone-aware local start datetime for range comparisons."""
        tz = dt_util.DEFAULT_TIME_ZONE
        if self.all_day:
            d = date.fromisoformat(self.start[:10])
            return datetime.combine(d, time.min, tzinfo=tz)
        parsed = dt_util.parse_datetime(self.start)
        if parsed is None:
            d = date.fromisoformat(self.start[:10])
            return datetime.combine(d, time.min, tzinfo=tz)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=tz)
        return dt_util.as_local(parsed)

    def end_dt(self) -> datetime:
        """Return timezone-aware local end datetime for range comparisons."""
        tz = dt_util.DEFAULT_TIME_ZONE
        if self.all_day:
            d = date.fromisoformat(self.end[:10])
            return datetime.combine(d, time.min, tzinfo=tz)
        parsed = dt_util.parse_datetime(self.end)
        if parsed is None:
            d = date.fromisoformat(self.end[:10])
            return datetime.combine(d, time.max, tzinfo=tz)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=tz)
        return dt_util.as_local(parsed)

    def expand_occurrences(
        self, window_start: datetime, window_end: datetime
    ) -> list[ButlerCalendarEvent]:
        """Expand this event (single or recurring) into concrete occurrences overlapping [window_start, window_end)."""
        w_start_utc = dt_util.as_utc(window_start)
        w_end_utc = dt_util.as_utc(window_end)
        w_start_local = dt_util.as_local(w_start_utc)
        w_end_local = dt_util.as_local(w_end_utc)
        s_dt = self.start_dt()
        e_dt = self.end_dt()
        s_utc = dt_util.as_utc(s_dt)
        e_utc = dt_util.as_utc(e_dt)

        if not self.rrule:
            if e_utc > w_start_utc and s_utc < w_end_utc:
                return [self]
            return []

        tz = dt_util.DEFAULT_TIME_ZONE
        naive_start = s_dt.replace(tzinfo=None)
        try:
            rule = rrulestr(_localize_rrule_until(self.rrule), dtstart=naive_start)
        except (ValueError, TypeError):
            if e_utc > w_start_utc and s_utc < w_end_utc:
                return [self]
            return []

        if self.all_day:
            day_span = max(1, (e_dt.date() - s_dt.date()).days)
            duration = timedelta(days=day_span)
        else:
            duration = max(timedelta(minutes=1), e_utc - s_utc)

        search_start = (w_start_local - duration - timedelta(hours=2)).replace(
            tzinfo=None
        )
        search_end = (w_end_local + timedelta(hours=2)).replace(tzinfo=None)
        excluded = set(self.exdates)
        occurrences: list[ButlerCalendarEvent] = []

        for occ_naive in rule.between(search_start, search_end, inc=True):
            if self.all_day:
                occ_start_date = occ_naive.date()
                occ_end_date = occ_start_date + timedelta(days=day_span)
                occ_start_str = occ_start_date.isoformat()
                occ_end_str = occ_end_date.isoformat()
                occ_start_utc = dt_util.as_utc(
                    datetime.combine(occ_start_date, time.min, tzinfo=tz)
                )
                occ_end_utc = dt_util.as_utc(
                    datetime.combine(occ_end_date, time.min, tzinfo=tz)
                )
            else:
                occ_start_utc = dt_util.as_utc(occ_naive.replace(tzinfo=tz))
                occ_start_dt = dt_util.as_local(occ_start_utc)
                occ_end_utc = occ_start_utc + duration
                occ_end_dt = dt_util.as_local(occ_end_utc)
                occ_start_str = occ_start_dt.isoformat()
                occ_end_str = occ_end_dt.isoformat()

            if occ_start_str in excluded or occ_start_str[:10] in excluded:
                continue
            if occ_end_utc > w_start_utc and occ_start_utc < w_end_utc:
                occurrences.append(
                    ButlerCalendarEvent(
                        uid=self.uid,
                        summary=self.summary,
                        description=self.description,
                        start=occ_start_str,
                        end=occ_end_str,
                        all_day=self.all_day,
                        spaces=dict(self.spaces),
                        people=dict(self.people),
                        created_at=self.created_at,
                        updated_at=self.updated_at,
                        rrule=self.rrule,
                        exdates=list(self.exdates),
                        playbook=self.playbook,
                        source_calendar=self.source_calendar,
                        source_event_key=self.source_event_key,
                        source_summary=self.source_summary,
                        source_uid=self.source_uid,
                        kind=self.kind,
                        advisor_topic=self.advisor_topic,
                        notified_at=self.notified_at,
                    )
                )
        return occurrences

    def has_occurrence_at_or_after(self, cutoff: datetime) -> bool:
        """Return True if this event (or any recurrence of it) ends at or after `cutoff`."""
        cutoff_utc = dt_util.as_utc(cutoff)
        s_dt = self.start_dt()
        e_dt = self.end_dt()
        s_utc = dt_util.as_utc(s_dt)
        e_utc = dt_util.as_utc(e_dt)
        if not self.rrule:
            return e_utc >= cutoff_utc

        if self.all_day:
            day_span = max(1, (e_dt.date() - s_dt.date()).days)
            duration = timedelta(days=day_span)
        else:
            duration = max(timedelta(minutes=1), e_utc - s_utc)
        cutoff_local = dt_util.as_local(cutoff_utc - duration - timedelta(hours=2))
        try:
            rule = rrulestr(
                _localize_rrule_until(self.rrule), dtstart=s_dt.replace(tzinfo=None)
            )
            nxt = rule.after(cutoff_local.replace(tzinfo=None), inc=True)
            return nxt is not None
        except (ValueError, TypeError):
            return e_utc >= cutoff_utc

    def to_ha_calendar_event(self) -> CalendarEvent:
        """Convert to Home Assistant's native CalendarEvent object."""
        if self.all_day:
            start_val: date | datetime = date.fromisoformat(self.start[:10])
            end_val: date | datetime = date.fromisoformat(self.end[:10])
            if end_val <= start_val:
                end_val = start_val + timedelta(days=1)
        else:
            start_val = self.start_dt()
            end_val = self.end_dt()
            if dt_util.as_utc(end_val) <= dt_util.as_utc(start_val):
                end_val = dt_util.as_local(
                    dt_util.as_utc(start_val) + timedelta(hours=1)
                )

        desc = self.description
        meta_parts: list[str] = []
        if self.is_advisor_checkin:
            meta_parts.append(
                f"Advisor Check-In: {self.advisor_topic}"
                if self.advisor_topic
                else "Advisor Check-In"
            )
        if self.playbook:
            meta_parts.append(f"Playbook: {self.playbook}")
        if self.people:
            formatted_people = ", ".join(
                f"{name} ({status})" for name, status in self.people.items()
            )
            meta_parts.append(f"People: {formatted_people}")
        if self.spaces:
            formatted_spaces = ", ".join(
                f"{sid} ({note})" if note else sid for sid, note in self.spaces.items()
            )
            meta_parts.append(f"Spaces: {formatted_spaces}")
        if meta_parts:
            meta_tag = " | ".join(meta_parts)
            desc = f"{desc}\n({meta_tag})" if desc else f"({meta_tag})"

        return CalendarEvent(
            start=start_val,
            end=end_val,
            summary=self.summary,
            description=desc or None,
            uid=self.uid,
            rrule=self.rrule,
            recurrence_id=self.start if self.rrule else None,
        )

    def to_prompt_dict(self) -> dict[str, Any]:
        """Serialize compactly for briefing prompt context."""
        data: dict[str, Any] = {
            "uid": self.uid,
            "summary": self.summary,
            "description": self.description,
            "start": self.start,
            "end": self.end,
            "all_day": self.all_day,
            "spaces": dict(self.spaces),
            "people": dict(self.people),
        }
        if self.rrule:
            data["rrule"] = self.rrule
        if self.playbook:
            data["playbook"] = self.playbook
        if self.is_advisor_checkin:
            data["kind"] = self.kind
            if self.advisor_topic:
                data["advisor_topic"] = self.advisor_topic
            if self.notified_at:
                data["notified_at"] = self.notified_at
        return data

    def to_checkin_dict(self) -> dict[str, Any]:
        """Serialize compactly for Call Butler due check-ins and MCP snapshots."""
        return {
            "uid": self.uid,
            "summary": self.summary,
            "description": self.description,
            "start": self.start,
            "end": self.end,
            "all_day": self.all_day,
            "advisor_topic": self.advisor_topic,
            "notified_at": self.notified_at,
        }

    def to_planner_dict(self) -> dict[str, Any]:
        """Serialize with explicit day/start/end time bounds for Nightly & Intraday planners."""
        s_dt = self.start_dt()
        e_dt = self.end_dt()
        data: dict[str, Any] = {
            "day": DAYS_OF_WEEK[s_dt.weekday()],
            "start": (
                self.start[:10] if self.all_day else s_dt.strftime("%Y-%m-%d %H:%M")
            ),
            "end": (self.end[:10] if self.all_day else e_dt.strftime("%Y-%m-%d %H:%M")),
            "all_day": self.all_day,
            "summary": self.summary,
        }
        if self.description:
            data["description"] = self.description
        if self.spaces:
            data["spaces"] = dict(self.spaces)
        if self.people:
            data["people"] = dict(self.people)
        if self.playbook:
            data["playbook"] = self.playbook
        return data

    def format_window_label(self) -> str:
        """Format a compact date/time window including day-of-week (e.g. 'Sun 2026-11-29 18:30–21:30')."""
        if self.all_day:
            start_d = self.start[:10]
            end_d = self.end[:10]
            try:
                s_date = date.fromisoformat(start_d)
                e_date = date.fromisoformat(end_d)
                s_lbl = s_date.strftime("%a %Y-%m-%d")
                if e_date <= s_date + timedelta(days=1):
                    return f"{s_lbl} (All Day)"
                last_inc = e_date - timedelta(days=1)
                return f"{s_lbl} through {last_inc.strftime('%a %Y-%m-%d')} (All Day)"
            except ValueError:
                return f"{start_d} (All Day)"

        s_dt = self.start_dt()
        e_dt = self.end_dt()
        if s_dt.date() == e_dt.date():
            return f"{s_dt.strftime('%a %Y-%m-%d %H:%M')}–{e_dt.strftime('%H:%M')}"
        return (
            f"{s_dt.strftime('%a %Y-%m-%d %H:%M')} to "
            f"{e_dt.strftime('%a %Y-%m-%d %H:%M')}"
        )


def _normalize_event_times(
    raw_start: str, raw_end: str | None, all_day: bool
) -> tuple[str, str, bool]:
    """Normalize AI-emitted start/end strings into consistent ISO or YYYY-MM-DD values."""
    tz = dt_util.DEFAULT_TIME_ZONE
    raw_start = str(raw_start).strip()
    raw_end_str = str(raw_end).strip() if raw_end else ""

    # Detect date-only strings as all-day automatically
    is_date_only = (
        len(raw_start) == 10 and "T" not in raw_start and " " not in raw_start
    )
    if all_day or is_date_only:
        s_date = date.fromisoformat(raw_start[:10])
        if raw_end_str:
            e_date = date.fromisoformat(raw_end_str[:10])
            if e_date <= s_date:
                e_date = s_date + timedelta(days=1)
        else:
            e_date = s_date + timedelta(days=1)
        return s_date.isoformat(), e_date.isoformat(), True

    s_dt = dt_util.parse_datetime(raw_start)
    if s_dt is None:
        s_date = date.fromisoformat(raw_start[:10])
        return s_date.isoformat(), (s_date + timedelta(days=1)).isoformat(), True
    if s_dt.tzinfo is None:
        s_dt = s_dt.replace(tzinfo=tz)
    else:
        s_dt = dt_util.as_local(s_dt)

    e_dt = dt_util.parse_datetime(raw_end_str) if raw_end_str else None
    if e_dt is None:
        e_dt = dt_util.as_local(dt_util.as_utc(s_dt) + timedelta(hours=2))
    elif e_dt.tzinfo is None:
        e_dt = e_dt.replace(tzinfo=tz)
    else:
        e_dt = dt_util.as_local(e_dt)

    if dt_util.as_utc(e_dt) <= dt_util.as_utc(s_dt):
        e_dt = dt_util.as_local(dt_util.as_utc(s_dt) + timedelta(hours=1))

    return s_dt.isoformat(), e_dt.isoformat(), False


def _normalize_rrule(raw_rrule: Any, start_iso: str, all_day: bool) -> str | None:
    """Validate and normalize an optional RFC 5545 RRULE string."""
    if not raw_rrule or not isinstance(raw_rrule, str):
        return None
    cleaned = raw_rrule.strip()
    if cleaned.upper().startswith("RRULE:"):
        cleaned = cleaned[6:].strip()
    if not cleaned:
        return None
    try:
        if all_day:
            dtstart = datetime.combine(date.fromisoformat(start_iso[:10]), time.min)
        else:
            parsed = dt_util.parse_datetime(start_iso)
            dtstart = (
                dt_util.as_local(parsed).replace(tzinfo=None)
                if parsed is not None
                else datetime.combine(date.fromisoformat(start_iso[:10]), time.min)
            )
        rrulestr(_localize_rrule_until(cleaned), dtstart=dtstart)
    except (ValueError, TypeError) as err:
        _LOGGER.warning("Ignoring invalid RRULE %r: %s", raw_rrule, err)
        return None
    return cleaned


class ButlerCalendarStore:
    """Persisted store for HVAC Butler's private, self-maintained calendar events."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, CALENDAR_STORAGE_VERSION, CALENDAR_STORAGE_KEY
        )
        self._events: list[ButlerCalendarEvent] = []
        self._initial_checkin_seeded: bool = False
        self._loaded = False

    @property
    def events(self) -> list[ButlerCalendarEvent]:
        """Return all stored events sorted by start time."""
        return list(self._events)

    @property
    def initial_checkin_seeded(self) -> bool:
        """Return True if the one-shot post-install Advisor check-in has been seeded."""
        return self._initial_checkin_seeded

    async def async_load(self) -> None:
        """Load persisted calendar events and prune stale entries."""
        if self._loaded:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to load HVAC Butler calendar notes: %s", err)
            data = None

        loaded: list[ButlerCalendarEvent] = []
        if isinstance(data, dict):
            self._initial_checkin_seeded = bool(
                data.get("initial_checkin_seeded", False)
            )
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            for raw in data["events"]:
                if not isinstance(raw, dict):
                    continue
                try:
                    loaded.append(
                        ButlerCalendarEvent(
                            uid=str(raw["uid"]),
                            summary=str(raw["summary"]),
                            description=str(raw.get("description", "")),
                            start=str(raw["start"]),
                            end=str(raw["end"]),
                            all_day=bool(raw.get("all_day", False)),
                            spaces=normalize_event_spaces(raw.get("spaces")),
                            people=normalize_event_people(raw.get("people")),
                            created_at=str(raw.get("created_at", "")),
                            updated_at=str(raw.get("updated_at", "")),
                            rrule=(
                                str(raw["rrule"]).strip() if raw.get("rrule") else None
                            ),
                            exdates=[
                                str(d)
                                for d in (raw.get("exdates") or [])
                                if isinstance(d, str) and d
                            ],
                            playbook=(
                                str(raw["playbook"]).strip()
                                if raw.get("playbook")
                                else None
                            ),
                            source_calendar=(
                                str(raw["source_calendar"]).strip()
                                if raw.get("source_calendar")
                                else None
                            ),
                            source_event_key=(
                                str(raw["source_event_key"]).strip()
                                if raw.get("source_event_key")
                                else None
                            ),
                            source_summary=(
                                str(raw["source_summary"]).strip()
                                if raw.get("source_summary")
                                else None
                            ),
                            source_uid=(
                                str(raw["source_uid"]).strip()
                                if raw.get("source_uid")
                                else None
                            ),
                            kind=str(raw.get("kind") or EventKind.HVAC.value),
                            advisor_topic=(
                                str(raw["advisor_topic"]).strip()
                                if raw.get("advisor_topic")
                                else None
                            ),
                            notified_at=(
                                str(raw["notified_at"]).strip()
                                if raw.get("notified_at")
                                else None
                            ),
                        )
                    )
                except (KeyError, ValueError, TypeError):
                    continue

        self._events = loaded
        self._prune_and_sort(datetime.now(UTC))
        self._loaded = True

    def _prune_and_sort(self, now: datetime) -> None:
        cutoff_utc = dt_util.as_utc(now) - timedelta(days=CALENDAR_RETENTION_DAYS)
        kept: list[ButlerCalendarEvent] = []
        for ev in self._events:
            try:
                # Advisor check-ins stay until explicitly completed or deleted by user/Tier 4
                if ev.is_advisor_checkin or ev.has_occurrence_at_or_after(cutoff_utc):
                    kept.append(ev)
            except ValueError:
                continue
        kept.sort(key=lambda e: (dt_util.as_utc(e.start_dt()), e.summary))
        self._events = kept

    async def _async_save(self) -> None:
        try:
            await self._store.async_save(
                {
                    "events": [asdict(ev) for ev in self._events],
                    "initial_checkin_seeded": self._initial_checkin_seeded,
                }
            )
        except Exception as err:  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to save HVAC Butler calendar notes: %s", err)

    def get_events_in_range(
        self,
        start_dt: datetime,
        end_dt: datetime,
        *,
        include_advisor_checkins: bool = False,
    ) -> list[ButlerCalendarEvent]:
        """Return concrete event occurrences overlapping [start_dt, end_dt).

        Advisor check-ins are excluded by default so Nightly/Intraday planners
        and HVAC boundary timers never spend tokens or wake on them.
        """
        result: list[ButlerCalendarEvent] = []
        for ev in self._events:
            if ev.is_advisor_checkin and not include_advisor_checkins:
                continue
            try:
                result.extend(ev.expand_occurrences(start_dt, end_dt))
            except ValueError:
                continue
        result.sort(key=lambda e: (dt_util.as_utc(e.start_dt()), e.summary))
        return result

    def get_upcoming_events(
        self,
        now: datetime,
        days: int = 30,
        *,
        include_advisor_checkins: bool = False,
    ) -> list[ButlerCalendarEvent]:
        """Return master events (1 per recurring series) active or upcoming within `days`."""
        now_utc = dt_util.as_utc(now)
        window_end = now_utc + timedelta(days=days)
        result: list[ButlerCalendarEvent] = []
        for ev in self._events:
            if ev.is_advisor_checkin and not include_advisor_checkins:
                continue
            try:
                if ev.expand_occurrences(now_utc, window_end):
                    result.append(ev)
            except ValueError:
                continue
        return result

    def get_current_or_next_event(
        self,
        now: datetime,
        *,
        include_advisor_checkins: bool = False,
    ) -> ButlerCalendarEvent | None:
        """Return the currently active occurrence, or the soonest upcoming occurrence."""
        now_utc = dt_util.as_utc(now)
        upcoming = self.get_events_in_range(
            now_utc,
            now_utc + timedelta(days=366),
            include_advisor_checkins=include_advisor_checkins,
        )
        if not upcoming:
            return None
        # Prefer an active event over a future one (UTC comparison)
        active = [ev for ev in upcoming if dt_util.as_utc(ev.start_dt()) <= now_utc]
        if active:
            return active[0]
        return upcoming[0]

    def get_advisor_checkins(self) -> list[ButlerCalendarEvent]:
        """Return all persisted Advisor check-in reminder events sorted by start."""
        return [ev for ev in self._events if ev.is_advisor_checkin]

    def get_due_advisor_checkins(
        self, now: datetime | None = None
    ) -> list[ButlerCalendarEvent]:
        """Return Advisor check-in events whose scheduled start time has arrived."""
        now_utc = dt_util.as_utc(now or datetime.now(UTC))
        due: list[ButlerCalendarEvent] = []
        for ev in self._events:
            if not ev.is_advisor_checkin:
                continue
            try:
                if dt_util.as_utc(ev.start_dt()) <= now_utc:
                    due.append(ev)
            except ValueError:
                continue
        return due

    async def async_seed_initial_checkin_if_needed(
        self,
        *,
        now: datetime | None = None,
        has_fusion: bool = False,
        almanac_empty: bool = True,
    ) -> ButlerCalendarEvent | None:
        """Seed one post-install Advisor check-in event (+3d) on fresh install.

        Never re-seeds once seeded (even if the user deletes the calendar entry).
        """
        if not self._loaded:
            await self.async_load()
        if self._initial_checkin_seeded:
            return None

        if not almanac_empty or self.get_advisor_checkins():
            self._initial_checkin_seeded = True
            await self._async_save()
            return None

        now_local = dt_util.as_local(now) if now is not None else dt_util.now()
        target_date = (now_local + timedelta(days=INITIAL_CHECKIN_DELAY_DAYS)).date()
        end_date = target_date + timedelta(days=1)
        fusion_note = (
            " (and review HVAC Fusion equipment profiles & sensor curation)"
            if has_fusion
            else ""
        )
        ev = ButlerCalendarEvent(
            uid=f"adv_{uuid.uuid4().hex[:12]}",
            summary="HVAC Advisor: Initial House Tour & Setup",
            description=(
                "Connect an external AI via Home Assistant MCP and ask for an "
                f"HVAC Butler House Tour{fusion_note} to populate your House Almanac "
                "and baseline notebook. Delete this calendar entry to dismiss."
            ),
            start=target_date.isoformat(),
            end=end_date.isoformat(),
            all_day=True,
            created_at=now_local.isoformat(),
            updated_at=now_local.isoformat(),
            kind=EventKind.ADVISOR_CHECKIN.value,
            advisor_topic="butler_house_tour",
        )
        self._events.append(ev)
        self._initial_checkin_seeded = True
        self._prune_and_sort(now_local)
        await self._async_save()
        return ev

    async def async_upsert_advisor_checkin(
        self,
        *,
        summary: str,
        start: str,
        description: str = "",
        end: str | None = None,
        all_day: bool = True,
        advisor_topic: str | None = None,
        uid: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ButlerCalendarEvent, bool]:
        """Create or update a calendar-backed Advisor check-in reminder."""
        if not self._loaded:
            await self.async_load()
        clean_summary = str(summary or "").strip()
        if not clean_summary:
            raise ValueError("'summary' must be a non-empty string.")
        norm_start, norm_end, norm_all_day = _normalize_event_times(start, end, all_day)
        now_local = dt_util.as_local(now) if now is not None else dt_util.now()
        clean_desc = str(description or "").strip()
        clean_topic = (
            str(advisor_topic).strip()
            if isinstance(advisor_topic, str) and advisor_topic.strip()
            else None
        )

        target = self.get_event(uid) if uid else None
        if uid and (target is None or not target.is_advisor_checkin):
            raise ValueError(f"Unknown advisor check-in uid {uid!r}.")
        if target is not None and target.is_advisor_checkin:
            old_start = target.start
            target.summary = clean_summary
            target.description = clean_desc
            target.start = norm_start
            target.end = norm_end
            target.all_day = norm_all_day
            if advisor_topic is not None:
                target.advisor_topic = clean_topic
            if norm_start != old_start and dt_util.as_utc(
                target.start_dt()
            ) > dt_util.as_utc(now_local):
                target.notified_at = None
            target.updated_at = now_local.isoformat()
            self._prune_and_sort(now_local)
            await self._async_save()
            return target, False

        ev = ButlerCalendarEvent(
            uid=f"adv_{uuid.uuid4().hex[:12]}",
            summary=clean_summary,
            description=clean_desc,
            start=norm_start,
            end=norm_end,
            all_day=norm_all_day,
            created_at=now_local.isoformat(),
            updated_at=now_local.isoformat(),
            kind=EventKind.ADVISOR_CHECKIN.value,
            advisor_topic=clean_topic,
        )
        self._events.append(ev)
        self._initial_checkin_seeded = True
        self._prune_and_sort(now_local)
        await self._async_save()
        return ev, True

    async def async_apply_advisor_checkin_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> tuple[dict[str, int], list[dict[str, Any]]]:
        """Atomically apply a batch of Advisor check-in `upsert`/`delete` actions.

        Validates every action against a working copy before mutating `self._events`
        or saving, raising `ValueError` on any invalid item.
        """
        if not self._loaded:
            await self.async_load()
        if not isinstance(actions, list) or not actions:
            raise ValueError("'actions' must be a non-empty list.")

        now_local = dt_util.as_local(now) if now is not None else dt_util.now()
        working = [copy.deepcopy(ev) for ev in self._events]
        counts = {"added": 0, "updated": 0, "deleted": 0}
        affected: list[dict[str, Any]] = []
        seeded = self._initial_checkin_seeded

        for idx, raw in enumerate(actions):
            if not isinstance(raw, dict):
                raise ValueError(f"actions[{idx}] must be an object.")
            action = str(raw.get("action") or "").strip().lower()
            if action == CrudAction.DELETE:
                uid = str(raw.get("uid") or "").strip()
                if not uid:
                    raise ValueError(
                        f"actions[{idx}]: 'uid' is required when action is 'delete'."
                    )
                existing_idx = next(
                    (
                        i
                        for i, ev in enumerate(working)
                        if ev.uid == uid and ev.is_advisor_checkin
                    ),
                    None,
                )
                if existing_idx is None:
                    raise ValueError(
                        f"actions[{idx}]: No Advisor check-in found with uid {uid!r}."
                    )
                removed = working.pop(existing_idx)
                counts["deleted"] += 1
                affected.append({"action": "delete", **removed.to_checkin_dict()})
                continue

            if action == AlmanacAction.UPSERT:
                summary = str(raw.get("summary") or "").strip()
                raw_start = raw.get("start")
                if not summary or not raw_start:
                    raise ValueError(
                        f"actions[{idx}]: 'summary' and 'start' are required for 'upsert'."
                    )
                norm_start, norm_end, norm_all_day = _normalize_event_times(
                    str(raw_start),
                    str(raw["end"]) if raw.get("end") else None,
                    bool(raw.get("all_day", True)),
                )
                clean_desc = str(raw.get("description") or "").strip()
                raw_topic = raw.get("advisor_topic")
                clean_topic = (
                    str(raw_topic).strip()
                    if isinstance(raw_topic, str) and raw_topic.strip()
                    else None
                )
                uid = str(raw.get("uid") or "").strip() or None
                if uid is not None:
                    target = next(
                        (
                            ev
                            for ev in working
                            if ev.uid == uid and ev.is_advisor_checkin
                        ),
                        None,
                    )
                    if target is None:
                        raise ValueError(
                            f"actions[{idx}]: Unknown advisor check-in uid {uid!r}."
                        )
                    old_start = target.start
                    target.summary = summary
                    target.description = clean_desc
                    target.start = norm_start
                    target.end = norm_end
                    target.all_day = norm_all_day
                    if raw_topic is not None:
                        target.advisor_topic = clean_topic
                    if norm_start != old_start and dt_util.as_utc(
                        target.start_dt()
                    ) > dt_util.as_utc(now_local):
                        target.notified_at = None
                    target.updated_at = now_local.isoformat()
                    counts["updated"] += 1
                    affected.append({"action": "update", **target.to_checkin_dict()})
                else:
                    ev = ButlerCalendarEvent(
                        uid=f"adv_{uuid.uuid4().hex[:12]}",
                        summary=summary,
                        description=clean_desc,
                        start=norm_start,
                        end=norm_end,
                        all_day=norm_all_day,
                        created_at=now_local.isoformat(),
                        updated_at=now_local.isoformat(),
                        kind=EventKind.ADVISOR_CHECKIN.value,
                        advisor_topic=clean_topic,
                    )
                    working.append(ev)
                    seeded = True
                    counts["added"] += 1
                    affected.append({"action": "add", **ev.to_checkin_dict()})
                continue

            raise ValueError(
                f"actions[{idx}]: Unknown advisor check-in action {action!r}."
            )

        self._events = working
        self._initial_checkin_seeded = seeded
        self._prune_and_sort(now_local)
        await self._async_save()
        return counts, affected

    async def async_mark_checkins_notified(
        self, uids: list[str], *, now_utc: datetime | None = None
    ) -> bool:
        """Stamp `notified_at` on due Advisor check-ins so notifications never re-fire."""
        ts = (now_utc or datetime.now(UTC)).astimezone(UTC).isoformat()
        target_set = set(uids)
        changed = False
        for ev in self._events:
            if ev.uid in target_set and ev.is_advisor_checkin and not ev.notified_at:
                ev.notified_at = ts
                changed = True
        if changed:
            await self._async_save()
        return changed

    def get_future_boundaries(
        self, now: datetime, *, horizon_days: int = 366
    ) -> list[tuple[datetime, str, ButlerCalendarEvent]]:
        """Return all future timed (utc_ts, phase, event) boundaries sorted chronologically."""
        now_utc = dt_util.as_utc(now)
        boundaries: list[tuple[datetime, str, ButlerCalendarEvent]] = []
        for ev in self.get_events_in_range(
            now_utc, now_utc + timedelta(days=horizon_days)
        ):
            if ev.all_day:
                continue
            try:
                s_utc = dt_util.as_utc(ev.start_dt())
                e_utc = dt_util.as_utc(ev.end_dt())
            except ValueError:
                continue
            for ts_utc, phase in (
                (s_utc, CalendarBoundaryPhase.START.value),
                (e_utc, CalendarBoundaryPhase.END.value),
            ):
                if ts_utc > now_utc:
                    boundaries.append((ts_utc, phase, ev))
        boundaries.sort(key=lambda item: (item[0], item[1], item[2].summary))
        return boundaries

    def get_next_boundaries(
        self, now: datetime
    ) -> tuple[datetime, list[tuple[str, ButlerCalendarEvent]]] | None:
        """Return the earliest future UTC timestamp and ALL (phase, event) boundaries at it."""
        boundaries = self.get_future_boundaries(now)
        if not boundaries:
            return None
        best_ts = boundaries[0][0]
        events_at_best = [
            (phase, ev) for ts_utc, phase, ev in boundaries if ts_utc == best_ts
        ]
        return best_ts, events_at_best

    def get_event(self, uid: str) -> ButlerCalendarEvent | None:
        """Return a master ButlerCalendarEvent by uid, or None if not found."""
        return next((ev for ev in self._events if ev.uid == uid), None)

    async def async_add_exdate(self, uid: str, exdate: str) -> bool:
        """Exclude a single date (YYYY-MM-DD) from a recurring ButlerCalendarEvent."""
        target = self.get_event(uid)
        if target is None or not target.rrule:
            return False
        day_str = exdate[:10]
        if day_str not in target.exdates:
            target.exdates.append(day_str)
            target.updated_at = dt_util.now().isoformat()
            await self._async_save()
            return True
        return False

    async def async_update_event_times(
        self,
        uid: str,
        *,
        start: str,
        end: str,
        all_day: bool,
        now: datetime | None = None,
    ) -> ButlerCalendarEvent | None:
        """Deterministically update an existing event's start/end/all_day without touching its curated description."""
        target = self.get_event(uid)
        if target is None:
            return None
        try:
            norm_start, norm_end, norm_all_day = _normalize_event_times(
                start, end, all_day
            )
        except ValueError:
            return None
        now_local = dt_util.as_local(now) if now is not None else dt_util.now()
        target.start = norm_start
        target.end = norm_end
        target.all_day = norm_all_day
        target.updated_at = now_local.isoformat()
        self._prune_and_sort(now_local)
        await self._async_save()
        return target

    async def async_upsert_external_event(
        self,
        *,
        existing_uid: str | None,
        summary: str,
        description: str,
        start: str,
        end: str,
        all_day: bool,
        spaces: dict[str, Any] | list[str] | None = None,
        people: dict[str, str] | None = None,
        playbook: str | None = None,
        rrule: str | None = None,
        source_calendar: str,
        source_event_key: str,
        source_summary: str | None = None,
        source_uid: str | None = None,
        valid_space_ids: set[str] | None = None,
        now: datetime | None = None,
    ) -> ButlerCalendarEvent | None:
        """Create or update a curated ButlerCalendarEvent linked to an external calendar event."""
        now_local = dt_util.as_local(now) if now is not None else dt_util.now()
        try:
            norm_start, norm_end, norm_all_day = _normalize_event_times(
                start, end, all_day
            )
        except ValueError:
            return None

        clean_spaces = normalize_event_spaces(spaces, valid_space_ids=valid_space_ids)
        clean_people = normalize_event_people(people)
        clean_pb = str(playbook).strip() if playbook else None
        clean_rrule = _normalize_rrule(rrule, norm_start, norm_all_day)
        clean_src_sum = str(source_summary).strip() if source_summary else None
        clean_src_uid = str(source_uid).strip() if source_uid else None

        target = self.get_event(existing_uid) if existing_uid else None
        if target is None:
            target = next(
                (ev for ev in self._events if ev.source_event_key == source_event_key),
                None,
            )

        if target is not None:
            target.summary = summary.strip() or target.summary
            target.description = description.strip()
            target.start = norm_start
            target.end = norm_end
            target.all_day = norm_all_day
            target.spaces = clean_spaces
            target.people = clean_people
            target.playbook = clean_pb
            if rrule is not None:
                target.rrule = clean_rrule
            target.source_calendar = source_calendar
            target.source_event_key = source_event_key
            if clean_src_sum:
                target.source_summary = clean_src_sum
            if clean_src_uid:
                target.source_uid = clean_src_uid
            target.updated_at = now_local.isoformat()
            ev = target
        else:
            ev = ButlerCalendarEvent(
                uid=f"ext_{uuid.uuid4().hex[:12]}",
                summary=summary.strip() or "Calendar Event",
                description=description.strip(),
                start=norm_start,
                end=norm_end,
                all_day=norm_all_day,
                spaces=clean_spaces,
                people=clean_people,
                created_at=now_local.isoformat(),
                updated_at=now_local.isoformat(),
                rrule=clean_rrule,
                playbook=clean_pb,
                source_calendar=source_calendar,
                source_event_key=source_event_key,
                source_summary=clean_src_sum,
                source_uid=clean_src_uid,
            )
            self._events.append(ev)

        self._prune_and_sort(now_local)
        await self._async_save()
        return ev

    async def async_delete_event(
        self,
        uid: str,
        *,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> bool:
        """Delete a calendar event (or a single occurrence when recurrence_id is provided)."""
        if recurrence_id and str(recurrence_range or "").upper() != "THISANDFUTURE":
            target = next((ev for ev in self._events if ev.uid == uid), None)
            if target is not None and target.rrule:
                if recurrence_id not in target.exdates:
                    target.exdates.append(recurrence_id)
                    target.updated_at = dt_util.now().isoformat()
                    await self._async_save()
                return True

        before = len(self._events)
        self._events = [ev for ev in self._events if ev.uid != uid]
        if len(self._events) == before:
            return False
        await self._async_save()
        return True

    async def async_apply_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        now: datetime | None = None,
        valid_space_ids: set[str] | None = None,
        question_links: dict[str, str] | None = None,
    ) -> tuple[dict[str, int], list[ButlerCalendarEvent]]:
        """Apply AI-proposed add/update/delete calendar actions and persist.

        Returns (counts_dict, affected_events).
        """
        now_dt = dt_util.as_local(now or dt_util.now())
        counts = {"added": 0, "updated": 0, "deleted": 0}
        affected: list[ButlerCalendarEvent] = []

        for raw in actions or []:
            if not isinstance(raw, dict):
                continue
            action = str(raw.get("action", CrudAction.ADD)).lower().strip()
            if action not in (CrudAction.ADD, CrudAction.UPDATE, CrudAction.DELETE):
                _LOGGER.warning("Ignoring unknown calendar action %r", action)
                continue

            if action == CrudAction.DELETE:
                uid = str(raw.get("uid", "")).strip()
                if uid:
                    before = len(self._events)
                    self._events = [ev for ev in self._events if ev.uid != uid]
                    if len(self._events) < before:
                        counts["deleted"] += 1
                continue

            summary = str(raw.get("summary", "")).strip()
            description = str(raw.get("description", "")).strip()
            raw_start = raw.get("start")
            if not summary or not raw_start:
                _LOGGER.warning(
                    "Skipping calendar %s action missing summary or start: %r",
                    action,
                    raw,
                )
                continue
            try:
                start_iso, end_iso, all_day = _normalize_event_times(
                    str(raw_start),
                    str(raw.get("end")) if raw.get("end") else None,
                    bool(raw.get("all_day", False)),
                )
            except ValueError as err:
                _LOGGER.warning("Skipping invalid calendar event %r: %s", summary, err)
                continue

            has_spaces_field = "spaces" in raw
            spaces = normalize_event_spaces(
                raw.get("spaces"),
                valid_space_ids=valid_space_ids,
            )
            has_people_field = "people" in raw
            people = normalize_event_people(raw.get("people"))

            rrule = _normalize_rrule(raw.get("rrule"), start_iso, all_day)
            raw_pb = raw.get("playbook")
            playbook = (
                str(raw_pb).strip()
                if isinstance(raw_pb, str) and raw_pb.strip()
                else None
            )

            if action == CrudAction.UPDATE:
                uid = str(raw.get("uid", "")).strip()
                existing = next((ev for ev in self._events if ev.uid == uid), None)
                if existing is None:
                    _LOGGER.warning(
                        "Skipping calendar update for unknown uid %r (%s)", uid, summary
                    )
                    continue
                old_start = existing.start
                existing.summary = summary
                if "description" in raw:
                    existing.description = description
                existing.start = start_iso
                existing.end = end_iso
                existing.all_day = all_day
                if has_spaces_field:
                    existing.spaces = spaces
                if has_people_field:
                    existing.people = people
                existing.rrule = rrule
                existing.playbook = playbook
                if (
                    existing.is_advisor_checkin
                    and start_iso != old_start
                    and dt_util.as_utc(existing.start_dt()) > dt_util.as_utc(now_dt)
                ):
                    existing.notified_at = None
                existing.updated_at = now_dt.isoformat()
                counts["updated"] += 1
                affected.append(existing)
                if question_links is not None and raw.get("question_id"):
                    question_links[str(raw["question_id"]).strip()] = existing.uid
                continue

            new_ev = ButlerCalendarEvent(
                uid=uuid.uuid4().hex[:12],
                summary=summary,
                description=description,
                start=start_iso,
                end=end_iso,
                all_day=all_day,
                spaces=spaces,
                people=people,
                created_at=now_dt.isoformat(),
                updated_at=now_dt.isoformat(),
                rrule=rrule,
                playbook=playbook,
            )
            self._events.append(new_ev)
            counts["added"] += 1
            affected.append(new_ev)
            if question_links is not None and raw.get("question_id"):
                question_links[str(raw["question_id"]).strip()] = new_ev.uid

        self._prune_and_sort(now_dt)
        if any(counts.values()):
            await self._async_save()
        return counts, affected
