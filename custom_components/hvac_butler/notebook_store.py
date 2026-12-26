"""HA Store-backed persistent standing guidance notes & situational playbooks (Butler's Notebook)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN, HA_WEATHER_CONDITIONS, CrudAction, NotebookScope
from .store_utils import JsonStoreBase, as_utc

_LOGGER = logging.getLogger(__name__)

NOTEBOOK_STORAGE_VERSION = 1
NOTEBOOK_STORAGE_KEY = f"{DOMAIN}.notebook_notes"
_VALID_WEATHER_CONDITIONS = frozenset(HA_WEATHER_CONDITIONS)


def _condition_matches(actual_conditions: set[str], wanted: list[str]) -> bool:
    """Match canonical Home Assistant weather condition slugs exactly."""
    if not actual_conditions or not wanted:
        return False
    return bool(actual_conditions.intersection(wanted))


def _normalize_triggers(raw: Any) -> dict[str, Any] | None:
    """Validate optional coarse weather-gate triggers for a playbook."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    raw_conds = raw.get("conditions")
    if isinstance(raw_conds, list):
        conds: list[str] = []
        for raw_c in raw_conds:
            slug = str(raw_c or "").strip().lower()
            if not slug:
                continue
            if slug not in _VALID_WEATHER_CONDITIONS:
                _LOGGER.warning("Ignoring unknown HA weather condition slug %r", slug)
                continue
            conds.append(slug)
        if conds:
            out["conditions"] = sorted(set(conds))
    for num_key in ("temp_below_f", "temp_above_f", "wind_above_mph"):
        val = raw.get(num_key)
        if val is not None and not isinstance(val, bool):
            try:
                out[num_key] = float(val)
            except (TypeError, ValueError):
                pass
    return out or None


def _format_triggers_hint(triggers: dict[str, Any] | None) -> str:
    """Format optional weather gate criteria into a compact human-readable label."""
    if not triggers:
        return ""
    parts: list[str] = []
    if triggers.get("conditions"):
        parts.append("/".join(triggers["conditions"]))
    if triggers.get("temp_below_f") is not None:
        parts.append(f"≤ {triggers['temp_below_f']:g}°F")
    if triggers.get("temp_above_f") is not None:
        parts.append(f"≥ {triggers['temp_above_f']:g}°F")
    if triggers.get("wind_above_mph") is not None:
        parts.append(f"wind ≥ {triggers['wind_above_mph']:g} mph")
    return ", ".join(parts)


def _weather_matches_triggers(
    weather_summary: dict[str, Any] | None, triggers: dict[str, Any]
) -> bool:
    """Evaluate a coarse, conservative weather inclusion gate (AND across keys, OR within conditions)."""
    if not weather_summary or not isinstance(weather_summary, dict):
        return False

    temps: list[float] = []
    winds: list[float] = []
    conditions: set[str] = set()

    current = weather_summary.get("current") or {}
    if isinstance(current, dict):
        if current.get("temperature") is not None:
            try:
                temps.append(float(current["temperature"]))
            except (TypeError, ValueError):
                pass
        if current.get("wind_speed") is not None:
            try:
                winds.append(float(current["wind_speed"]))
            except (TypeError, ValueError):
                pass
        if current.get("condition"):
            conditions.add(str(current["condition"]).strip().lower())

    daily = weather_summary.get("tomorrow_daily") or {}
    if isinstance(daily, dict):
        for k in ("temp_low", "temp_high"):
            if daily.get(k) is not None:
                try:
                    temps.append(float(daily[k]))
                except (TypeError, ValueError):
                    pass
        if daily.get("wind_speed") is not None:
            try:
                winds.append(float(daily["wind_speed"]))
            except (TypeError, ValueError):
                pass
        if daily.get("condition"):
            conditions.add(str(daily["condition"]).strip().lower())

    periods = weather_summary.get("periods") or {}
    if isinstance(periods, dict):
        for period in periods.values():
            if not isinstance(period, dict):
                continue
            for k in ("temp_min", "temp_max"):
                if period.get(k) is not None:
                    try:
                        temps.append(float(period[k]))
                    except (TypeError, ValueError):
                        pass
            if period.get("wind_max") is not None:
                try:
                    winds.append(float(period["wind_max"]))
                except (TypeError, ValueError):
                    pass
            for c in period.get("conditions") or []:
                if c:
                    conditions.add(str(c).strip().lower())

    if "conditions" in triggers:
        if not _condition_matches(conditions, triggers["conditions"]):
            return False

    if "temp_below_f" in triggers:
        if not temps or min(temps) > float(triggers["temp_below_f"]):
            return False

    if "temp_above_f" in triggers:
        if not temps or max(temps) < float(triggers["temp_above_f"]):
            return False

    if "wind_above_mph" in triggers:
        if not winds or max(winds) < float(triggers["wind_above_mph"]):
            return False

    return True


@dataclass(slots=True)
class ButlerNote:
    """Single persisted standing guidance note or situational playbook."""

    uid: str
    scope: str  # "house", a configured space_id, or "playbook"
    text: str
    updated_at: str = ""
    name: str = (
        ""  # Required for scope == "playbook" (e.g. "Bad Movie Night", "Snowstorm")
    )
    triggers: dict[str, Any] | None = None  # Optional coarse weather gate for playbooks

    def to_prompt_dict(self) -> dict[str, Any]:
        """Serialize compactly for LLM briefing context."""
        data: dict[str, Any] = {
            "uid": self.uid,
            "scope": self.scope,
            "text": self.text,
        }
        if self.scope == NotebookScope.PLAYBOOK and self.name:
            data["name"] = self.name
        if self.triggers:
            data["triggers"] = dict(self.triggers)
        return data

    def to_storage_dict(self) -> dict[str, Any]:
        """Serialize for HA Store persistence."""
        return asdict(self)

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> ButlerNote | None:
        """Deserialize defensively from HA Store payload."""
        if not isinstance(data, dict):
            return None
        uid = str(data.get("uid") or "").strip()
        scope = str(data.get("scope") or "").strip() or NotebookScope.HOUSE.value
        text = str(data.get("text") or "").strip()
        name = str(data.get("name") or "").strip()
        triggers = _normalize_triggers(data.get("triggers"))
        if not uid or not text:
            return None
        if scope == NotebookScope.PLAYBOOK and not name:
            return None
        return cls(
            uid=uid,
            scope=scope,
            text=text,
            updated_at=str(data.get("updated_at") or ""),
            name=name,
            triggers=triggers,
        )


def _normalize_scope(raw_scope: Any, valid_space_ids: set[str] | None) -> str | None:
    """Validate a note scope as 'house', 'playbook', or a configured space_id."""
    scope = str(raw_scope or "").strip()
    if not scope or scope.lower() == NotebookScope.HOUSE:
        return NotebookScope.HOUSE.value
    if scope.lower() == NotebookScope.PLAYBOOK:
        return NotebookScope.PLAYBOOK.value
    if valid_space_ids is not None and scope not in valid_space_ids:
        return None
    return scope


class ButlerNotebookStore(JsonStoreBase):
    """Persisted store for Butler's standing house/space guidance and situational playbooks."""

    _store_log_name = "HVAC Butler notebook"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass, NOTEBOOK_STORAGE_VERSION, NOTEBOOK_STORAGE_KEY)
        self._notes: list[ButlerNote] = []

    @property
    def notes(self) -> list[ButlerNote]:
        """Return all persisted standing notes and playbooks."""
        return list(self._notes)

    def _load_from_data(self, data: dict[str, Any] | None) -> None:
        loaded: list[ButlerNote] = []
        if isinstance(data, dict) and isinstance(data.get("notes"), list):
            for raw in data["notes"]:
                note = ButlerNote.from_storage_dict(raw)
                if note is not None:
                    loaded.append(note)
        self._notes = loaded

    def _dump_to_data(self) -> dict[str, Any]:
        return {"notes": [n.to_storage_dict() for n in self._notes]}

    async def async_save(self) -> None:
        """Persist current notes to HA storage."""
        await self._async_save()

    def get_notes_for_scope(self, scope: str) -> list[ButlerNote]:
        """Return all notes matching a specific scope ('house', 'playbook', or space_id)."""
        return [n for n in self._notes if n.scope == scope]

    def format_notes_for_scope(self, scope: str) -> str:
        """Format standing notes for a scope as a compact bullet list for AI prompts."""
        matching = self.get_notes_for_scope(scope)
        if not matching:
            return ""
        return "\n".join(f"- {n.text}" for n in matching)

    def get_matching_playbooks(
        self,
        *,
        active_events: list[Any] | None = None,
        weather_summary: dict[str, Any] | None = None,
    ) -> list[ButlerNote]:
        """Return playbooks whose calendar match or coarse weather gate fires for this window."""
        playbooks = self.get_notes_for_scope(NotebookScope.PLAYBOOK)
        if not playbooks:
            return []

        events = list(active_events or [])
        matched: list[ButlerNote] = []

        for pb in playbooks:
            pb_name_lower = pb.name.strip().lower()
            is_match = False

            # 1. Calendar match: explicit event.playbook tag OR case-insensitive summary substring
            if pb_name_lower and events:
                for ev in events:
                    ev_pb = str(getattr(ev, "playbook", "") or "").strip().lower()
                    ev_summary = str(getattr(ev, "summary", "") or "").strip().lower()
                    if (ev_pb and ev_pb == pb_name_lower) or (
                        pb_name_lower in ev_summary
                    ):
                        is_match = True
                        break

            # 2. Coarse conservative weather inclusion gate (when triggers are configured)
            if not is_match and pb.triggers:
                is_match = _weather_matches_triggers(weather_summary, pb.triggers)

            if is_match:
                matched.append(pb)

        return matched

    def get_reference_playbooks(
        self,
        *,
        active_events: list[Any] | None = None,
        weather_summary: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Return a `{name: instructions}` reference library for potentially applicable playbooks."""
        matched = self.get_matching_playbooks(
            active_events=active_events, weather_summary=weather_summary
        )
        return {pb.name: pb.text for pb in matched}

    def format_markdown(self, space_names: dict[str, str] | None = None) -> str:
        """Render all standing notes & playbooks as clean Markdown grouped by House, Space, and Playbooks."""
        if not self._notes:
            return (
                "*No standing guidance notes yet. "
                "Use **Call Butler** to share house or space preferences.*"
            )

        names = space_names or {}
        sections: list[str] = []

        house_notes = [n for n in self._notes if n.scope == NotebookScope.HOUSE]
        if house_notes:
            lines = ["**House**", *(f"- {n.text}" for n in house_notes)]
            sections.append("\n".join(lines))

        # Group space notes preserving configured space order, then any remaining scopes
        by_space: dict[str, list[ButlerNote]] = {}
        for note in self._notes:
            if note.scope not in (NotebookScope.HOUSE, NotebookScope.PLAYBOOK):
                by_space.setdefault(note.scope, []).append(note)

        ordered_scopes = [s for s in names if s in by_space] + [
            s for s in by_space if s not in names
        ]
        for scope in ordered_scopes:
            title = names.get(scope, scope.replace("_", " ").title())
            lines = [f"**{title}**", *(f"- {n.text}" for n in by_space[scope])]
            sections.append("\n".join(lines))

        playbooks = [n for n in self._notes if n.scope == NotebookScope.PLAYBOOK]
        if playbooks:
            pb_lines = ["**Playbooks**"]
            for pb in playbooks:
                hint = _format_triggers_hint(pb.triggers)
                if hint:
                    pb_lines.append(f"- **{pb.name}** *({hint})*: {pb.text}")
                else:
                    pb_lines.append(f"- **{pb.name}:** {pb.text}")
            sections.append("\n".join(pb_lines))

        return "\n\n".join(sections)

    async def async_apply_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        now: datetime | None = None,
        valid_space_ids: set[str] | None = None,
    ) -> tuple[dict[str, int], list[ButlerNote]]:
        """Apply LLM-proposed add/update/delete actions to the standing notebook."""
        now_iso = (as_utc(now) if now is not None else datetime.now(UTC)).isoformat()
        counts = {"added": 0, "updated": 0, "deleted": 0}
        affected: list[ButlerNote] = []

        async with self._lock:
            await self._async_ensure_loaded_locked()
            for raw in actions or []:
                if not isinstance(raw, dict):
                    continue
                action = str(raw.get("action") or "").strip().lower()

                if action == CrudAction.DELETE:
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

                if action == CrudAction.UPDATE:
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
                            name = (
                                str(raw.get("name") or "").strip()
                                if "name" in raw and raw.get("name") is not None
                                else existing.name
                            )
                            if scope == NotebookScope.PLAYBOOK and not name:
                                continue
                            triggers = (
                                _normalize_triggers(raw.get("triggers"))
                                if "triggers" in raw
                                else existing.triggers
                            )
                            updated = ButlerNote(
                                uid=existing.uid,
                                scope=scope,
                                text=text,
                                updated_at=now_iso,
                                name=name if scope == NotebookScope.PLAYBOOK else "",
                                triggers=(
                                    triggers
                                    if scope == NotebookScope.PLAYBOOK
                                    else None
                                ),
                            )
                            self._notes[idx] = updated
                            counts["updated"] += 1
                            affected.append(updated)
                            break
                    continue

                if action == CrudAction.ADD:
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
                    name = str(raw.get("name") or "").strip()
                    if scope == NotebookScope.PLAYBOOK and not name:
                        _LOGGER.warning(
                            "Skipping playbook note without a name: %r", raw
                        )
                        continue
                    triggers = (
                        _normalize_triggers(raw.get("triggers"))
                        if scope == NotebookScope.PLAYBOOK
                        else None
                    )
                    note = ButlerNote(
                        uid=uuid.uuid4().hex[:12],
                        scope=scope,
                        text=text,
                        updated_at=now_iso,
                        name=name if scope == NotebookScope.PLAYBOOK else "",
                        triggers=triggers,
                    )
                    self._notes.append(note)
                    counts["added"] += 1
                    affected.append(note)

            if any(counts.values()):
                await self._async_save()

        return counts, affected

    @staticmethod
    def validate_notes(raw_notes: list[dict[str, Any]]) -> list[ButlerNote]:
        """Validate a full replacement note list without mutating state."""
        validated: list[ButlerNote] = []
        for idx, raw in enumerate(raw_notes):
            note = ButlerNote.from_storage_dict(raw)
            if note is None:
                raise ValueError(f"Invalid notebook entry at index {idx}.")
            validated.append(note)
        return validated

    async def async_replace_all(self, raw_notes: list[dict[str, Any]]) -> int:
        """Replace all notebook entries atomically (used by version-gated backup restore)."""
        validated = self.validate_notes(raw_notes)
        async with self._lock:
            self._notes = validated
            self._loaded = True
            await self._async_save()
            return len(validated)
