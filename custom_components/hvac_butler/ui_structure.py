"""Structured Options Flow UI tree generated directly from strings.json for MCP guidance."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from .const import SPACE_MENU_ADD_LABEL, SPACE_MENU_BACK_LABEL

_STRINGS_PATH = Path(__file__).resolve().parent / "strings.json"
_STRINGS_CACHE: dict[str, Any] | None = None


def _read_strings_sync() -> dict[str, Any]:
    """Synchronously load strings.json from the integration package."""
    return json.loads(_STRINGS_PATH.read_text(encoding="utf-8"))


async def _async_load_strings(hass: HomeAssistant) -> dict[str, Any]:
    """Load and cache strings.json off the Home Assistant event loop."""
    global _STRINGS_CACHE
    if _STRINGS_CACHE is None:
        _STRINGS_CACHE = await hass.async_add_executor_job(_read_strings_sync)
    return _STRINGS_CACHE


def _step_from_strings(
    options_steps: dict[str, Any],
    step_id: str,
    *,
    dynamic_actions: list[str] | None = None,
    children: dict[str, Any] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Build a compact UI step node using verbatim labels from strings.json."""
    raw = options_steps[step_id]
    node: dict[str, Any] = {"title": raw["title"]}
    if raw.get("description"):
        node["description"] = raw["description"]
    if dynamic_actions:
        node["actions"] = dynamic_actions

    section_field_keys: set[str] = set()
    raw_sections = raw.get("sections")
    if isinstance(raw_sections, dict) and raw_sections:
        sections_out: dict[str, Any] = {}
        for sec_id, sec in raw_sections.items():
            sec_data = sec.get("data", {})
            section_field_keys.update(sec_data.keys())
            sec_node: dict[str, Any] = {"name": sec["name"]}
            if sec.get("description"):
                sec_node["description"] = sec["description"]
            sec_node["fields"] = dict(sec_data)
            sections_out[sec_id] = sec_node
        node["sections"] = sections_out

    raw_data = raw.get("data")
    if isinstance(raw_data, dict):
        fields_out = {k: v for k, v in raw_data.items() if k not in section_field_keys}
        if fields_out:
            node["fields"] = fields_out

    if notes:
        node["notes"] = notes
    if children:
        node["children"] = children
    return node


def build_ui_structure(strings_data: dict[str, Any]) -> dict[str, Any]:
    """Assemble the full Options Flow navigation tree from parsed strings.json."""
    options_steps: dict[str, Any] = strings_data["options"]["step"]
    menu_opts: dict[str, str] = options_steps["init"]["menu_options"]

    entry_path = "Settings -> Devices & Services -> HVAC Butler -> Configure"
    finish_label = menu_opts["finish"]
    global_label = menu_opts["global_settings"]
    spaces_label = menu_opts["spaces_menu"]

    ai_task_label = options_steps["global_settings"]["data"]["ai_task_entity"]
    safety_sec_name = options_steps["global_settings"]["sections"]["safety_bounds"][
        "name"
    ]
    delete_space_label = options_steps["space_edit"]["data"]["delete_space"]
    climate_entity_label = options_steps["space_edit"]["data"]["climate_entity"]

    menus: dict[str, Any] = {
        "global_settings": {
            "menu_label": global_label,
            **_step_from_strings(
                options_steps,
                "global_settings",
                notes=[
                    f"'{ai_task_label}' and all fields under '{safety_sec_name}' are strictly GUI-only for safety.",
                    "Primary & Fallback Weather Entities can also be updated via hvac_butler__update_weather_hierarchy.",
                ],
            ),
        },
        "spaces_menu": {
            "menu_label": spaces_label,
            **_step_from_strings(
                options_steps,
                "spaces_menu",
                dynamic_actions=[
                    SPACE_MENU_ADD_LABEL,
                    "<Space Name> -> opens Edit Space directly",
                    SPACE_MENU_BACK_LABEL,
                ],
                children={
                    "space_add": _step_from_strings(
                        options_steps,
                        "space_add",
                        notes=[
                            "Adding a new space is GUI-only.",
                            "Toggle 'Cancel Add' to exit without creating a space.",
                        ],
                    ),
                    "space_edit": _step_from_strings(
                        options_steps,
                        "space_edit",
                        notes=[
                            f"Changing '{climate_entity_label}' or deleting a space ('{delete_space_label}') is GUI-only.",
                            "Curated presence_sensors, default_mode, and baseline schedule bindings can also be updated via hvac_butler__update_space_config.",
                        ],
                    ),
                },
            ),
        },
    }

    return {
        "entry_path": entry_path,
        "commit_required": (
            f"All sub-menu edits are staged until you return to the root Options menu "
            f"and click '{finish_label}', which saves the configuration and reloads HVAC Butler."
        ),
        "root_menu": dict(menu_opts),
        "gui_only_tasks": {
            "change_ai_task_entity": (
                f"{entry_path} -> {global_label} -> '{ai_task_label}' -> Submit -> '{finish_label}'"
            ),
            "edit_safety_bounds": (
                f"{entry_path} -> {global_label} -> '{safety_sec_name}' section -> "
                f"Submit -> '{finish_label}'"
            ),
            "add_space": (
                f"{entry_path} -> {spaces_label} -> '{SPACE_MENU_ADD_LABEL}' -> "
                f"Submit -> '{SPACE_MENU_BACK_LABEL}' -> '{finish_label}'"
            ),
            "delete_space": (
                f"{entry_path} -> {spaces_label} -> select space -> check "
                f"'{delete_space_label}' -> Submit -> '{SPACE_MENU_BACK_LABEL}' -> '{finish_label}'"
            ),
            "change_space_climate_entity": (
                f"{entry_path} -> {spaces_label} -> select space -> '{climate_entity_label}' -> "
                f"Submit -> '{SPACE_MENU_BACK_LABEL}' -> '{finish_label}'"
            ),
        },
        "menus": menus,
    }


async def async_get_ui_structure(hass: HomeAssistant) -> dict[str, Any]:
    """Return the live Options Flow UI structure generated from strings.json."""
    strings_data = await _async_load_strings(hass)
    return build_ui_structure(strings_data)
