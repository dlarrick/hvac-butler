"""Persisted rolling activity journal for HVAC Butler."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN, JournalKind
from .store_utils import JsonStoreBase

_LOGGER = logging.getLogger(__name__)

JOURNAL_STORAGE_VERSION = 1
JOURNAL_STORAGE_KEY = f"{DOMAIN}.journal"
JOURNAL_EVENT_SCHEMA_VERSION = 1
JOURNAL_MAX_ENTRIES = 500
JOURNAL_MAX_BRIEFINGS = 50
JOURNAL_RETENTION_DAYS = 7


class HvacButlerJournal(JsonStoreBase):
    """Rolling persisted log of Butler nightly plans, intraday evaluations, and Call Butler briefings."""

    _store_log_name = "HVAC Butler journal"

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        max_entries: int = JOURNAL_MAX_ENTRIES,
        max_briefings: int = JOURNAL_MAX_BRIEFINGS,
        retention_days: int = JOURNAL_RETENTION_DAYS,
    ) -> None:
        super().__init__(hass, JOURNAL_STORAGE_VERSION, JOURNAL_STORAGE_KEY)
        self._max_entries = max_entries
        self._max_briefings = max_briefings
        self._retention_days = retention_days
        self._entries: list[dict[str, Any]] = []
        self._briefings: list[dict[str, Any]] = []

    @property
    def entries(self) -> list[dict[str, Any]]:
        """Return all currently retained journal entries (newest first)."""
        return list(self._entries)

    @property
    def briefings(self) -> list[dict[str, Any]]:
        """Return all currently retained Call Butler briefing logs (newest first)."""
        return list(self._briefings)

    def _load_from_data(self, data: dict[str, Any] | None) -> None:
        if isinstance(data, dict):
            raw_entries = data.get("entries")
            raw_briefings = data.get("briefings")
            self._entries = (
                [e for e in raw_entries if isinstance(e, dict)]
                if isinstance(raw_entries, list)
                else []
            )
            self._briefings = (
                [b for b in raw_briefings if isinstance(b, dict)]
                if isinstance(raw_briefings, list)
                else []
            )
            self._prune()
        else:
            self._entries = []
            self._briefings = []

    def _dump_to_data(self) -> dict[str, Any]:
        return {
            "entries": list(self._entries),
            "briefings": list(self._briefings),
        }

    def _prune_list(
        self, items: list[dict[str, Any]], max_count: int
    ) -> list[dict[str, Any]]:
        """Drop records older than retention_days and cap total count."""
        cutoff_utc = datetime.now(UTC) - timedelta(days=self._retention_days)
        kept: list[dict[str, Any]] = []
        for entry in items:
            ts_raw = entry.get("timestamp")
            if isinstance(ts_raw, str):
                parsed = dt_util.parse_datetime(ts_raw)
                if parsed is not None:
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                    if dt_util.as_utc(parsed) < cutoff_utc:
                        continue
            kept.append(entry)
        return kept[:max_count]

    def _prune(self) -> None:
        """Drop entries and briefings older than retention_days and enforce caps."""
        self._entries = self._prune_list(self._entries, self._max_entries)
        self._briefings = self._prune_list(self._briefings, self._max_briefings)

    async def async_append(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Append a versioned event record (newest first), prune, and persist."""
        async with self._lock:
            await self._async_ensure_loaded_locked()
            now_iso = dt_util.now().isoformat()
            record: dict[str, Any] = {
                "schema_version": JOURNAL_EVENT_SCHEMA_VERSION,
                "id": entry.get("id") or f"{now_iso}_{uuid.uuid4().hex[:8]}",
                "timestamp": entry.get("timestamp") or now_iso,
                **{
                    k: v
                    for k, v in entry.items()
                    if k not in ("schema_version", "id", "timestamp")
                },
            }
            self._entries.insert(0, record)
            self._prune()
            await self._async_save()
            return record

    async def async_record_briefing(self, briefing: dict[str, Any]) -> dict[str, Any]:
        """Record or update a Call Butler conversation session (newest first) and persist."""
        async with self._lock:
            await self._async_ensure_loaded_locked()
            now_iso = dt_util.now().isoformat()
            session_id = (
                str(briefing.get("session_id") or "").strip() or uuid.uuid4().hex[:12]
            )
            record: dict[str, Any] = {
                "session_id": session_id,
                "timestamp": briefing.get("timestamp") or now_iso,
                **{
                    k: v
                    for k, v in briefing.items()
                    if k not in ("session_id", "timestamp")
                },
            }
            self._briefings = [
                b for b in self._briefings if b.get("session_id") != session_id
            ]
            self._briefings.insert(0, record)
            self._prune()
            await self._async_save()
            return record

    def get_briefings(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Return newest-first retained Call Butler conversation records."""
        self._prune()
        if limit is not None:
            clamped = max(1, min(int(limit), self._max_briefings))
            return list(self._briefings[:clamped])
        return list(self._briefings[: self._max_briefings])

    def get_entries(
        self,
        *,
        space_id: str | None = None,
        days: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return newest-first journal entries filtered by optional time window and space."""
        self._prune()
        entries = list(self._entries)

        if days is not None:
            window_days = max(1, min(int(days), self._retention_days))
            cutoff_utc = datetime.now(UTC) - timedelta(days=window_days)
            windowed: list[dict[str, Any]] = []
            for entry in entries:
                ts_raw = entry.get("timestamp")
                if isinstance(ts_raw, str):
                    parsed = dt_util.parse_datetime(ts_raw)
                    if parsed is not None:
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                        if dt_util.as_utc(parsed) < cutoff_utc:
                            continue
                windowed.append(entry)
            entries = windowed

        if space_id:
            entries = [
                e
                for e in entries
                if isinstance(e.get("spaces"), dict) and space_id in e["spaces"]
            ]

        if limit is not None:
            clamped_limit = max(1, min(int(limit), self._max_entries))
            return entries[:clamped_limit]

        return entries[: self._max_entries]

    def get_latest_plan(self, *, space_id: str | None = None) -> dict[str, Any] | None:
        """Return the most recent 'plan' keyframe entry in the retained journal."""
        self._prune()
        for entry in self._entries:
            if entry.get("kind") != JournalKind.PLAN:
                continue
            if space_id and not (
                isinstance(entry.get("spaces"), dict) and space_id in entry["spaces"]
            ):
                continue
            return entry
        return None

    def get_recent_context_since_keyframe(
        self,
        *,
        target_space_ids: list[str] | None = None,
        max_entries: int = 20,
    ) -> list[dict[str, Any]]:
        """Return compact chronological short-term memory back to the latest Plan keyframe.

        Includes cross-space events by default; only filters to target_space_ids if
        the slice since the last Plan keyframe exceeds max_entries.
        """
        self._prune()
        if not self._entries:
            return []

        # Collect newest-first entries back to and including the most recent 'plan' keyframe,
        # skipping unchanged no-op intraday checks so they don't create an AI echo chamber.
        since_keyframe: list[dict[str, Any]] = []
        for entry in self._entries:
            if entry.get("kind") == JournalKind.PLAN:
                since_keyframe.append(entry)
                break
            raw_spaces = entry.get("spaces")
            if isinstance(raw_spaces, dict) and any(
                isinstance(rec, dict)
                and (
                    bool(rec.get("changed"))
                    or bool((rec.get("comfort_boost") or {}).get("applied"))
                )
                for rec in raw_spaces.values()
            ):
                since_keyframe.append(entry)

        # Fallback: only filter to target_space_ids if we exceed max_entries
        if len(since_keyframe) > max_entries and target_space_ids:
            target_set = set(target_space_ids)
            since_keyframe = [
                e
                for e in since_keyframe
                if e.get("kind") == JournalKind.PLAN
                or (
                    isinstance(e.get("spaces"), dict)
                    and bool(target_set.intersection(e["spaces"].keys()))
                )
            ]

        if len(since_keyframe) > max_entries:
            # Preserve the oldest entry if it's the Plan keyframe, plus the most recent entries
            if since_keyframe[-1].get("kind") == JournalKind.PLAN:
                since_keyframe = [
                    *since_keyframe[: max_entries - 1],
                    since_keyframe[-1],
                ]
            else:
                since_keyframe = since_keyframe[:max_entries]

        compact: list[dict[str, Any]] = []
        for entry in reversed(since_keyframe):
            is_plan = entry.get("kind") == JournalKind.PLAN
            spaces_compact: dict[str, dict[str, Any]] = {}
            raw_spaces = entry.get("spaces")
            if isinstance(raw_spaces, dict):
                for s_id, rec in raw_spaces.items():
                    if not isinstance(rec, dict):
                        continue
                    changed = bool(rec.get("changed", False))
                    boost_applied = bool(
                        (rec.get("comfort_boost") or {}).get("applied")
                    )
                    ov_applied = any(
                        isinstance(ov, dict) and ov.get("applied")
                        for ov in (rec.get("room_overrides") or [])
                    )
                    if not is_plan and not (changed or boost_applied or ov_applied):
                        continue
                    item: dict[str, Any] = {
                        "changed": changed,
                        "summary": str(rec.get("summary") or ""),
                    }
                    if rec.get("comfort_boost"):
                        item["comfort_boost"] = rec["comfort_boost"]
                    if ov_applied:
                        item["room_overrides"] = [
                            ov
                            for ov in (rec.get("room_overrides") or [])
                            if isinstance(ov, dict) and ov.get("applied")
                        ]
                    spaces_compact[s_id] = item
            record: dict[str, Any] = {
                "timestamp": entry.get("timestamp"),
                "kind": entry.get("kind"),
                "trigger": entry.get("trigger"),
                "spaces": spaces_compact,
            }
            if is_plan and isinstance(entry.get("weather_snapshot"), dict):
                ws = entry["weather_snapshot"]
                compact_ws: dict[str, Any] = {}
                if ws.get("periods"):
                    compact_ws["periods"] = ws["periods"]
                if ws.get("tomorrow_daily"):
                    compact_ws["tomorrow_daily"] = ws["tomorrow_daily"]
                if compact_ws:
                    record["weather_snapshot"] = compact_ws
            compact.append(record)
        return compact
