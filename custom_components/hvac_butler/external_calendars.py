"""External HA calendar.* reader, deterministic diffing, and tracking store."""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import BUTLER_CALENDAR_ENTITY_ID, DOMAIN

_LOGGER = logging.getLogger(__name__)


def get_own_calendar_entity_ids(hass: HomeAssistant) -> set[str]:
    """Return all calendar entity IDs owned by HVAC Butler (including renamed/area-prefixed ones)."""
    owned: set[str] = {BUTLER_CALENDAR_ENTITY_ID}
    try:
        ent_reg = er.async_get(hass)
        for entry in ent_reg.entities.values():
            if entry.platform == DOMAIN and entry.domain == "calendar":
                owned.add(entry.entity_id)
    except Exception as err:  # noqa: BLE001 - defensive guard if registry unavailable
        _LOGGER.debug(
            "Entity registry unavailable when resolving own calendars: %s", err
        )
    return owned


EXTERNAL_STORAGE_VERSION = 1
EXTERNAL_STORAGE_KEY = f"{DOMAIN}.external_calendars"
EXTERNAL_RETENTION_DAYS = 2


class ExternalEventState(StrEnum):
    """Tracking state for an external calendar event occurrence."""

    IMPORTED = "imported"
    IGNORED = "ignored"
    NEEDS_CLARIFICATION = "needs_clarification"


def _compute_content_hash(summary: str, description: str, location: str) -> str:
    """Compute a deterministic hash of an event's semantic text (excluding start/end)."""
    raw = f"{summary.strip().lower()}\n{description.strip().lower()}\n{location.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_external_times(raw_start: Any, raw_end: Any) -> tuple[str, str, bool]:
    """Normalize start/end values returned by calendar.get_events."""
    tz = dt_util.DEFAULT_TIME_ZONE
    s_str = str(raw_start or "").strip()
    e_str = str(raw_end or "").strip()
    if not s_str:
        raise ValueError("Missing event start")

    is_date_only = len(s_str) == 10 and "T" not in s_str and " " not in s_str
    if is_date_only:
        s_date = date.fromisoformat(s_str[:10])
        if e_str:
            e_date = date.fromisoformat(e_str[:10])
            if e_date <= s_date:
                e_date = s_date + timedelta(days=1)
        else:
            e_date = s_date + timedelta(days=1)
        return s_date.isoformat(), e_date.isoformat(), True

    s_dt = dt_util.parse_datetime(s_str)
    if s_dt is None:
        s_date = date.fromisoformat(s_str[:10])
        return s_date.isoformat(), (s_date + timedelta(days=1)).isoformat(), True
    if s_dt.tzinfo is None:
        s_dt = s_dt.replace(tzinfo=tz)
    else:
        s_dt = dt_util.as_local(s_dt)

    e_dt = dt_util.parse_datetime(e_str) if e_str else None
    if e_dt is None:
        e_dt = dt_util.as_local(dt_util.as_utc(s_dt) + timedelta(hours=1))
    elif e_dt.tzinfo is None:
        e_dt = e_dt.replace(tzinfo=tz)
    else:
        e_dt = dt_util.as_local(e_dt)

    if dt_util.as_utc(e_dt) <= dt_util.as_utc(s_dt):
        e_dt = dt_util.as_local(dt_util.as_utc(s_dt) + timedelta(hours=1))
    return s_dt.isoformat(), e_dt.isoformat(), False


def _parse_dt(val: str, all_day: bool) -> datetime:
    """Parse stored start/end string into a timezone-aware local datetime."""
    tz = dt_util.DEFAULT_TIME_ZONE
    if all_day:
        return datetime.combine(date.fromisoformat(val[:10]), time.min, tzinfo=tz)
    parsed = dt_util.parse_datetime(val)
    if parsed is None:
        return datetime.combine(date.fromisoformat(val[:10]), time.min, tzinfo=tz)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return dt_util.as_local(parsed)


@dataclass(slots=True)
class FetchedExternalEvent:
    """Normalized external calendar occurrence returned by calendar.get_events."""

    event_key: str
    calendar_entity_id: str
    calendar_name: str
    summary: str
    description: str
    location: str
    start: str
    end: str
    all_day: bool
    content_hash: str
    source_uid: str = ""
    recurring: bool = False

    def start_dt(self) -> datetime:
        return _parse_dt(self.start, self.all_day)

    def end_dt(self) -> datetime:
        return _parse_dt(self.end, self.all_day)

    def to_triage_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "event_key": self.event_key,
            "calendar": self.calendar_name,
            "summary": self.summary,
            "start": self.start,
            "end": self.end,
            "all_day": self.all_day,
        }
        if self.recurring:
            data["recurring"] = True
        if self.description:
            data["description"] = self.description
        if self.location:
            data["location"] = self.location
        return data


@dataclass(slots=True)
class ExternalEventRecord:
    """Persisted tracking record for an external calendar occurrence."""

    event_key: str
    calendar_entity_id: str
    calendar_name: str
    summary: str
    description: str
    location: str
    start: str
    end: str
    all_day: bool
    content_hash: str
    state: str = ExternalEventState.IGNORED.value
    butler_event_uid: str | None = None
    question_id: str | None = None
    question: str | None = None
    recurring: bool = False
    source_uid: str = ""
    updated_at: str = ""

    def start_dt(self) -> datetime:
        return _parse_dt(self.start, self.all_day)

    def end_dt(self) -> datetime:
        return _parse_dt(self.end, self.all_day)

    def to_question_dict(self) -> dict[str, Any]:
        """Serialize a pending clarification question for WebSocket & briefing prompt."""
        data: dict[str, Any] = {
            "question_id": self.question_id or self.event_key,
            "event_key": self.event_key,
            "calendar": self.calendar_name,
            "calendar_entity_id": self.calendar_entity_id,
            "summary": self.summary,
            "start": self.start,
            "end": self.end,
            "all_day": self.all_day,
            "question": self.question or "",
        }
        if self.recurring:
            data["recurring"] = True
        if self.description:
            data["description"] = self.description
        if self.location:
            data["location"] = self.location
        return data


@dataclass(slots=True)
class ReconcileResult:
    """Deterministic diff result between fetched external events and tracked records."""

    needs_triage: list[tuple[FetchedExternalEvent, ExternalEventRecord | None]]
    time_updates: list[tuple[ExternalEventRecord, FetchedExternalEvent]]
    deleted_records: list[ExternalEventRecord]
    user_deleted_keys: list[str]
    rrule_exdates: list[tuple[str, str]]
    rrule_time_overrides: list[tuple[str, str, FetchedExternalEvent]]
    records_mutated: bool = False


def _series_identity(
    calendar_entity_id: str, source_uid: str, summary: str
) -> tuple[str, str]:
    """Return a stable per-calendar series key (preferring source_uid over summary)."""
    clean_uid = source_uid.strip()
    if clean_uid:
        return (calendar_entity_id, f"uid:{clean_uid}")
    return (calendar_entity_id, f"sum:{summary.strip().lower()}")


async def async_fetch_external_events(
    hass: HomeAssistant,
    calendar_eids: list[str],
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[list[FetchedExternalEvent], set[str]]:
    """Fetch upcoming events from configured read-only HA calendar.* entities.

    Returns (fetched_events, succeeded_calendar_eids). Calendars that fail or are
    unavailable are omitted from succeeded_calendar_eids so their tracked events
    are never falsely treated as deleted.
    """
    own_calendars = get_own_calendar_entity_ids(hass)
    clean_eids = [
        str(eid).strip()
        for eid in calendar_eids
        if eid and str(eid).strip() not in own_calendars
    ]
    if not clean_eids:
        return [], set()

    fetched: list[FetchedExternalEvent] = []
    succeeded: set[str] = set()

    for cal_eid in clean_eids:
        st = hass.states.get(cal_eid)
        cal_name = (
            str(st.attributes.get("friendly_name") or cal_eid)
            if st is not None
            else cal_eid
        )
        try:
            resp = await hass.services.async_call(
                "calendar",
                "get_events",
                {
                    "entity_id": cal_eid,
                    "start_date_time": start_dt.isoformat(),
                    "end_date_time": end_dt.isoformat(),
                },
                blocking=True,
                return_response=True,
            )
        except Exception as err:  # noqa: BLE001 - external calendar integrations may fail
            _LOGGER.debug("Failed to fetch events from %s: %s", cal_eid, err)
            continue

        if not isinstance(resp, dict):
            continue
        cal_data = resp.get(cal_eid)
        if not isinstance(cal_data, dict):
            continue
        raw_events = cal_data.get("events")
        if not isinstance(raw_events, list):
            continue

        succeeded.add(cal_eid)
        for raw in raw_events:
            if not isinstance(raw, dict):
                continue
            summary = str(raw.get("summary") or "").strip()
            if not summary:
                continue
            try:
                norm_start, norm_end, all_day = _normalize_external_times(
                    raw.get("start"), raw.get("end")
                )
            except ValueError:
                continue

            description = str(raw.get("description") or "").strip()
            location = str(raw.get("location") or "").strip()
            raw_uid = str(raw.get("uid") or "").strip()
            raw_rec_id = str(raw.get("recurrence_id") or "").strip()

            if raw_uid:
                rec_suffix = raw_rec_id or norm_start[:10]
                event_key = f"{cal_eid}::uid::{raw_uid}::{rec_suffix}"
            else:
                slug = hashlib.sha256(
                    f"{summary.lower()}::{norm_start[:10]}".encode()
                ).hexdigest()[:14]
                event_key = f"{cal_eid}::title::{slug}"

            fetched.append(
                FetchedExternalEvent(
                    event_key=event_key,
                    calendar_entity_id=cal_eid,
                    calendar_name=cal_name,
                    summary=summary,
                    description=description,
                    location=location,
                    start=norm_start,
                    end=norm_end,
                    all_day=all_day,
                    content_hash=_compute_content_hash(summary, description, location),
                    source_uid=raw_uid,
                    recurring=bool(raw_rec_id),
                )
            )

    fetched.sort(key=lambda e: (dt_util.as_utc(e.start_dt()), e.summary))
    return fetched, succeeded


def mark_recurring_events(
    target_events: list[FetchedExternalEvent],
    lookahead_events: list[FetchedExternalEvent],
    existing_records: dict[str, ExternalEventRecord],
) -> None:
    """Mark events as recurring when they repeat across the lookahead window or history."""
    uid_keys: dict[tuple[str, str], set[str]] = {}
    title_keys: dict[tuple[str, str], set[str]] = {}

    for ev in lookahead_events:
        if ev.source_uid:
            uid_keys.setdefault((ev.calendar_entity_id, ev.source_uid), set()).add(
                ev.event_key
            )
        title_keys.setdefault(
            (ev.calendar_entity_id, ev.summary.strip().lower()), set()
        ).add(ev.event_key)

    for rec in existing_records.values():
        title_keys.setdefault(
            (rec.calendar_entity_id, rec.summary.strip().lower()), set()
        ).add(rec.event_key)

    for ev in target_events:
        if ev.recurring:
            continue
        if (
            ev.source_uid
            and len(uid_keys.get((ev.calendar_entity_id, ev.source_uid), ())) > 1
        ):
            ev.recurring = True
            continue
        if (
            len(title_keys.get((ev.calendar_entity_id, ev.summary.strip().lower()), ()))
            > 1
        ):
            ev.recurring = True


class ExternalCalendarStore:
    """HA Store-backed tracker for external calendar events and pending questions."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, EXTERNAL_STORAGE_VERSION, EXTERNAL_STORAGE_KEY
        )
        self._records: dict[str, ExternalEventRecord] = {}
        self.dashboard_path: str | None = None
        self._loaded = False

    async def async_load(self) -> None:
        """Load persisted external tracking records and prune expired entries."""
        if self._loaded:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - defensive storage guard
            _LOGGER.warning("Failed to load external calendar store: %s", err)
            data = None

        records: dict[str, ExternalEventRecord] = {}
        if isinstance(data, dict):
            raw_path = data.get("dashboard_path")
            if isinstance(raw_path, str) and raw_path.startswith("/"):
                self.dashboard_path = raw_path
            for raw in data.get("records") or []:
                if not isinstance(raw, dict) or not raw.get("event_key"):
                    continue
                try:
                    rec = ExternalEventRecord(
                        event_key=str(raw["event_key"]),
                        calendar_entity_id=str(raw["calendar_entity_id"]),
                        calendar_name=str(
                            raw.get("calendar_name") or raw["calendar_entity_id"]
                        ),
                        summary=str(raw["summary"]),
                        description=str(raw.get("description") or ""),
                        location=str(raw.get("location") or ""),
                        start=str(raw["start"]),
                        end=str(raw["end"]),
                        all_day=bool(raw.get("all_day", False)),
                        content_hash=str(raw.get("content_hash") or ""),
                        state=str(raw.get("state") or ExternalEventState.IGNORED.value),
                        butler_event_uid=(
                            str(raw["butler_event_uid"])
                            if raw.get("butler_event_uid")
                            else None
                        ),
                        question_id=(
                            str(raw["question_id"]) if raw.get("question_id") else None
                        ),
                        question=(
                            str(raw["question"]) if raw.get("question") else None
                        ),
                        recurring=bool(raw.get("recurring", False)),
                        source_uid=str(raw.get("source_uid") or ""),
                        updated_at=str(raw.get("updated_at") or ""),
                    )
                    records[rec.event_key] = rec
                except (KeyError, ValueError, TypeError):
                    continue

        self._records = records
        self._prune(datetime.now(UTC))
        self._loaded = True

    def _prune(self, now: datetime) -> None:
        cutoff_utc = dt_util.as_utc(now) - timedelta(days=EXTERNAL_RETENTION_DAYS)
        keep: dict[str, ExternalEventRecord] = {}
        for key, rec in self._records.items():
            try:
                if dt_util.as_utc(rec.end_dt()) >= cutoff_utc:
                    keep[key] = rec
            except ValueError:
                continue
        self._records = keep

    async def async_save(self) -> None:
        """Persist current tracking records to HA storage."""
        try:
            await self._store.async_save(
                {
                    "dashboard_path": self.dashboard_path,
                    "records": [asdict(r) for r in self._records.values()],
                }
            )
        except Exception as err:  # noqa: BLE001 - defensive storage guard
            _LOGGER.warning("Failed to save external calendar store: %s", err)

    async def async_set_dashboard_path(self, path: str) -> None:
        """Remember the last Lovelace dashboard path where hvac-butler-card was opened."""
        clean = str(path or "").strip()
        if not clean.startswith("/") or clean == self.dashboard_path:
            return
        self.dashboard_path = clean
        await self.async_save()

    @property
    def records(self) -> dict[str, ExternalEventRecord]:
        return self._records

    def get_record(self, event_key: str) -> ExternalEventRecord | None:
        return self._records.get(event_key)

    def get_by_question_id(self, question_id: str) -> ExternalEventRecord | None:
        for rec in self._records.values():
            if rec.question_id == question_id or rec.event_key == question_id:
                return rec
        return None

    def get_pending_questions(self, now: datetime) -> list[ExternalEventRecord]:
        """Return active needs_clarification records sorted soonest-first."""
        now_utc = dt_util.as_utc(now)
        pending: list[ExternalEventRecord] = []
        for rec in self._records.values():
            if rec.state != ExternalEventState.NEEDS_CLARIFICATION.value:
                continue
            try:
                if dt_util.as_utc(rec.end_dt()) > now_utc:
                    pending.append(rec)
            except ValueError:
                continue
        pending.sort(key=lambda r: (dt_util.as_utc(r.start_dt()), r.summary))
        return pending

    def get_urgent_questions(
        self, now: datetime, *, hours: int = 48
    ) -> list[ExternalEventRecord]:
        """Return pending questions starting within `hours` from now."""
        horizon_utc = dt_util.as_utc(now) + timedelta(hours=hours)
        return [
            rec
            for rec in self.get_pending_questions(now)
            if dt_util.as_utc(rec.start_dt()) <= horizon_utc
        ]

    def reconcile(
        self,
        *,
        fetched: list[FetchedExternalEvent],
        succeeded_calendars: set[str],
        window_start: datetime,
        window_end: datetime,
        existing_butler_uids: set[str],
        butler_rrule_events: list[Any] | None = None,
    ) -> ReconcileResult:
        """Compute deterministic diff between fetched events and tracked records."""
        w_start = dt_util.as_utc(window_start)
        w_end = dt_util.as_utc(window_end)

        # 1. Detect user-deleted Butler calendar events -> flip tracker to IGNORED
        user_deleted_keys: list[str] = []
        for key, rec in self._records.items():
            if (
                rec.state == ExternalEventState.IMPORTED.value
                and rec.butler_event_uid
                and rec.butler_event_uid not in existing_butler_uids
            ):
                rec.state = ExternalEventState.IGNORED.value
                rec.butler_event_uid = None
                user_deleted_keys.append(key)

        fetched_by_key = {ev.event_key: ev for ev in fetched}
        rrule_uids = {
            ev.uid for ev in (butler_rrule_events or []) if getattr(ev, "rrule", None)
        }
        rrule_exdates: list[tuple[str, str]] = []
        rrule_time_overrides: list[tuple[str, str, FetchedExternalEvent]] = []
        handled_by_rrule: set[str] = set()
        records_mutated = False

        # 1b. Reconcile recurring (rrule) Butler events against live external occurrences
        for b_ev in butler_rrule_events or []:
            if not getattr(b_ev, "rrule", None):
                continue
            src_cal = getattr(b_ev, "source_calendar", None)
            if src_cal and src_cal not in succeeded_calendars:
                continue
            src_uid = str(getattr(b_ev, "source_uid", "") or "").strip()
            src_sum = str(getattr(b_ev, "source_summary", "") or "").strip().lower()
            b_sum = str(getattr(b_ev, "summary", "") or "").strip().lower()
            try:
                occurrences = b_ev.expand_occurrences(w_start, w_end)
            except ValueError:
                continue

            for occ in occurrences:
                occ_date = occ.start[:10]
                matched_ev: FetchedExternalEvent | None = None
                for ev in fetched:
                    if ev.start[:10] != occ_date:
                        continue
                    if src_cal:
                        if ev.calendar_entity_id != src_cal:
                            continue
                    elif ev.calendar_entity_id not in succeeded_calendars:
                        continue
                    ev_sum = ev.summary.strip().lower()
                    if src_cal:
                        matches = (
                            (bool(src_uid) and ev.source_uid == src_uid)
                            or (bool(src_sum) and ev_sum == src_sum)
                            or (not src_sum and bool(ev_sum) and ev_sum in b_sum)
                        )
                    else:
                        # Unlinked manual rrule events require exact UID or exact title match
                        matches = (
                            (bool(src_uid) and ev.source_uid == src_uid)
                            or (bool(src_sum) and ev_sum == src_sum)
                            or (bool(ev_sum) and ev_sum == b_sum)
                        )
                    if matches:
                        matched_ev = ev
                        break

                if matched_ev is None:
                    # Only cancel occurrences via exdates for source-linked series
                    if src_cal:
                        rrule_exdates.append((b_ev.uid, occ_date))
                    continue

                same_time = (
                    matched_ev.start == occ.start
                    and matched_ev.end == occ.end
                    and matched_ev.all_day == occ.all_day
                )
                if matched_ev.event_key in self._records:
                    rec = self._records[matched_ev.event_key]
                    if rec.state == ExternalEventState.NEEDS_CLARIFICATION.value:
                        handled_by_rrule.add(matched_ev.event_key)
                        records_mutated = True
                        if same_time:
                            self.upsert_record(
                                matched_ev,
                                state=ExternalEventState.IMPORTED,
                                butler_event_uid=b_ev.uid,
                            )
                        else:
                            rrule_time_overrides.append(
                                (b_ev.uid, occ_date, matched_ev)
                            )
                        continue
                    if (
                        rec.butler_event_uid == b_ev.uid
                        and matched_ev.content_hash == rec.content_hash
                        and not same_time
                    ):
                        handled_by_rrule.add(matched_ev.event_key)
                        rrule_time_overrides.append((b_ev.uid, occ_date, matched_ev))
                    continue

                handled_by_rrule.add(matched_ev.event_key)
                records_mutated = True
                if same_time:
                    self.upsert_record(
                        matched_ev,
                        state=ExternalEventState.IMPORTED,
                        butler_event_uid=b_ev.uid,
                    )
                else:
                    rrule_time_overrides.append((b_ev.uid, occ_date, matched_ev))

        # Pre-index already-ignored and currently-pending recurring series by (cal, uid|summary, content_hash)
        ignored_series: set[tuple[str, str, str]] = set()
        pending_series: set[tuple[str, str, str]] = set()
        for existing_rec in self._records.values():
            s_cal, s_key = _series_identity(
                existing_rec.calendar_entity_id,
                existing_rec.source_uid,
                existing_rec.summary,
            )
            sig = (s_cal, s_key, existing_rec.content_hash)
            if existing_rec.state == ExternalEventState.IGNORED.value:
                ignored_series.add(sig)
            elif existing_rec.state == ExternalEventState.NEEDS_CLARIFICATION.value:
                pending_series.add(sig)

        needs_triage: list[tuple[FetchedExternalEvent, ExternalEventRecord | None]] = []
        time_updates: list[tuple[ExternalEventRecord, FetchedExternalEvent]] = []
        queued_triage_series: set[tuple[str, str, str]] = set()

        # 2. Classify each fetched event against existing records
        for ev in fetched:
            if ev.event_key in handled_by_rrule:
                continue
            rec = self._records.get(ev.event_key)
            if rec is None:
                s_cal, s_key = _series_identity(
                    ev.calendar_entity_id, ev.source_uid, ev.summary
                )
                sig = (s_cal, s_key, ev.content_hash)
                if sig in ignored_series:
                    # Future occurrence of an already-ignored series with identical content -> 0 AI calls
                    self.upsert_record(ev, state=ExternalEventState.IGNORED)
                    records_mutated = True
                    continue
                if ev.recurring and (
                    sig in pending_series or sig in queued_triage_series
                ):
                    # Avoid spawning duplicate questions for sibling occurrences of the same series
                    continue
                if ev.recurring:
                    queued_triage_series.add(sig)
                needs_triage.append((ev, None))
                continue

            content_changed = ev.content_hash != rec.content_hash
            time_changed = (
                ev.start != rec.start or ev.end != rec.end or ev.all_day != rec.all_day
            )

            if content_changed:
                # Summary, description, or location changed -> re-invoke AI triage!
                needs_triage.append((ev, rec))
            elif time_changed:
                # Only start/end changed -> deterministic sync (0 AI calls)
                rec.start = ev.start
                rec.end = ev.end
                rec.all_day = ev.all_day
                if (
                    rec.state == ExternalEventState.IMPORTED.value
                    and rec.butler_event_uid
                    and rec.butler_event_uid not in rrule_uids
                ):
                    time_updates.append((rec, ev))

        # 3. Detect source deletions for successfully fetched calendars inside the window
        deleted_records: list[ExternalEventRecord] = []
        for key, rec in list(self._records.items()):
            if rec.calendar_entity_id not in succeeded_calendars:
                continue
            if key in fetched_by_key:
                continue
            try:
                if (
                    dt_util.as_utc(rec.end_dt()) > w_start
                    and dt_util.as_utc(rec.start_dt()) < w_end
                ):
                    # Never delete an entire rrule master series for a single missing occurrence;
                    # step 1b already added that date to rrule_exdates.
                    if rec.butler_event_uid not in rrule_uids:
                        deleted_records.append(rec)
                    self._records.pop(key, None)
            except ValueError:
                continue

        return ReconcileResult(
            needs_triage=needs_triage,
            time_updates=time_updates,
            deleted_records=deleted_records,
            user_deleted_keys=user_deleted_keys,
            rrule_exdates=rrule_exdates,
            rrule_time_overrides=rrule_time_overrides,
            records_mutated=records_mutated,
        )

    def upsert_record(
        self,
        ev: FetchedExternalEvent,
        *,
        state: ExternalEventState,
        butler_event_uid: str | None = None,
        question: str | None = None,
        now: datetime | None = None,
    ) -> ExternalEventRecord:
        """Create or update a tracked record after triage."""
        existing = self._records.get(ev.event_key)
        q_id = (
            (
                existing.question_id
                if existing and existing.question_id
                else f"q_{uuid.uuid4().hex[:10]}"
            )
            if state == ExternalEventState.NEEDS_CLARIFICATION
            else None
        )
        rec = ExternalEventRecord(
            event_key=ev.event_key,
            calendar_entity_id=ev.calendar_entity_id,
            calendar_name=ev.calendar_name,
            summary=ev.summary,
            description=ev.description,
            location=ev.location,
            start=ev.start,
            end=ev.end,
            all_day=ev.all_day,
            content_hash=ev.content_hash,
            state=state.value,
            butler_event_uid=butler_event_uid
            if state == ExternalEventState.IMPORTED
            else None,
            question_id=q_id,
            question=question.strip()
            if (question and state == ExternalEventState.NEEDS_CLARIFICATION)
            else None,
            recurring=ev.recurring,
            source_uid=ev.source_uid,
            updated_at=(now or dt_util.now()).isoformat(),
        )
        self._records[ev.event_key] = rec
        return rec

    def resolve_question(
        self,
        question_id: str,
        *,
        resolution: ExternalEventState,
        butler_event_uid: str | None = None,
        now: datetime | None = None,
    ) -> ExternalEventRecord | None:
        """Resolve a pending clarification question (and sibling recurring occurrences) to IMPORTED or IGNORED."""
        rec = self.get_by_question_id(question_id)
        if rec is None:
            return None
        now_iso = (now or dt_util.now()).isoformat()
        target_uid = (
            butler_event_uid if resolution == ExternalEventState.IMPORTED else None
        )
        target_series = _series_identity(
            rec.calendar_entity_id, rec.source_uid, rec.summary
        )

        for candidate in self._records.values():
            if candidate is rec or (
                candidate.state == ExternalEventState.NEEDS_CLARIFICATION.value
                and _series_identity(
                    candidate.calendar_entity_id,
                    candidate.source_uid,
                    candidate.summary,
                )
                == target_series
            ):
                candidate.state = resolution.value
                candidate.butler_event_uid = target_uid
                candidate.question_id = None
                candidate.question = None
                candidate.updated_at = now_iso
        return rec
