"""Private, strictly read-only Home Assistant LLM lookup API for HVAC Butler.

Wraps Home Assistant 2026.11's native read-only LLM tools (`search__search`,
`homeassistant__render_template`, and optionally `history__get_history`,
`get_almanac_entries`, and `get_setup_help` for Call Butler) in a private
`llm.API` with `requires_admin = False` and zero write/control tools, plus O(1)
registry existence checks for `WatchManager` and lightweight tool telemetry.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import TYPE_CHECKING, Any, override

import probatio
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
    DOMAIN,
    TOOL_GET_ALMANAC_ENTRIES,
    TOOL_GET_SETUP_HELP,
)
from .telemetry import extract_tool_targets

if TYPE_CHECKING:
    from .almanac_store import HouseAlmanacStore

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

_ALMANAC_AND_HELP_ADDENDUM = (
    " You also have `get_almanac_entries(slugs)` to read one or more House Almanac "
    "reference entries on demand in a single call (never guess Almanac content from "
    "the index alone before editing it), and `get_setup_help` if the homeowner asks "
    "how to connect an external AI via Home Assistant MCP for a House Tour, "
    "calibration, or seasonal check-in."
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


class GetAlmanacEntriesTool(llm.Tool):
    """Read-only Call Butler tool fetching one or more House Almanac entries in one call."""

    name = TOOL_GET_ALMANAC_ENTRIES
    title = "Get House Almanac entries"
    description = (
        "Fetch full Markdown content of one or more House Almanac entries by slug "
        "in a single call. Always inspect an existing entry before rewriting it."
    )
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "slugs",
                description="List of 1 to 10 House Almanac entry slugs to read.",
            ): [probatio.All(str, probatio.Strip, probatio.NonEmpty())],
        }
    )

    def __init__(self, almanac_store: HouseAlmanacStore) -> None:
        self._almanac_store = almanac_store

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        args = self.parameters(tool_input.tool_args)
        slugs = list(args["slugs"])[:10]
        found, missing = self._almanac_store.get_entries_batch(slugs)
        return llm.ToolResult(
            data={
                "entries": found,
                "missing_slugs": missing,
                "available_slugs": [e["slug"] for e in self._almanac_store.get_index()],
            }
        )


class GetSetupHelpTool(llm.Tool):
    """Read-only Call Butler tool returning on-demand External AI + HA MCP setup help."""

    name = TOOL_GET_SETUP_HELP
    title = "Get HVAC Butler MCP setup help"
    description = (
        "Return step-by-step instructions for connecting an external AI assistant "
        "(Claude, ChatGPT, Gemini, etc.) to Home Assistant's built-in MCP server "
        "to run an HVAC Butler House Tour, habit/tune-up review, or seasonal check-in."
    )
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "topic",
                default="overview",
                description="Optional setup help topic (e.g. 'overview', 'mcp', 'almanac').",
            ): str,
        }
    )

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        args = self.parameters(tool_input.tool_args)
        has_fusion = (
            "hvac_fusion" in hass.config.components
            or hass.services.has_service("hvac_fusion", "register_space_preset")
        )
        steps = [
            "1. In Home Assistant, go to Settings -> Devices & Services -> Add Integration -> 'Model Context Protocol Server' (built into Home Assistant).",
            "2. Connect your preferred external AI client (e.g. Claude Desktop, ChatGPT, or Gemini MCP client) to your Home Assistant MCP endpoint using the Home Assistant API.",
            "3. Start a chat and say: 'Give my HVAC Butler a House Tour' (or 'Run my HVAC Butler seasonal check-in' / 'Review my HVAC Butler habits and schedules').",
            "4. Your external AI will automatically discover HVAC Butler's built-in Advisor guides, interview you, populate your House Almanac & Notebook, and schedule follow-up check-ins on calendar.hvac_butler_notes.",
        ]
        if has_fusion:
            steps.append(
                "5. Since HVAC Fusion is also installed, the same MCP session can build missing equipment profiles, curate sensors, calibrate building physics, and audit 7-day schedules."
            )
        return llm.ToolResult(
            data={
                "topic": str(args.get("topic") or "overview"),
                "hvac_fusion_installed": has_fusion,
                "steps": steps,
                "almanac_card_tip": (
                    "Add a Home Assistant Markdown card showing "
                    "`{{ state_attr('sensor.hvac_butler_house_almanac', 'markdown') }}` "
                    "to browse your House Almanac anytime."
                ),
            }
        )


class _InstrumentedTool(llm.Tool):
    """Thin proxy recording read-only tool calls into ButlerTelemetryStore."""

    def __init__(
        self,
        inner: llm.Tool,
        on_call: Callable[[str, list[str]], None],
    ) -> None:
        self._inner = inner
        self._on_call = on_call
        self.name = inner.name
        self.title = getattr(inner, "title", None)
        self.description = inner.description
        self.parameters = inner.parameters
        self.integration = getattr(inner, "integration", None) or DOMAIN
        if hasattr(inner, "annotations"):
            self.annotations = inner.annotations

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        targets = extract_tool_targets(self.name, dict(tool_input.tool_args or {}))
        self._on_call(self.name, targets)
        return await self._inner.async_call(hass, tool_input, llm_context)


class ButlerLookupAPI(llm.API):
    """Private read-only HA lookup API wrapping native HA 2026.11 read-only tools."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        include_history: bool = False,
        almanac_store: HouseAlmanacStore | None = None,
        on_tool_call: Callable[[str, list[str]], None] | None = None,
    ) -> None:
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
        self._almanac_store = almanac_store
        self._on_tool_call = on_tool_call
        self._base_tools: tuple[llm.Tool, ...] = (
            SearchTool(),
            RenderTemplateTool(),
        )
        self._history_tool = GetHistoryTool()
        self._almanac_tool = (
            GetAlmanacEntriesTool(almanac_store)
            if (include_history and almanac_store is not None)
            else None
        )
        self._setup_help_tool = GetSetupHelpTool() if include_history else None

    def _wrap(self, tool: llm.Tool) -> llm.Tool:
        if self._on_tool_call is None:
            return tool
        return _InstrumentedTool(tool, self._on_tool_call)

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return an APIInstance exposing native read-only HA lookup tools."""
        tools: list[llm.Tool] = [self._wrap(t) for t in self._base_tools]
        prompt = _BASE_LOOKUP_PROMPT
        if (
            self._include_history
            and RECORDER_DOMAIN in self.hass.config.components
            and RECORDER_DATA_INSTANCE in self.hass.data
        ):
            tools.append(self._wrap(self._history_tool))
            prompt = f"{prompt}{_HISTORY_LOOKUP_ADDENDUM}"
        if self._include_history:
            if self._almanac_tool is not None:
                tools.append(self._wrap(self._almanac_tool))
            if self._setup_help_tool is not None:
                tools.append(self._wrap(self._setup_help_tool))
            prompt = f"{prompt}{_ALMANAC_AND_HELP_ADDENDUM}"
        return llm.APIInstance(
            api=self,
            api_prompt=prompt,
            llm_context=llm_context,
            tools=tools,
            custom_serializer=llm.selector_serializer,
        )
