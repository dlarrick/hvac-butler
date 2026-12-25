"""Tests for ButlerLookupAPI (private read-only native HA 2026.11 LLM tools) and O(1) checks."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import probatio
import pytest
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.const import Platform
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
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler import coordinator as coord_mod
from custom_components.hvac_butler.butler_llm_api import (
    ButlerLookupAPI,
    area_exists,
    entity_exists,
    resolve_area_entity_ids,
)
from custom_components.hvac_butler.const import (
    BUTLER_BRIEFING_LOOKUP_API_ID,
    BUTLER_LOOKUP_API_ID,
    CONF_AI_TASK_ENTITY,
    DOMAIN,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator


def _make_llm_context() -> llm.LLMContext:
    return llm.LLMContext(
        platform=DOMAIN,
        context=None,
        language=None,
        assistant="ai_task",
        device_id=None,
        agent_id="ai_task.test",
    )


async def _call_api_tool(
    hass: HomeAssistant,
    api_inst: llm.APIInstance,
    tool_name: str,
    tool_args: dict,
) -> dict:
    """Invoke a tool on `api_inst` directly (avoids needing optional `hassil` trace deps)."""
    tool = next(t for t in api_inst.tools if t.name == tool_name)
    res = await tool.async_call(
        hass,
        llm.ToolInput(tool_name=tool_name, tool_args=tool_args),
        api_inst.llm_context,
    )
    assert isinstance(res, llm.ToolResult)
    return res.data


@pytest.mark.asyncio
async def test_butler_lookup_api_wraps_native_read_only_tools(
    hass: HomeAssistant,
) -> None:
    """ButlerLookupAPI exposes native SearchTool + RenderTemplateTool (+ GetHistoryTool for Call Butler)."""
    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)

    lr_area = area_reg.async_create("Living Room")
    lamp = ent_reg.async_get_or_create(
        Platform.LIGHT, "test_dev", "lr_lamp", suggested_object_id="lr_reading_lamp"
    )
    ent_reg.async_update_entity(lamp.entity_id, area_id=lr_area.id)
    hass.states.async_set(lamp.entity_id, "on", {"friendly_name": "Reading Lamp"})
    hass.states.async_set("person.doug", "Train Station", {"friendly_name": "Doug"})

    # 1. Runtime lookup API (Nightly / Intraday): SearchTool + RenderTemplateTool only
    runtime_api = ButlerLookupAPI(hass, include_history=False)
    assert runtime_api.requires_admin is False
    runtime_inst = await llm.async_get_authorized_api_instance(
        runtime_api, _make_llm_context()
    )
    assert runtime_inst.api.id == BUTLER_LOOKUP_API_ID
    assert {t.name for t in runtime_inst.tools} == {
        "search__search",
        "homeassistant__render_template",
    }
    for tool in runtime_inst.tools:
        assert tool.annotations.read_only is True
        spec = probatio.to_openapi(
            tool.parameters, custom_serializer=runtime_inst.custom_serializer
        )
        assert spec["type"] == "object"

    # Execute native search__search
    search_res = await _call_api_tool(
        hass, runtime_inst, "search__search", {"query": "reading"}
    )
    assert lamp.entity_id in search_res["entity"]["results"]

    # Execute native homeassistant__render_template
    tpl_res = await _call_api_tool(
        hass,
        runtime_inst,
        "homeassistant__render_template",
        {"template": "{{ states('person.doug') }}"},
    )
    assert tpl_res["result"] == "Train Station"

    # 2. Briefing lookup API (Call Butler): adds history__get_history only when recorder is loaded
    briefing_api = ButlerLookupAPI(hass, include_history=True)
    brief_no_rec = await llm.async_get_authorized_api_instance(
        briefing_api, _make_llm_context()
    )
    assert brief_no_rec.api.id == BUTLER_BRIEFING_LOOKUP_API_ID
    assert "history__get_history" not in {t.name for t in brief_no_rec.tools}

    hass.config.components.add(RECORDER_DOMAIN)
    hass.data[RECORDER_DATA_INSTANCE] = object()
    try:
        brief_with_rec = await llm.async_get_authorized_api_instance(
            briefing_api, _make_llm_context()
        )
        assert {t.name for t in brief_with_rec.tools} == {
            "search__search",
            "homeassistant__render_template",
            "history__get_history",
            "get_setup_help",
        }
        hist_tool = next(
            t for t in brief_with_rec.tools if t.name == "history__get_history"
        )
        assert hist_tool.annotations.read_only is True
        assert (
            probatio.to_openapi(
                hist_tool.parameters,
                custom_serializer=brief_with_rec.custom_serializer,
            )["type"]
            == "object"
        )
    finally:
        hass.data.pop(RECORDER_DATA_INSTANCE, None)
        hass.config.components.remove(RECORDER_DOMAIN)


@pytest.mark.asyncio
async def test_o1_entity_and_area_existence_and_on_demand_area_resolution(
    hass: HomeAssistant,
) -> None:
    """entity_exists / area_exists are exact O(1) checks; disabled entities are rejected."""
    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    lr_area = area_reg.async_create("Living Room")
    cfg_entry = MockConfigEntry(domain="test_dev", data={})
    cfg_entry.add_to_hass(hass)
    dev = dev_reg.async_get_or_create(
        config_entry_id=cfg_entry.entry_id,
        identifiers={("test_dev", "tv_1")},
        name="Living Room TV",
    )
    dev_reg.async_update_device(dev.id, area_id=lr_area.id)

    lamp = ent_reg.async_get_or_create(
        Platform.LIGHT, "test_dev", "lr_lamp", suggested_object_id="lr_lamp"
    )
    ent_reg.async_update_entity(lamp.entity_id, area_id=lr_area.id)
    tv = ent_reg.async_get_or_create(
        Platform.MEDIA_PLAYER,
        "test_dev",
        "lr_tv",
        suggested_object_id="lr_tv",
        device_id=dev.id,
    )
    disabled = ent_reg.async_get_or_create(
        Platform.LIGHT, "test_dev", "old_lamp", suggested_object_id="old_lamp"
    )
    ent_reg.async_update_entity(
        disabled.entity_id,
        area_id=lr_area.id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    hidden_plug = ent_reg.async_get_or_create(
        Platform.SENSOR, "test_dev", "plug_pwr", suggested_object_id="plug_power"
    )
    ent_reg.async_update_entity(
        hidden_plug.entity_id,
        area_id=lr_area.id,
        hidden_by=er.RegistryEntryHider.USER,
    )
    hass.states.async_set(hidden_plug.entity_id, "45.0")
    hass.states.async_set(disabled.entity_id, "on")
    hass.states.async_set("group.loft_lamps", "off")

    assert entity_exists(hass, lamp.entity_id) is True
    assert entity_exists(hass, lamp.entity_id.upper()) is True
    assert entity_exists(hass, hidden_plug.entity_id) is True
    assert entity_exists(hass, "group.loft_lamps") is True
    assert entity_exists(hass, disabled.entity_id) is False
    assert entity_exists(hass, disabled.entity_id.upper()) is False
    assert entity_exists(hass, lamp.id) is False  # EntityRegistry UUID must not pass
    assert entity_exists(hass, "light.nonexistent") is False

    # Exact canonical area_id only (no fuzzy area-name matching)
    assert area_exists(hass, lr_area.id) is True
    assert area_exists(hass, "Living Room") is False
    assert area_exists(hass, "nonexistent_area") is False

    assert resolve_area_entity_ids(hass, lr_area.id, domain=Platform.LIGHT) == [
        lamp.entity_id
    ]
    assert resolve_area_entity_ids(hass, lr_area.id, domain=Platform.MEDIA_PLAYER) == [
        tv.entity_id
    ]


@pytest.mark.asyncio
async def test_coordinator_uses_direct_ai_task_with_lookup_api_and_remediation(
    hass: HomeAssistant,
) -> None:
    """Coordinator passes ButlerLookupAPI, allows omitted recheck_at, and kicks back invalid non-null recheck_at."""
    coord = HvacButlerCoordinator(
        hass,
        entry_id="test_lookup_wiring",
        config={CONF_AI_TASK_ENTITY: "ai_task.gemini"},
    )
    fake_comp_key = "ai_task_test_comp"
    fake_pref_key = "ai_task_test_pref"
    hass.data[fake_comp_key] = object()
    hass.data[fake_pref_key] = object()

    seen_calls: list[dict] = []
    call_count = 0

    async def _fake_gen(*_args, **kwargs):
        nonlocal call_count
        call_count += 1
        seen_calls.append(kwargs)
        if call_count == 1:
            # First emission has an invalid non-null recheck_at -> validator kicks it back
            return SimpleNamespace(
                as_dict=lambda: {
                    "conversation_id": "c1",
                    "data": '{"spaces": {"first_floor": {"watch": {"triggers": [], "recheck_at": "2026-12-16T18:00:00"}}}}',
                }
            )
        # Second emission omits recheck_at (null) -> accepted cleanly with zero remediation!
        return SimpleNamespace(
            as_dict=lambda: {
                "conversation_id": "c2",
                "data": json.dumps(
                    {
                        "spaces": {
                            "first_floor": {
                                "watch": {
                                    "triggers": [],
                                    "recheck_at": None,
                                    "watching_summary": "Quiet hold (safety ceiling)",
                                }
                            }
                        }
                    }
                ),
            }
        )

    fake_ai_task_mod = SimpleNamespace(
        async_generate_data=AsyncMock(side_effect=_fake_gen)
    )

    with (
        patch.object(coord_mod, "ha_ai_task", fake_ai_task_mod),
        patch.object(coord_mod, "_AI_TASK_DATA_COMPONENT", fake_comp_key),
        patch.object(coord_mod, "_AI_TASK_DATA_PREFERENCES", fake_pref_key),
        patch.object(coord_mod, "_AI_TASK_SUPPORTS_LLM_API", True),
        patch.object(coord_mod, "AI_RETRY_DELAYS_SECONDS", (0, 0)),
    ):
        assert coord.lookup_api_supported is True
        res = await coord._async_call_ai_task(
            "hvac_butler_intraday_revision",
            "Base prompt",
            validator=lambda parsed: coord._validate_spaces_watches(
                parsed, ["first_floor"]
            ),
            enable_lookup_tools=True,
        )
        assert res["spaces"]["first_floor"]["watch"]["recheck_at"] is None
        assert call_count == 2
        assert "timezone offset" in seen_calls[1]["instructions"]
        assert seen_calls[0]["llm_api"].id == BUTLER_LOOKUP_API_ID

        # Call Butler gets the history-enabled briefing lookup API
        await coord._async_call_ai_task(
            "hvac_butler_briefing",
            "Brief prompt",
            enable_lookup_tools=True,
            include_history_tool=True,
        )
        assert seen_calls[-1]["llm_api"].id == BUTLER_BRIEFING_LOOKUP_API_ID

    # Tool-unsupported provider fallback (e.g. Ollama gemma2)
    mock_reject = AsyncMock(
        side_effect=RuntimeError(
            "registry.ollama.ai/library/gemma2 does not support tools"
        )
    )
    fake_reject_mod = SimpleNamespace(async_generate_data=mock_reject)
    service_calls: list[dict] = []

    async def _fake_service(call):
        service_calls.append(dict(call.data))
        return {"data": '{"fallback_ok": true}'}

    hass.services.async_register(
        Platform.AI_TASK,
        "generate_data",
        _fake_service,
        supports_response=True,
    )
    with (
        patch.object(coord_mod, "ha_ai_task", fake_reject_mod),
        patch.object(coord_mod, "_AI_TASK_DATA_COMPONENT", fake_comp_key),
        patch.object(coord_mod, "_AI_TASK_DATA_PREFERENCES", fake_pref_key),
        patch.object(coord_mod, "_AI_TASK_SUPPORTS_LLM_API", True),
    ):
        fb_res = await coord._async_call_ai_task(
            "hvac_butler_intraday_revision",
            "Fallback test",
            enable_lookup_tools=True,
        )
    assert fb_res == {"fallback_ok": True}
    assert len(service_calls) == 1

    # Missing top-level spaces or omitted target space_id triggers remediation error
    assert any(
        "top-level 'spaces'" in e
        for e in coord._validate_spaces_watches({}, ["first_floor"])
    )
    assert any(
        "spaces['loft']" in e
        for e in coord._validate_spaces_watches(
            {
                "spaces": {
                    "first_floor": {
                        "watch": {
                            "triggers": [],
                            "recheck_at": (
                                datetime.now(UTC) + timedelta(hours=3)
                            ).isoformat(),
                        }
                    }
                }
            },
            ["first_floor", "loft"],
        )
    )

    hass.data.pop(fake_comp_key, None)
    hass.data.pop(fake_pref_key, None)
    await coord.async_unload()
