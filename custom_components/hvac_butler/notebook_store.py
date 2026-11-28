"""HA Store-backed persistent standing guidance notes (Butler's Notebook)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

NOTEBOOK_STORAGE_VERSION = 1
NOTEBOOK_STORAGE_KEY = f"{DOMAIN}.notebook_notes"
HOUSE_SCOPE = "house"


@dataclass(slots=True)
class ButlerNote:
    """Single persisted standing guidance note for the house or a specific space."""

    uid: str
    scope: str  # "house" or a configured space_id
    text: str
    updated_at: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        """Serialize compactly for LLM briefing context."""
        return {
            "uid": self.uid,
            "scope": self.scope,
            "text": self.text,
        }

    def to_storage_dict(self) -> dict[str, Any]:
        """Serialize for HA Store persistence."""
        return asdict(self)

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> ButlerNote | None:
        """Deserialize defensively from HA Store payload."""
        if not isinstance(data, dict):
            return None
        uid = str(data.get("uid") or "").strip()
        scope = str(data.get("scope") or "").strip() or HOUSE_SCOPE
        text = str(data.get("text") or "").strip()
        if not uid or not text:
            return None
        return cls(
            uid=uid,
            scope=scope,
            text=text,
            updated_at=str(data.get("updated_at") or ""),
        )


def _normalize_scope(raw_scope: Any, valid_space_ids: set[str] | None) -> str | None:
    """Normalize a note scope to 'house' or a valid space_id; return None if invalid."""
    scope = str(raw_scope or "").strip()
    if not scope or scope.lower() in ("house", "global", "home", "all"):
        return HOUSE_SCOPE
    if valid_space_ids is not None and scope not in valid_space_ids:
        return None
    return scope


class ButlerNotebookStore:
    """Persisted store for Butler's standing house & space guidance notes."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, NOTEBOOK_STORAGE_VERSION, NOTEBOOK_STORAGE_KEY
        )
        self._notes: list[ButlerNote] = []
        self._loaded = False

    @property
    def notes(self) -> list[ButlerNote]:
        """Return all persisted standing notes."""
        return list(self._notes)

    async def async_load(self) -> None:
        """Load standing notes from HA storage."""
        if self._loaded:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to load HVAC Butler notebook: %s", err)
            data = None

        loaded: list[ButlerNote] = []
        if isinstance(data, dict) and isinstance(data.get("notes"), list):
            for raw in data["notes"]:
                note = ButlerNote.from_storage_dict(raw)
                if note is not None:
                    loaded.append(note)
        self._notes = loaded
        self._loaded = True

    async def async_save(self) -> None:
        """Persist current notes to HA storage."""
        try:
            await self._store.async_save(
                {"notes": [n.to_storage_dict() for n in self._notes]}
            )
        except Exception as err:  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to save HVAC Butler notebook: %s", err)

    def get_notes_for_scope(self, scope: str) -> list[ButlerNote]:
        """Return all notes matching a specific scope ('house' or space_id)."""
        return [n for n in self._notes if n.scope == scope]

    def format_notes_for_scope(self, scope: str) -> str:
        """Format standing notes for a scope as a compact bullet list for AI prompts."""
        matching = self.get_notes_for_scope(scope)
        if not matching:
            return ""
        return "\n".join(f"- {n.text}" for n in matching)

    def format_markdown(self, space_names: dict[str, str] | None = None) -> str:
        """Render all standing notes as clean Markdown grouped by House and Space."""
        if not self._notes:
            return (
                "*No standing guidance notes yet. "
                "Use **Call Butler** to share house or space preferences.*"
            )

        names = space_names or {}
        sections: list[str] = []

        house_notes = [n for n in self._notes if n.scope == HOUSE_SCOPE]
        if house_notes:
            lines = ["### House", *(f"- {n.text}" for n in house_notes)]
            sections.append("\n".join(lines))

        # Group space notes preserving configured space order, then any remaining scopes
        by_space: dict[str, list[ButlerNote]] = {}
        for note in self._notes:
            if note.scope != HOUSE_SCOPE:
                by_space.setdefault(note.scope, []).append(note)

        ordered_scopes = [s for s in names if s in by_space] + [
            s for s in by_space if s not in names
        ]
        for scope in ordered_scopes:
            title = names.get(scope, scope.replace("_", " ").title())
            lines = [f"### {title}", *(f"- {n.text}" for n in by_space[scope])]
            sections.append("\n".join(lines))

        return "\n\n".join(sections)

    def to_structured_dict(
        self, space_names: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Return structured house/space note groupings for sensor attributes."""
        names = space_names or {}
        house = [n.text for n in self._notes if n.scope == HOUSE_SCOPE]
        spaces: dict[str, list[str]] = {}
        for note in self._notes:
            if note.scope == HOUSE_SCOPE:
                continue
            label = names.get(note.scope, note.scope)
            spaces.setdefault(label, []).append(note.text)
        return {
            "house": house,
            "spaces": spaces,
            "notes": [n.to_storage_dict() for n in self._notes],
        }

    async def async_apply_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        now: datetime | None = None,
        valid_space_ids: set[str] | None = None,
    ) -> tuple[dict[str, int], list[ButlerNote]]:
        """Apply LLM-proposed add/update/delete actions to the standing notebook."""
        if not self._loaded:
            await self.async_load()

        now_iso = (now or dt_util.now()).isoformat()
        counts = {"added": 0, "updated": 0, "deleted": 0}
        affected: list[ButlerNote] = []

        for raw in actions or []:
            if not isinstance(raw, dict):
                continue
            action = str(raw.get("action") or "").strip().lower()

            if action == "delete":
                uid = str(raw.get("uid") or "").strip()
                if not uid:
                    continue
                for idx, existing in enumerate(self._notes):
                    if existing.uid == uid:
                        removed = self._notes.pop(idx)
                        counts["deleted"] += 1
                        affected.append(removed)
                        break
                continue

            if action == "update":
                uid = str(raw.get("uid") or "").strip()
                text = str(raw.get("text") or "").strip()
                if not uid or not text:
                    continue
                for idx, existing in enumerate(self._notes):
                    if existing.uid == uid:
                        scope = (
                            _normalize_scope(raw.get("scope"), valid_space_ids)
                            if "scope" in raw and raw.get("scope") is not None
                            else existing.scope
                        )
                        if scope is None:
                            scope = existing.scope
                        updated = ButlerNote(
                            uid=existing.uid,
                            scope=scope,
                            text=text,
                            updated_at=now_iso,
                        )
                        self._notes[idx] = updated
                        counts["updated"] += 1
                        affected.append(updated)
                        break
                continue

            if action == "add":
                text = str(raw.get("text") or "").strip()
                if not text:
                    continue
                scope = _normalize_scope(raw.get("scope"), valid_space_ids)
                if scope is None:
                    _LOGGER.warning(
                        "Skipping notebook note with unknown space scope: %r",
                        raw.get("scope"),
                    )
                    continue
                note = ButlerNote(
                    uid=uuid.uuid4().hex[:12],
                    scope=scope,
                    text=text,
                    updated_at=now_iso,
                )
                self._notes.append(note)
                counts["added"] += 1
                affected.append(note)

        if any(counts.values()):
            await self.async_save()

        return counts, affected
