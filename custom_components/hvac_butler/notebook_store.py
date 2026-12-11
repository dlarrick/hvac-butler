"""HA Store-backed persistent standing guidance notes & situational playbooks (Butler's Notebook)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.weather.const import (
    ATTR_CONDITION_CLEAR_NIGHT,
    ATTR_CONDITION_CLOUDY,
    ATTR_CONDITION_EXCEPTIONAL,
    ATTR_CONDITION_FOG,
    ATTR_CONDITION_HAIL,
    ATTR_CONDITION_LIGHTNING,
    ATTR_CONDITION_LIGHTNING_RAINY,
    ATTR_CONDITION_PARTLYCLOUDY,
    ATTR_CONDITION_POURING,
    ATTR_CONDITION_RAINY,
    ATTR_CONDITION_SNOWY,
    ATTR_CONDITION_SNOWY_RAINY,
    ATTR_CONDITION_SUNNY,
    ATTR_CONDITION_WINDY,
    ATTR_CONDITION_WINDY_VARIANT,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, CrudAction

_LOGGER = logging.getLogger(__name__)

NOTEBOOK_STORAGE_VERSION = 1
NOTEBOOK_STORAGE_KEY = f"{DOMAIN}.notebook_notes"
HOUSE_SCOPE = "house"
PLAYBOOK_SCOPE = "playbook"

HA_WEATHER_CONDITIONS: tuple[str, ...] = (
    ATTR_CONDITION_CLEAR_NIGHT,
    ATTR_CONDITION_CLOUDY,
    ATTR_CONDITION_EXCEPTIONAL,
    ATTR_CONDITION_FOG,
    ATTR_CONDITION_HAIL,
    ATTR_CONDITION_LIGHTNING,
    ATTR_CONDITION_LIGHTNING_RAINY,
    ATTR_CONDITION_PARTLYCLOUDY,
    ATTR_CONDITION_POURING,
    ATTR_CONDITION_RAINY,
    ATTR_CONDITION_SNOWY,
    ATTR_CONDITION_SNOWY_RAINY,
    ATTR_CONDITION_SUNNY,
    ATTR_CONDITION_WINDY,
    ATTR_CONDITION_WINDY_VARIANT,
)

_PRECIP_CONDITIONS = frozenset(
    {
        ATTR_CONDITION_RAINY,
        ATTR_CONDITION_POURING,
        ATTR_CONDITION_SNOWY,
        ATTR_CONDITION_SNOWY_RAINY,
        ATTR_CONDITION_HAIL,
        ATTR_CONDITION_LIGHTNING_RAINY,
    }
)

_CONDITION_ALIASES: dict[str, frozenset[str]] = {
    "precipitation": _PRECIP_CONDITIONS,
    "precip": _PRECIP_CONDITIONS,
    "storm": frozenset(
        {
            ATTR_CONDITION_LIGHTNING,
            ATTR_CONDITION_LIGHTNING_RAINY,
            ATTR_CONDITION_POURING,
            ATTR_CONDITION_HAIL,
            ATTR_CONDITION_SNOWY,
            ATTR_CONDITION_SNOWY_RAINY,
            ATTR_CONDITION_WINDY,
            ATTR_CONDITION_WINDY_VARIANT,
            ATTR_CONDITION_EXCEPTIONAL,
        }
    ),
    "blizzard": frozenset(
        {
            ATTR_CONDITION_SNOWY,
            ATTR_CONDITION_SNOWY_RAINY,
            ATTR_CONDITION_WINDY,
            ATTR_CONDITION_WINDY_VARIANT,
        }
    ),
}


def _condition_matches(actual_conditions: set[str], wanted: list[str]) -> bool:
    """Match HA weather conditions using exact match, aliases, or stem substring."""
    if not actual_conditions:
        return False
    for raw_w in wanted:
        w = raw_w.strip().lower()
        if not w:
            continue
        if w in actual_conditions:
            return True
        alias_set = _CONDITION_ALIASES.get(w)
        if alias_set and actual_conditions.intersection(alias_set):
            return True
        if len(w) >= 3 and any(w in act or act in w for act in actual_conditions):
            return True
    return False


def _normalize_triggers(raw: Any) -> dict[str, Any] | None:
    """Normalize optional conservative weather-gate triggers for a playbook."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    raw_conds = raw.get("conditions")
    if isinstance(raw_conds, list):
        conds = [str(c).strip().lower() for c in raw_conds if str(c).strip()]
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
        if self.scope == PLAYBOOK_SCOPE and self.name:
            data["name"] = self.name
        if self.triggers:
            data["triggers"] = dict(self.triggers)
        return data

    def to_storage_dict(self) -> dict[str, Any]:
        """Serialize for HA Store persistence."""
        return asdict(self)

    def format_active_playbook(self) -> str:
        """Format into a concise string for runtime `active_playbooks` prompt injection."""
        label = self.name or "Playbook"
        return f"[{label}] {self.text}"

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> ButlerNote | None:
        """Deserialize defensively from HA Store payload."""
        if not isinstance(data, dict):
            return None
        uid = str(data.get("uid") or "").strip()
        scope = str(data.get("scope") or "").strip() or HOUSE_SCOPE
        text = str(data.get("text") or "").strip()
        name = str(data.get("name") or "").strip()
        triggers = _normalize_triggers(data.get("triggers"))
        if not uid or not text:
            return None
        if scope == PLAYBOOK_SCOPE and not name:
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
    """Normalize a note scope to 'house', 'playbook', or a valid space_id."""
    scope = str(raw_scope or "").strip()
    if not scope or scope.lower() in ("house", "global", "home", "all"):
        return HOUSE_SCOPE
    if scope.lower() in ("playbook", "occasion"):
        return PLAYBOOK_SCOPE
    if valid_space_ids is not None and scope not in valid_space_ids:
        return None
    return scope


class ButlerNotebookStore:
    """Persisted store for Butler's standing house/space guidance and situational playbooks."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, NOTEBOOK_STORAGE_VERSION, NOTEBOOK_STORAGE_KEY
        )
        self._notes: list[ButlerNote] = []
        self._loaded = False

    @property
    def notes(self) -> list[ButlerNote]:
        """Return all persisted standing notes and playbooks."""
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
        playbooks = self.get_notes_for_scope(PLAYBOOK_SCOPE)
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

    def format_active_playbooks(
        self,
        *,
        active_events: list[Any] | None = None,
        weather_summary: dict[str, Any] | None = None,
    ) -> list[str]:
        """Return formatted `active_playbooks` strings scoped to triggering event windows."""
        playbooks = self.get_notes_for_scope(PLAYBOOK_SCOPE)
        if not playbooks:
            return []

        events = list(active_events or [])
        formatted: list[str] = []

        for pb in playbooks:
            pb_name_lower = pb.name.strip().lower()
            matching_windows: list[str] = []
            if pb_name_lower and events:
                for ev in events:
                    ev_pb = str(getattr(ev, "playbook", "") or "").strip().lower()
                    ev_summary = str(getattr(ev, "summary", "") or "").strip().lower()
                    if (ev_pb and ev_pb == pb_name_lower) or (
                        pb_name_lower in ev_summary
                    ):
                        fmt_win = getattr(ev, "format_window_label", None)
                        if callable(fmt_win):
                            matching_windows.append(str(fmt_win()))
                        else:
                            matching_windows.append(
                                str(getattr(ev, "summary", "") or "calendar event")
                            )

            weather_matched = bool(
                pb.triggers and _weather_matches_triggers(weather_summary, pb.triggers)
            )
            if not matching_windows and not weather_matched:
                continue

            if matching_windows and not weather_matched:
                win_str = "; ".join(dict.fromkeys(matching_windows))
                formatted.append(
                    f"[{pb.name}] (Applies only during: {win_str}) {pb.text}"
                )
            else:
                formatted.append(pb.format_active_playbook())

        return formatted

    def format_markdown(self, space_names: dict[str, str] | None = None) -> str:
        """Render all standing notes & playbooks as clean Markdown grouped by House, Space, and Playbooks."""
        if not self._notes:
            return (
                "*No standing guidance notes yet. "
                "Use **Call Butler** to share house or space preferences.*"
            )

        names = space_names or {}
        sections: list[str] = []

        house_notes = [n for n in self._notes if n.scope == HOUSE_SCOPE]
        if house_notes:
            lines = ["**House**", *(f"- {n.text}" for n in house_notes)]
            sections.append("\n".join(lines))

        # Group space notes preserving configured space order, then any remaining scopes
        by_space: dict[str, list[ButlerNote]] = {}
        for note in self._notes:
            if note.scope not in (HOUSE_SCOPE, PLAYBOOK_SCOPE):
                by_space.setdefault(note.scope, []).append(note)

        ordered_scopes = [s for s in names if s in by_space] + [
            s for s in by_space if s not in names
        ]
        for scope in ordered_scopes:
            title = names.get(scope, scope.replace("_", " ").title())
            lines = [f"**{title}**", *(f"- {n.text}" for n in by_space[scope])]
            sections.append("\n".join(lines))

        playbooks = [n for n in self._notes if n.scope == PLAYBOOK_SCOPE]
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

    def to_structured_dict(
        self, space_names: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Return structured house/space/playbook note groupings for sensor attributes."""
        names = space_names or {}
        house = [n.text for n in self._notes if n.scope == HOUSE_SCOPE]
        spaces: dict[str, list[str]] = {}
        playbooks: dict[str, str] = {}
        for note in self._notes:
            if note.scope == HOUSE_SCOPE:
                continue
            if note.scope == PLAYBOOK_SCOPE:
                playbooks[note.name] = note.text
                continue
            label = names.get(note.scope, note.scope)
            spaces.setdefault(label, []).append(note.text)
        return {
            "house": house,
            "spaces": spaces,
            "playbooks": playbooks,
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
                        if scope == PLAYBOOK_SCOPE and not name:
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
                            name=name if scope == PLAYBOOK_SCOPE else "",
                            triggers=triggers if scope == PLAYBOOK_SCOPE else None,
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
                if scope == PLAYBOOK_SCOPE and not name:
                    _LOGGER.warning("Skipping playbook note without a name: %r", raw)
                    continue
                triggers = (
                    _normalize_triggers(raw.get("triggers"))
                    if scope == PLAYBOOK_SCOPE
                    else None
                )
                note = ButlerNote(
                    uid=uuid.uuid4().hex[:12],
                    scope=scope,
                    text=text,
                    updated_at=now_iso,
                    name=name if scope == PLAYBOOK_SCOPE else "",
                    triggers=triggers,
                )
                self._notes.append(note)
                counts["added"] += 1
                affected.append(note)

        if any(counts.values()):
            await self.async_save()

        return counts, affected
