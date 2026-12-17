"""Private, strictly read-only Home Assistant LLM lookup API for HVAC Butler.

Wraps Home Assistant 2026.11's native read-only LLM tools (`search__search`,
`homeassistant__render_template`, and optionally `history__get_history` for
Call Butler) in a private `llm.API` with `requires_admin = False` and zero
write/control tools, plus O(1) registry existence checks for `WatchManager`.
"""

from __future__ import annotations

from collections.abc import Collection

from homeassistant.components.history.llm import GetHistoryTool
from homeassistant.components.homeassistant.llm import RenderTemplateTool
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.search.llm import SearchTool
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    llm,
)
from homeassistant.helpers.recorder import DATA_INSTANCE as RECORDER_DATA_INSTANCE

from .const import (
    BUTLER_BRIEFING_LOOKUP_API_ID,
    BUTLER_LOOKUP_API_ID,
    BUTLER_LOOKUP_API_NAME,
)

_BASE_LOOKUP_PROMPT = (
    "You have strictly read-only Home Assistant lookup tools (`search__search` and "
    "`homeassistant__render_template`) to inspect arbitrary entities, HA groups, "
    "areas, zones, or live states on demand when configured space sensors alone "
    "are not enough. Never guess entity IDs, area IDs, or zone names—look them up "
    "first. Query only the specific states or attributes you need (e.g. "
    "`states('...')`, `state_attr('...', '...')`, `area_entities('...')`, "
    "`expand('...')`)—never dump entire `.attributes` dicts or unrelated entities."
)

_HISTORY_LOOKUP_ADDENDUM = (
    " You also have `history__get_history` to inspect recent recorded statistics "
    "when calibrating thresholds (such as idle vs. active power draw)."
)


def _entity_domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0].lower() if "." in entity_id else ""


def _is_entry_enabled(ent: er.RegistryEntry) -> bool:
    return ent.disabled_by is None


def entity_exists(hass: HomeAssistant, entity_id: str) -> bool:
    """O(1) check whether a canonical `domain.object_id` exists in HA and is enabled."""
    eid = str(entity_id or "").strip().lower()
    if "." not in eid:
        return False
    ent = er.async_get(hass).async_get(eid)
    if ent is not None and ent.entity_id == eid:
        return _is_entry_enabled(ent)
    return hass.states.get(eid) is not None


def area_exists(hass: HomeAssistant, area_id: str) -> bool:
    """O(1) check whether an exact canonical HA `area_id` is registered."""
    aid = str(area_id or "").strip()
    return bool(aid) and ar.async_get(hass).async_get_area(aid) is not None


def get_entity_area_id(
    hass: HomeAssistant,
    entity_id: str,
    *,
    ent_reg: er.EntityRegistry | None = None,
    dev_reg: dr.DeviceRegistry | None = None,
) -> str | None:
    """Resolve an entity's effective HA `area_id` (direct or via device/parent device)."""
    eid = str(entity_id or "").strip().lower()
    if "." not in eid:
        return None
    er_inst = ent_reg if ent_reg is not None else er.async_get(hass)
    ent = er_inst.async_get(eid)
    if ent is None or ent.entity_id != eid:
        return None
    if ent.area_id:
        return ent.area_id
    if ent.device_id:
        dr_inst = dev_reg if dev_reg is not None else dr.async_get(hass)
        dev = dr_inst.async_get(ent.device_id)
        if dev is not None:
            return dr.async_get_effective_area_id(hass, dev)
    return None


def resolve_area_entity_ids(
    hass: HomeAssistant,
    area_id: str,
    domain: str | None = None,
    *,
    exclude: Collection[str] = (),
) -> list[str]:
    """Resolve enabled entity IDs in an HA Area (only for active AreaTriggers)."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    dom_filter = str(domain).strip().lower() if domain else None
    excluded = {str(e).strip().lower() for e in exclude if e}

    matched: list[str] = []
    for ent in ent_reg.entities.values():
        if not _is_entry_enabled(ent):
            continue
        if ent.entity_id in excluded:
            continue
        if dom_filter and _entity_domain(ent.entity_id) != dom_filter:
            continue
        eff_area = ent.area_id
        if not eff_area and ent.device_id:
            dev = dev_reg.async_get(ent.device_id)
            if dev is not None:
                eff_area = dr.async_get_effective_area_id(hass, dev)
        if eff_area == area_id:
            matched.append(ent.entity_id)

    matched.sort()
    return matched


class ButlerLookupAPI(llm.API):
    """Private read-only HA lookup API wrapping native HA 2026.11 read-only tools."""

    def __init__(self, hass: HomeAssistant, *, include_history: bool = False) -> None:
        super().__init__(
            hass=hass,
            id=(
                BUTLER_BRIEFING_LOOKUP_API_ID
                if include_history
                else BUTLER_LOOKUP_API_ID
            ),
            name=BUTLER_LOOKUP_API_NAME,
        )
        self._include_history = include_history
        self._base_tools: tuple[llm.Tool, ...] = (
            SearchTool(),
            RenderTemplateTool(),
        )
        self._history_tool = GetHistoryTool()

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return an APIInstance exposing native read-only HA lookup tools."""
        tools: list[llm.Tool] = list(self._base_tools)
        prompt = _BASE_LOOKUP_PROMPT
        if (
            self._include_history
            and RECORDER_DOMAIN in self.hass.config.components
            and RECORDER_DATA_INSTANCE in self.hass.data
        ):
            tools.append(self._history_tool)
            prompt = f"{prompt}{_HISTORY_LOOKUP_ADDENDUM}"
        return llm.APIInstance(
            api=self,
            api_prompt=prompt,
            llm_context=llm_context,
            tools=tools,
            custom_serializer=llm.selector_serializer,
        )
