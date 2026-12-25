"""HA Store-backed co-managed House Almanac for durable structural & historical reference.

The House Almanac ("the ledger on the library shelf") stores named plain-Markdown
entries covering architectural layout, sensor placement rationale, equipment notes,
seasonal habits, dated calibration logs, and schedule design rationale.

It is strictly separated from Butler's Notebook ("the Little Black Book"):
- Never injected into Nightly Macro-Planner or Intraday Plan-Revision prompts.
- Call Butler (`general` mode) sees only a compact index (`[{slug, title, summary}]`)
  and fetches full entries on demand via `get_almanac_entries(slugs)`.
- Co-managed by Tier-4 External AI (via `hvac_butler__update_almanac`) and Call
  Butler (via `almanac_actions`) using shared `asyncio.Lock`-protected whole-entry
  writes.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, AlmanacAction, AlmanacActor

_LOGGER = logging.getLogger(__name__)

ALMANAC_STORAGE_VERSION = 1
ALMANAC_STORAGE_KEY = f"{DOMAIN}.house_almanac"
ALMANAC_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
MAX_ALMANAC_ENTRIES = 50
MAX_ALMANAC_TITLE_CHARS = 120
MAX_ALMANAC_SUMMARY_CHARS = 240
MAX_ALMANAC_CONTENT_CHARS = 16_000


def normalize_almanac_slug(raw: Any) -> str | None:
    """Validate an Almanac entry slug (`^[a-z0-9][a-z0-9_-]{0,63}$`)."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned or not ALMANAC_SLUG_RE.fullmatch(cleaned):
        return None
    return cleaned


@dataclass(slots=True)
class AlmanacEntry:
    """Single named plain-Markdown reference entry in the House Almanac."""

    slug: str
    title: str
    summary: str
    content: str
    updated_at: str = ""
    updated_by: str = AlmanacActor.MCP.value

    def to_index_dict(self) -> dict[str, str]:
        """Return compact index metadata for Call Butler (omits full Markdown content)."""
        return {
            "slug": self.slug,
            "title": self.title,
            "summary": self.summary,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize full entry for MCP snapshots, Call Butler reads, and storage."""
        return asdict(self)

    @classmethod
    def from_storage_dict(cls, raw: Any) -> AlmanacEntry | None:
        """Deserialize defensively from persisted HA Store payload."""
        if not isinstance(raw, dict):
            return None
        slug = normalize_almanac_slug(raw.get("slug"))
        title = str(raw.get("title") or "").strip()[:MAX_ALMANAC_TITLE_CHARS]
        summary = str(raw.get("summary") or "").strip()[:MAX_ALMANAC_SUMMARY_CHARS]
        content = str(raw.get("content") or "").strip()[:MAX_ALMANAC_CONTENT_CHARS]
        if not slug or not title or not content:
            return None
        if not summary:
            first_line = next(
                (ln.strip("# -*\t") for ln in content.splitlines() if ln.strip()),
                title,
            )
            summary = first_line[:MAX_ALMANAC_SUMMARY_CHARS]
        raw_actor = str(raw.get("updated_by") or AlmanacActor.MCP.value).strip().lower()
        updated_by = (
            raw_actor
            if raw_actor in {a.value for a in AlmanacActor}
            else AlmanacActor.MCP.value
        )
        return cls(
            slug=slug,
            title=title,
            summary=summary,
            content=content,
            updated_at=str(raw.get("updated_at") or ""),
            updated_by=updated_by,
        )


class HouseAlmanacStore:
    """Lock-protected HA Store managing named plain-Markdown House Almanac entries."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, ALMANAC_STORAGE_VERSION, ALMANAC_STORAGE_KEY
        )
        self._entries: dict[str, AlmanacEntry] = {}
        self._loaded = False
        self._lock = asyncio.Lock()

    @property
    def entries(self) -> list[AlmanacEntry]:
        """Return all persisted Almanac entries sorted by slug."""
        return [self._entries[k] for k in sorted(self._entries)]

    async def _async_ensure_loaded_locked(self) -> None:
        """Load persisted entries while holding `self._lock` if not yet loaded."""
        if self._loaded:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # noqa: BLE001  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to load HVAC Butler House Almanac: %s", err)
            data = None

        loaded: dict[str, AlmanacEntry] = {}
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            for raw in data["entries"]:
                entry = AlmanacEntry.from_storage_dict(raw)
                if entry is not None:
                    loaded[entry.slug] = entry
        self._entries = loaded
        self._loaded = True

    async def async_load(self) -> None:
        """Load House Almanac entries from HA storage."""
        async with self._lock:
            await self._async_ensure_loaded_locked()

    async def _async_save_locked(self) -> None:
        """Persist current entries while holding `self._lock`."""
        try:
            await self._store.async_save(
                {"entries": [e.to_dict() for e in self.entries]}
            )
        except Exception as err:  # noqa: BLE001  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to save HVAC Butler House Almanac: %s", err)

    def get_entry(self, slug: str) -> AlmanacEntry | None:
        """Return a single Almanac entry by slug, or None."""
        norm = normalize_almanac_slug(slug)
        return self._entries.get(norm) if norm else None

    def get_index(self) -> list[dict[str, str]]:
        """Return compact `[{slug, title, summary}]` index for Call Butler."""
        return [e.to_index_dict() for e in self.entries]

    def get_entries_batch(
        self, slugs: list[str]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Fetch multiple entries in a single call, returning `(found, missing_slugs)`."""
        found: list[dict[str, Any]] = []
        missing: list[str] = []
        seen: set[str] = set()
        for raw_slug in slugs:
            norm = normalize_almanac_slug(raw_slug)
            key = norm or str(raw_slug).strip()
            if not key or key in seen:
                continue
            seen.add(key)
            entry = self._entries.get(norm) if norm else None
            if entry is not None:
                found.append(entry.to_dict())
            else:
                missing.append(key)
        return found, missing

    def format_markdown(self) -> str:
        """Render the full House Almanac as clean Markdown for a Home Assistant Markdown card."""
        entries = self.entries
        if not entries:
            return (
                "*No House Almanac entries yet. Connect an external AI via Home Assistant "
                "MCP for a House Tour, or share lasting home details via **Call Butler**.*"
            )

        sections: list[str] = []
        for entry in entries:
            header = f"### {entry.title} (`{entry.slug}`)"
            meta = f"*{entry.summary}*" if entry.summary else ""
            parts = [header]
            if meta:
                parts.append(meta)
            parts.append(entry.content)
            sections.append("\n\n".join(parts))
        return "\n\n---\n\n".join(sections)

    def _build_validated_entry(
        self,
        *,
        slug: str,
        title: str,
        summary: str,
        content: str,
        updated_by: AlmanacActor,
        now_utc: datetime | None = None,
    ) -> AlmanacEntry:
        """Validate inputs and construct an AlmanacEntry (does not touch storage)."""
        norm_slug = normalize_almanac_slug(slug)
        if not norm_slug:
            raise ValueError(
                f"Invalid almanac slug {slug!r}; must match ^[a-z0-9][a-z0-9_-]{{0,63}}$."
            )
        clean_title = str(title or "").strip()
        clean_summary = str(summary or "").strip()
        clean_content = str(content or "").strip()
        if not clean_title:
            raise ValueError("'title' must be a non-empty string.")
        if not clean_content:
            raise ValueError("'content' must be a non-empty Markdown string.")
        if len(clean_title) > MAX_ALMANAC_TITLE_CHARS:
            raise ValueError(
                f"'title' exceeds maximum length of {MAX_ALMANAC_TITLE_CHARS} characters."
            )
        if len(clean_summary) > MAX_ALMANAC_SUMMARY_CHARS:
            raise ValueError(
                f"'summary' exceeds maximum length of {MAX_ALMANAC_SUMMARY_CHARS} characters."
            )
        if len(clean_content) > MAX_ALMANAC_CONTENT_CHARS:
            raise ValueError(
                f"'content' exceeds maximum length of {MAX_ALMANAC_CONTENT_CHARS} characters."
            )
        if not clean_summary:
            first_line = next(
                (ln.strip("# -*\t") for ln in clean_content.splitlines() if ln.strip()),
                clean_title,
            )
            clean_summary = first_line[:MAX_ALMANAC_SUMMARY_CHARS]
        ts = (now_utc or datetime.now(UTC)).astimezone(UTC).isoformat()
        return AlmanacEntry(
            slug=norm_slug,
            title=clean_title,
            summary=clean_summary,
            content=clean_content,
            updated_at=ts,
            updated_by=updated_by.value,
        )

    async def async_upsert_entry(
        self,
        *,
        slug: str,
        title: str,
        summary: str,
        content: str,
        updated_by: AlmanacActor = AlmanacActor.MCP,
        now_utc: datetime | None = None,
    ) -> tuple[AlmanacEntry, bool]:
        """Create or replace a named Almanac entry atomically.

        Returns `(entry, created)` where `created` is True for a new slug.
        Raises `ValueError` on invalid slug/title/summary/content or entry cap.
        """
        entry = self._build_validated_entry(
            slug=slug,
            title=title,
            summary=summary,
            content=content,
            updated_by=updated_by,
            now_utc=now_utc,
        )

        async with self._lock:
            await self._async_ensure_loaded_locked()
            created = entry.slug not in self._entries
            if created and len(self._entries) >= MAX_ALMANAC_ENTRIES:
                raise ValueError(
                    f"House Almanac cannot exceed {MAX_ALMANAC_ENTRIES} entries."
                )
            self._entries[entry.slug] = entry
            await self._async_save_locked()
            return entry, created

    async def async_delete_entry(self, slug: str) -> AlmanacEntry | None:
        """Delete an Almanac entry by slug, returning the removed entry or None."""
        norm_slug = normalize_almanac_slug(slug)
        if not norm_slug:
            return None
        async with self._lock:
            await self._async_ensure_loaded_locked()
            removed = self._entries.pop(norm_slug, None)
            if removed is not None:
                await self._async_save_locked()
            return removed

    async def async_apply_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        updated_by: AlmanacActor = AlmanacActor.CALL_BUTLER,
        now_utc: datetime | None = None,
        strict: bool = False,
    ) -> tuple[dict[str, int], list[AlmanacEntry]]:
        """Apply a batch of `upsert`/`delete` almanac actions atomically under one lock & save.

        When `strict=True` (used by MCP), any invalid action or unknown delete slug
        raises `ValueError` without mutating stored entries.
        """
        counts = {"added": 0, "updated": 0, "deleted": 0}
        affected: list[AlmanacEntry] = []

        async with self._lock:
            await self._async_ensure_loaded_locked()
            working = dict(self._entries)
            for idx, raw in enumerate(actions or []):
                if not isinstance(raw, dict):
                    if strict:
                        raise ValueError(f"actions[{idx}] must be an object.")
                    continue
                action = str(raw.get("action") or "").strip().lower()
                if action == AlmanacAction.DELETE:
                    norm_slug = normalize_almanac_slug(raw.get("slug"))
                    removed = working.pop(norm_slug, None) if norm_slug else None
                    if removed is None:
                        if strict:
                            raise ValueError(
                                f"No House Almanac entry found for slug {raw.get('slug')!r}."
                            )
                        continue
                    counts["deleted"] += 1
                    affected.append(removed)
                    continue
                if action == AlmanacAction.UPSERT:
                    try:
                        entry = self._build_validated_entry(
                            slug=str(raw.get("slug") or ""),
                            title=str(raw.get("title") or ""),
                            summary=str(raw.get("summary") or ""),
                            content=str(raw.get("content") or ""),
                            updated_by=updated_by,
                            now_utc=now_utc,
                        )
                    except ValueError as err:
                        if strict:
                            raise ValueError(f"actions[{idx}]: {err}") from err
                        _LOGGER.warning(
                            "Skipping invalid almanac action %r: %s", raw, err
                        )
                        continue
                    created = entry.slug not in working
                    if created and len(working) >= MAX_ALMANAC_ENTRIES:
                        if strict:
                            raise ValueError(
                                f"House Almanac cannot exceed {MAX_ALMANAC_ENTRIES} entries."
                            )
                        _LOGGER.warning(
                            "Skipping almanac upsert %r: entry limit (%d) reached",
                            entry.slug,
                            MAX_ALMANAC_ENTRIES,
                        )
                        continue
                    working[entry.slug] = entry
                    counts["added" if created else "updated"] += 1
                    affected.append(entry)
                    continue
                if strict:
                    raise ValueError(f"Unknown almanac action {action!r}.")
                _LOGGER.warning("Ignoring unknown almanac action %r", action)

            if any(counts.values()):
                self._entries = working
                await self._async_save_locked()

        return counts, affected

    @staticmethod
    def validate_entries(raw_entries: list[dict[str, Any]]) -> dict[str, AlmanacEntry]:
        """Validate a full replacement entry list without mutating state."""
        validated: dict[str, AlmanacEntry] = {}
        for idx, raw in enumerate(raw_entries):
            entry = AlmanacEntry.from_storage_dict(raw)
            if entry is None:
                raise ValueError(f"Invalid almanac entry at index {idx}.")
            validated[entry.slug] = entry
        if len(validated) > MAX_ALMANAC_ENTRIES:
            raise ValueError(
                f"Backup exceeds maximum of {MAX_ALMANAC_ENTRIES} almanac entries."
            )
        return validated

    async def async_replace_all(self, raw_entries: list[dict[str, Any]]) -> int:
        """Replace all entries atomically (used by version-gated config backup restore)."""
        validated = self.validate_entries(raw_entries)
        async with self._lock:
            self._entries = validated
            self._loaded = True
            await self._async_save_locked()
            return len(validated)
