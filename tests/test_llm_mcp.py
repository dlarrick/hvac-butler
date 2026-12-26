"""End-to-end tests for HVAC Butler admin MCP tools, Advisor guide store & UI structure."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import probatio
import pytest
from homeassistant.components import llm as ha_llm
from homeassistant.components.schedule.const import DOMAIN as SCHEDULE_DOMAIN
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.llm import (
    LLM_API_ASSIST,
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    ToolInput,
)
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hvac_butler import advisor_store
from custom_components.hvac_butler import llm as butler_llm
from custom_components.hvac_butler.advisor_store import (
    _resolve_safe_skill_url,
    async_get_advisor_guide,
    safe_contained_path,
)
from custom_components.hvac_butler.const import (
    CONF_AI_TASK_ENTITY,
    CONF_ALARM_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_MAX_AI_DELTA_F,
    CONF_MAX_COOL_TEMP,
    CONF_MAX_HEAT_TEMP,
    CONF_MIN_COOL_TEMP,
    CONF_MIN_HEAT_TEMP,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_FALLBACK_ENTITIES,
    DAYS_OF_WEEK,
    DOMAIN,
    AdvisorGuideSource,
)
from custom_components.hvac_butler.llm import async_get_tools
from custom_components.hvac_butler.ui_structure import (
    _read_strings_sync,
    build_ui_structure,
)


class _FakeScheduleCollection:
    def __init__(self, initial: dict[str, dict[str, Any]] | None = None) -> None:
        self.data: dict[str, dict[str, Any]] = dict(initial or {})

    async def async_create_item(self, data: dict[str, Any]) -> dict[str, Any]:
        slug = data.get("name", "sched").lower().replace(" ", "_")
        item = {"id": slug, **data}
        self.data[slug] = item
        return item

    async def async_update_item(
        self, item_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        merged = {**self.data.get(item_id, {}), **updates, "id": item_id}
        self.data[item_id] = merged
        return merged


def _wire_schedule_storage(
    hass: HomeAssistant, collection: _FakeScheduleCollection
) -> None:
    class _Owner:
        storage_collection = collection

    owner = _Owner()

    def _handler() -> None:
        pass

    _handler.__self__ = owner  # type: ignore[attr-defined]
    hass.data.setdefault("websocket_api", {})["schedule/update"] = (_handler, {})


def _make_llm_ctx() -> LLMContext:
    return LLMContext(
        platform=DOMAIN,
        context=None,
        language="en",
        assistant=None,
        device_id=None,
    )


async def _call_tool(
    hass: HomeAssistant, tools_by_name: dict[str, Any], name: str, args: dict[str, Any]
):
    return await tools_by_name[name].async_call(
        hass, ToolInput(tool_name=name, tool_args=args), _make_llm_ctx()
    )


def _baseline_week(heat: float = 68.0, cool: float = 74.0) -> dict[str, list[dict]]:
    return {
        day: [
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {"hvac_mode": "heat_cool", "heat_to": heat, "cool_to": cool},
            }
        ]
        for day in DAYS_OF_WEEK
    }


def test_llm_tools_strictly_admin_only_and_openapi_valid(hass: HomeAssistant) -> None:
    """Admin MCP tools register only on LLM_API_HOME_ASSISTANT, never on LLM_API_ASSIST."""
    ctx = _make_llm_ctx()
    assert async_get_tools(hass, ctx, LLM_API_ASSIST) is None
    assert async_get_tools(hass, ctx, "other_api") is None

    llm_tools = async_get_tools(hass, ctx, LLM_API_HOME_ASSISTANT)
    assert llm_tools is not None
    assert "hvac_butler__get_advisor_guide" in llm_tools.prompt
    assert len(llm_tools.tools) == 13
    names = {t.name for t in llm_tools.tools}
    assert names == {
        "hvac_butler__get_advisor_guide",
        "hvac_butler__get_ui_structure",
        "hvac_butler__get_snapshot",
        "hvac_butler__get_presence_history",
        "hvac_butler__get_space_schedules",
        "hvac_butler__update_space_schedule",
        "hvac_butler__update_almanac",
        "hvac_butler__update_notebook",
        "hvac_butler__update_advisor_checkins",
        "hvac_butler__update_weather_hierarchy",
        "hvac_butler__update_space_config",
        "hvac_butler__export_config_backup",
        "hvac_butler__restore_config_backup",
    }
    schemas_by_name: dict[str, dict[str, Any]] = {}
    for tool in llm_tools.tools:
        assert tool.integration == DOMAIN
        schema = probatio.to_openapi(tool.parameters, openapi_version="3.1.0")
        assert schema["type"] == "object"
        schemas_by_name[tool.name] = schema

    sched_days = schemas_by_name["hvac_butler__update_space_schedule"]["properties"][
        "days"
    ]
    assert "monday" in sched_days["properties"]
    assert (
        "hvac_mode"
        in sched_days["properties"]["monday"]["items"]["properties"]["data"][
            "properties"
        ]
    )
    nb_action = schemas_by_name["hvac_butler__update_notebook"]["properties"][
        "actions"
    ]["items"]["properties"]
    assert {"action", "scope", "triggers", "text"} <= set(nb_action)
    assert (
        schemas_by_name["hvac_butler__get_presence_history"]["properties"][
            "include_journal_days"
        ]["maximum"]
        == 7
    )


@pytest.mark.asyncio
async def test_ha_llm_platform_dispatch_protocol(hass: HomeAssistant) -> None:
    """HA homeassistant.components.llm.async_get_tools dispatches cleanly to butler_llm."""

    class _FakePlatforms:
        async def async_get_platforms(self) -> dict[str, Any]:
            return {DOMAIN: butler_llm}

    hass.data[ha_llm.DATA_PLATFORMS] = _FakePlatforms()
    ctx = _make_llm_ctx()

    admin_res = await ha_llm.async_get_tools(hass, ctx, LLM_API_HOME_ASSISTANT)
    assert len(admin_res.tools) == 13
    assert admin_res.prompt and "hvac_butler__get_advisor_guide" in admin_res.prompt

    assist_res = await ha_llm.async_get_tools(hass, ctx, LLM_API_ASSIST)
    assert assist_res.tools == []
    assert assist_res.prompt is None


def test_ui_structure_matches_strings_json_verbatim() -> None:
    """ui_structure stays synchronized verbatim with strings.json."""
    strings = _read_strings_sync()
    tree = build_ui_structure(strings)
    opts = strings["options"]["step"]
    assert tree["root_menu"] == opts["init"]["menu_options"]
    assert (
        tree["menus"]["global_settings"]["sections"]["safety_bounds"]["name"]
        == opts["global_settings"]["sections"]["safety_bounds"]["name"]
    )
    assert "Save & Finish" in tree["commit_required"]
    assert "change_ai_task_entity" in tree["gui_only_tasks"]
    assert "edit_safety_bounds" in tree["gui_only_tasks"]


def test_advisor_security_helpers(tmp_path: Path) -> None:
    """Path containment and URL anti-SSRF reject traversal and cross-origin URLs."""
    assert safe_contained_path(tmp_path, "skills", "guide.md") is not None
    assert safe_contained_path(tmp_path, "..", "escape.md") is None
    assert safe_contained_path(tmp_path, "sub/file.md") is None

    base = "https://dlarrick.github.io/hvac-profiles/advisor/v1/"
    assert (
        _resolve_safe_skill_url(base, "skills/butler_house_tour.md")
        == "https://dlarrick.github.io/hvac-profiles/advisor/v1/skills/butler_house_tour.md"
    )
    assert _resolve_safe_skill_url(base, "https://evil.example/a.md") is None
    assert _resolve_safe_skill_url(base, "../secret.md") is None
    assert _resolve_safe_skill_url(base, "/abs.md") is None


@pytest.mark.asyncio
async def test_advisor_store_bundled_fallback_and_sha256_fail_closed(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Bundled guides serve offline; mismatched remote SHA-256 falls back fail-closed."""
    with (
        patch.object(advisor_store, "get_advisor_cache_dir", return_value=tmp_path),
        patch.object(advisor_store, "_get_clientsession_safe", return_value=None),
    ):
        idx = await async_get_advisor_guide(hass, topic="index")
        assert idx["index_source"] == AdvisorGuideSource.BUNDLED.value
        ids = {g["id"] for g in idx["guides"]}
        assert ids == {
            "butler_house_tour",
            "butler_habit_and_tuneup_review",
            "schedule_efficiency_audit",
        }
        guide = await async_get_advisor_guide(hass, topic="butler_house_tour")
        assert guide["source"] == AdvisorGuideSource.BUNDLED.value
        assert "Notebook Litmus Test" in guide["content"]

    # Remote guide with mismatched SHA-256 must fail closed to bundled guide
    fake_md = "# Tampered Guide"
    good_sha = hashlib.sha256(b"# Expected Guide").hexdigest()
    fake_index = json.dumps(
        {
            "version": 1,
            "skills": [
                {
                    "id": "butler_house_tour",
                    "title": "Remote Tour",
                    "description": "Remote desc",
                    "integrations": ["hvac_butler"],
                    "url": "skills/butler_house_tour.md",
                    "sha256": good_sha,
                }
            ],
        }
    )

    async def _fake_fetch(_session, url: str, _etag):
        if url.endswith("index.json"):
            return 200, fake_index, '"etag1"'
        return 200, fake_md, '"etag2"'

    with (
        patch.object(advisor_store, "get_advisor_cache_dir", return_value=tmp_path),
        patch.object(advisor_store, "_get_clientsession_safe", return_value=object()),
        patch.object(advisor_store, "_fetch_with_etag", side_effect=_fake_fetch),
    ):
        res = await async_get_advisor_guide(hass, topic="butler_house_tour")
        assert res["source"] == AdvisorGuideSource.BUNDLED.value
        assert "# Tampered Guide" not in res["content"]


@pytest.mark.asyncio
async def test_mcp_tools_end_to_end_snapshot_memory_schedules_config_and_backup(
    hass: HomeAssistant,
) -> None:
    """Exercise all MCP tools end-to-end including strict safety & restore invariants."""
    ent_reg = er.async_get(hass)
    occ_ent = ent_reg.async_get_or_create(
        SCHEDULE_DOMAIN,
        SCHEDULE_DOMAIN,
        "occ_storage_uid",
        suggested_object_id="lr_occupied",
    )
    unocc_ent = ent_reg.async_get_or_create(
        SCHEDULE_DOMAIN,
        SCHEDULE_DOMAIN,
        "unocc_storage_uid",
        suggested_object_id="lr_unoccupied",
    )
    butler_ent = ent_reg.async_get_or_create(
        SCHEDULE_DOMAIN,
        SCHEDULE_DOMAIN,
        "lr_butler_uid",
        suggested_object_id="living_room_butler",
    )
    foreign_ent = ent_reg.async_get_or_create(
        SCHEDULE_DOMAIN,
        SCHEDULE_DOMAIN,
        "foreign_uid",
        suggested_object_id="porch_lights",
    )

    collection = _FakeScheduleCollection(
        {
            "occ_storage_uid": {"name": "LR Occupied", **_baseline_week(68.0, 74.0)},
            "unocc_storage_uid": {
                "name": "LR Unoccupied",
                **_baseline_week(62.0, 78.0),
            },
            "lr_butler_uid": {
                "name": "Living Room Butler",
                "icon": "mdi:robot-outline",
                **_baseline_week(68.0, 74.0),
            },
            "foreign_uid": {
                "name": "Porch Lights",
                **{
                    day: [
                        {
                            "from": "18:00:00",
                            "to": "22:00:00",
                            "data": {"brightness": 80},
                        }
                    ]
                    if day == "monday"
                    else []
                    for day in DAYS_OF_WEEK
                },
            },
        }
    )
    _wire_schedule_storage(hass, collection)

    async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        eid = call.data["entity_id"]
        reg = ent_reg.async_get(eid)
        item = collection.data.get(reg.unique_id) if reg and reg.unique_id else None
        if item:
            return {eid: {d: item.get(d, []) for d in DAYS_OF_WEEK}}
        return {eid: {d: [] for d in DAYS_OF_WEEK}}

    hass.services.async_register(
        SCHEDULE_DOMAIN,
        "get_schedule",
        _handle_get_schedule,
        supports_response=SupportsResponse.ONLY,
    )

    hass.states.async_set("weather.primary", "cloudy", {"temperature": 35.0})
    hass.states.async_set("weather.backup", "cloudy", {"temperature": 36.0})
    hass.states.async_set("alarm_control_panel.home", "disarmed")
    hass.states.async_set("person.alice", "home")
    hass.states.async_set("binary_sensor.lr_motion", "off", {"device_class": "motion"})
    hass.states.async_set(
        "binary_sensor.lr_extra", "off", {"device_class": "occupancy"}
    )
    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            "friendly_name": "Living Room Space",
            "space_id": "living_room",
            "current_temperature": 68.0,
            "preset_mode": "Butler",
            "preset_modes": ["Butler", "Occupied"],
            "hvac_modes": ["heat_cool", "heat", "cool", "off"],
            "schedule_editing": False,
        },
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HVAC Butler",
        data={
            CONF_NAME: "HVAC Butler",
            CONF_AI_TASK_ENTITY: "ai_task.original",
            CONF_WEATHER_ENTITY: "weather.primary",
            CONF_WEATHER_FALLBACK_ENTITIES: [],
            CONF_ALARM_ENTITY: "alarm_control_panel.home",
            CONF_MIN_HEAT_TEMP: 55.0,
            CONF_MAX_HEAT_TEMP: 75.0,
            CONF_MIN_COOL_TEMP: 68.0,
            CONF_MAX_COOL_TEMP: 82.0,
            CONF_MAX_AI_DELTA_F: 4.0,
            CONF_SPACES: [
                {
                    CONF_CLIMATE_ENTITY: "climate.living_room_space",
                    CONF_OCCUPIED_SCHEDULE: occ_ent.entity_id,
                    CONF_UNOCCUPIED_SCHEDULE: unocc_ent.entity_id,
                    CONF_DEFAULT_MODE: "occupied",
                    CONF_PRESENCE_SENSORS: ["binary_sensor.lr_motion"],
                    "space_notes": "Legacy stale note",
                }
            ],
            "house_notes": "Legacy house note",
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Seed one journal entry with block diffs + one briefing with messages to test compact flags
    coord = next(iter(hass.data[DOMAIN].values()))
    await coord.journal.async_append(
        {
            "kind": "intraday",
            "trigger": {"type": "manual_intraday", "label": "Manual Check"},
            "spaces": {
                "living_room": {
                    "name": "Living Room",
                    "changed": True,
                    "summary": "Warmed room",
                    "before_blocks": {"monday": _baseline_week(68.0, 74.0)["monday"]},
                    "after_blocks": {"monday": _baseline_week(69.0, 74.0)["monday"]},
                }
            },
            "raw_response": '{"secret": true}',
        }
    )
    await coord.journal.async_record_briefing(
        {
            "session_id": "sess_1",
            "status": "committed",
            "messages": [
                {"role": "user", "content": "Heat loft to 68 for 2 hours"},
                {
                    "role": "assistant",
                    "content": "Ready to apply — click Save & Apply.",
                },
            ],
            "calendar_actions": [],
            "note_actions": [],
            "speaker": "Alice",
        }
    )

    llm_tools = async_get_tools(hass, _make_llm_ctx(), LLM_API_HOME_ASSISTANT)
    assert llm_tools is not None
    tools = {t.name: t for t in llm_tools.tools}

    # 1. Snapshot: pending weather before first fetch, compact defaults vs. full detail flags
    snap = await _call_tool(hass, tools, "hvac_butler__get_snapshot", {})
    assert not snap.error
    assert snap.data["integration"] == DOMAIN
    assert snap.data["weather_status"]["source"] == "pending"
    assert len(snap.data["advisor_checkins"]) == 1
    assert "by_context" in snap.data["telemetry"]
    assert (
        "before_blocks" not in snap.data["recent_journal"][0]["spaces"]["living_room"]
    )
    assert "messages" not in snap.data["recent_briefings"][0]
    assert snap.data["recent_briefings"][0]["message_count"] == 2
    assert "Heat loft" in snap.data["recent_briefings"][0]["last_user_message"]
    initial_checkin_uid = snap.data["advisor_checkins"][0]["uid"]

    snap_full = await _call_tool(
        hass,
        tools,
        "hvac_butler__get_snapshot",
        {"include_journal_details": True, "include_briefing_transcripts": True},
    )
    assert not snap_full.error
    assert (
        "before_blocks" in snap_full.data["recent_journal"][0]["spaces"]["living_room"]
    )
    assert len(snap_full.data["recent_briefings"][0]["messages"]) == 2

    # 2. Export backup before edits (legacy house_notes / space_notes stripped)
    backup_res = await _call_tool(hass, tools, "hvac_butler__export_config_backup", {})
    assert not backup_res.error
    backup_doc = backup_res.data
    assert backup_doc["integration"] == DOMAIN
    assert "house_notes" not in backup_doc["options"]
    assert "space_notes" not in backup_doc["options"][CONF_SPACES][0]

    # 3. Uniform batch actions: Almanac + Notebook + Check-ins (atomic multi-action)
    alm_res = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_almanac",
        {
            "actions": [
                {
                    "action": "upsert",
                    "slug": "layout",
                    "title": "House Layout",
                    "summary": "Victorian with sunroom.",
                    "content": "Sunroom off kitchen is unconditioned.",
                }
            ]
        },
    )
    assert not alm_res.error
    assert alm_res.data["counts"]["added"] == 1

    # Atomic failure on Almanac batch leaves store untouched
    bad_alm = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_almanac",
        {
            "actions": [
                {
                    "action": "upsert",
                    "slug": "sensors",
                    "title": "Sensors",
                    "summary": "Sensor notes.",
                    "content": "Should roll back.",
                },
                {"action": "delete", "slug": "nonexistent_slug"},
            ]
        },
    )
    assert bad_alm.error
    assert coord.almanac_store.get_entry("sensors") is None

    nb_res = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_notebook",
        {
            "actions": [
                {
                    "action": "add",
                    "scope": "house",
                    "text": "Doug: away Mon-Thu, WFH Fri (First Floor).",
                }
            ]
        },
    )
    assert not nb_res.error
    assert nb_res.data["counts"]["added"] == 1

    chk_batch = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_advisor_checkins",
        {
            "actions": [
                {"action": "delete", "uid": initial_checkin_uid},
                {
                    "action": "upsert",
                    "summary": "HVAC Advisor: Spring Check-In",
                    "description": "Swap winter rules to summer.",
                    "start": "2027-04-17",
                    "all_day": True,
                    "advisor_topic": "butler_habit_and_tuneup_review",
                },
            ]
        },
    )
    assert not chk_batch.error
    assert chk_batch.data["counts"] == {"added": 1, "updated": 0, "deleted": 1}

    # 4. Schedule read + guarded writes (Butler-owned rejected, baseline updated)
    sched_read = await _call_tool(hass, tools, "hvac_butler__get_space_schedules", {})
    assert not sched_read.error
    lr_scheds = {s["role"]: s for s in sched_read.data["spaces"][0]["schedules"]}
    assert lr_scheds["occupied"]["editable"] is True
    assert lr_scheds["butler"]["editable"] is False
    assert lr_scheds["butler"]["is_butler_owned"] is True

    # Refuse Butler-owned write
    bad_butler = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_schedule",
        {
            "entity_id": butler_ent.entity_id,
            "days": {"monday": _baseline_week(67.0, 74.0)["monday"]},
        },
    )
    assert bad_butler.error

    # Refuse foreign/unbound schedule write
    bad_foreign = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_schedule",
        {
            "entity_id": foreign_ent.entity_id,
            "days": {"monday": _baseline_week(67.0, 74.0)["monday"]},
        },
    )
    assert bad_foreign.error

    # Refuse write while space schedule_editing lock is active
    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            **hass.states.get("climate.living_room_space").attributes,
            "schedule_editing": True,
        },
    )
    locked_res = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_schedule",
        {
            "entity_id": occ_ent.entity_id,
            "days": {"monday": _baseline_week(67.0, 74.0)["monday"]},
        },
    )
    assert locked_res.error
    assert "locked" in locked_res.data["error"].lower()

    # Unlock and perform valid update
    hass.states.async_set(
        "climate.living_room_space",
        "heat_cool",
        {
            **hass.states.get("climate.living_room_space").attributes,
            "schedule_editing": False,
        },
    )
    ok_sched = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_schedule",
        {
            "entity_id": occ_ent.entity_id,
            "days": {"monday": _baseline_week(67.0, 74.0)["monday"]},
        },
    )
    assert not ok_sched.error
    assert collection.data["occ_storage_uid"]["monday"][0]["data"]["heat_to"] == 67.0

    # 5. Update weather hierarchy and space config
    w_res = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_weather_hierarchy",
        {
            "weather_entity": "weather.primary",
            "weather_fallback_entities": ["weather.backup"],
        },
    )
    assert not w_res.error
    assert w_res.data["after"][CONF_WEATHER_FALLBACK_ENTITIES] == ["weather.backup"]

    sp_res = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_config",
        {
            "space_id": "living_room",
            "presence_sensors": ["binary_sensor.lr_motion", "binary_sensor.lr_extra"],
            "default_mode": "unoccupied",
        },
    )
    assert not sp_res.error
    assert sp_res.data["after"][CONF_DEFAULT_MODE] == "unoccupied"

    # 6. Restore rejects version mismatch AND preserves GUI-only safety fields
    bad_ver = {**backup_doc, "version": "9.9.9"}
    bad_restore = await _call_tool(
        hass, tools, "hvac_butler__restore_config_backup", {"backup": bad_ver}
    )
    assert bad_restore.error
    assert "Version mismatch" in bad_restore.data["error"]

    # Reject unknown uid on advisor check-in batch upsert (atomic — never mutates on failure)
    bad_chk = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_advisor_checkins",
        {
            "actions": [
                {
                    "action": "upsert",
                    "summary": "Should Roll Back",
                    "start": "2027-05-01",
                },
                {
                    "action": "upsert",
                    "uid": "adv_does_not_exist",
                    "summary": "Should Fail",
                    "start": "2027-05-02",
                },
            ]
        },
    )
    assert bad_chk.error
    assert len(coord.calendar_store.get_advisor_checkins()) == 1

    # Untouched weekdays preserve 24:00:00 even if schedule.get_schedule returns dt_time.max
    collection.data["occ_storage_uid"]["tuesday"] = [
        {
            "from": dt_time(0, 0),
            "to": dt_time.max,
            "data": {"hvac_mode": "heat_cool", "heat_to": 68.0, "cool_to": 74.0},
        }
    ]
    ok_sched2 = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_schedule",
        {
            "entity_id": occ_ent.entity_id,
            "days": {"wednesday": _baseline_week(66.5, 74.0)["wednesday"]},
        },
    )
    assert not ok_sched2.error
    assert collection.data["occ_storage_uid"]["tuesday"][0]["to"] == "24:00:00"

    # Atomic restore: invalid almanac entry must NOT overwrite live Notebook
    bad_almanac_backup = json.loads(json.dumps(backup_doc))
    bad_almanac_backup["notebook"] = []
    bad_almanac_backup["almanac"] = [{"slug": "BAD SLUG", "title": "", "content": ""}]
    atomic_fail = await _call_tool(
        hass,
        tools,
        "hvac_butler__restore_config_backup",
        {"backup": bad_almanac_backup},
    )
    assert atomic_fail.error
    snap_after_fail = await _call_tool(hass, tools, "hvac_butler__get_snapshot", {})
    assert len(snap_after_fail.data["notebook"]) == 1

    # Tamper with GUI-only fields in backup — restore must preserve current GUI values
    tampered_backup = json.loads(json.dumps(backup_doc))
    tampered_backup["options"][CONF_AI_TASK_ENTITY] = "ai_task.evil"
    tampered_backup["options"][CONF_MIN_HEAT_TEMP] = 35.0
    restore_res = await _call_tool(
        hass, tools, "hvac_butler__restore_config_backup", {"backup": tampered_backup}
    )
    assert not restore_res.error
    assert restore_res.data["restored"] is True
    assert entry.options[CONF_AI_TASK_ENTITY] == "ai_task.original"
    assert entry.options[CONF_MIN_HEAT_TEMP] == 55.0
    assert entry.options[CONF_WEATHER_FALLBACK_ENTITIES] == []

    # 7. Presence history scopes strictly to Butler entities
    now_iso = datetime.now(UTC).isoformat()
    start_iso = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    bad_hist = await _call_tool(
        hass,
        tools,
        "hvac_butler__get_presence_history",
        {
            "start_time": start_iso,
            "end_time": now_iso,
            "entity_ids": ["sensor.unconfigured_secret"],
        },
    )
    assert bad_hist.error
    assert "outside HVAC Butler scope" in bad_hist.data["error"]

    fake_rec = AsyncMock()
    fake_rec.async_add_executor_job = AsyncMock(
        return_value={
            "binary_sensor.lr_motion": [
                {"state": "off", "last_updated": start_iso, "attributes": {}},
                {"state": "on", "last_updated": now_iso, "attributes": {}},
            ],
            "person.alice": [
                {"state": "not_home", "last_updated": start_iso, "attributes": {}},
                {"state": "home", "last_updated": now_iso, "attributes": {}},
            ],
        }
    )
    with patch("homeassistant.components.recorder.get_instance", return_value=fake_rec):
        ok_hist = await _call_tool(
            hass,
            tools,
            "hvac_butler__get_presence_history",
            {
                "start_time": start_iso,
                "end_time": now_iso,
                "entity_ids": ["binary_sensor.lr_motion", "person.alice"],
                "include_journal_days": 2,
            },
        )
    assert not ok_hist.error
    assert ok_hist.data["total_events"] == 4
    assert ok_hist.data["entities"]["person.alice"]["role"] == "person"
    assert "recent_journal" in ok_hist.data
    assert (
        "before_blocks"
        not in ok_hist.data["recent_journal"][0]["spaces"]["living_room"]
    )

    # Default entity_ids query includes person.* alongside presence sensors and alarm
    with patch("homeassistant.components.recorder.get_instance", return_value=fake_rec):
        default_hist = await _call_tool(
            hass,
            tools,
            "hvac_butler__get_presence_history",
            {"start_time": start_iso, "end_time": now_iso},
        )
    assert not default_hist.error
    assert "person.alice" in default_hist.data["entities"]
    # Verify 9-arg get_significant_states (significant_changes_only=False, minimal_response=False)
    call_args = fake_rec.async_add_executor_job.call_args.args
    assert call_args[-2:] == (False, False)

    # Global max_events cap reserves fair baseline across entities
    with patch("homeassistant.components.recorder.get_instance", return_value=fake_rec):
        capped_hist = await _call_tool(
            hass,
            tools,
            "hvac_butler__get_presence_history",
            {
                "start_time": start_iso,
                "end_time": now_iso,
                "entity_ids": ["binary_sensor.lr_motion", "person.alice"],
                "max_events": 2,
            },
        )
    assert not capped_hist.error
    assert capped_hist.data["total_events"] == 2
    assert capped_hist.data["truncated"] is True
    assert capped_hist.data["entities"]["binary_sensor.lr_motion"]["event_count"] == 1
    assert capped_hist.data["entities"]["person.alice"]["event_count"] == 1

    # 8. Weather-gated playbook triggers dict round-trips through MCP schema
    pb_res = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_notebook",
        {
            "actions": [
                {
                    "action": "add",
                    "scope": "playbook",
                    "name": "Snowstorm",
                    "triggers": {"conditions": ["snowy"], "temp_below_f": 32},
                    "text": "Pre-heat +2F before heavy snow.",
                }
            ]
        },
    )
    assert not pb_res.error
    assert pb_res.data["counts"]["added"] == 1
    assert pb_res.data["affected"][0]["triggers"] == {
        "conditions": ["snowy"],
        "temp_below_f": 32.0,
    }

    # 9. Schedule update enforces configured Butler guardrails (min_heat_temp=55.0)
    below_min = await _call_tool(
        hass,
        tools,
        "hvac_butler__update_space_schedule",
        {
            "entity_id": occ_ent.entity_id,
            "days": {
                "monday": [
                    {
                        "from": "00:00:00",
                        "to": "24:00:00",
                        "data": {
                            "hvac_mode": "heat_cool",
                            "heat_to": 50.0,
                            "cool_to": 74.0,
                        },
                    }
                ]
            },
        },
    )
    assert below_min.error
    assert "55.0" in below_min.data["error"]
