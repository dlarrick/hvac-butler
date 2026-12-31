"""Black-box, time-traveling end-to-end simulation tests for HVAC Butler.

Tests observable behavior across multi-hour timelines using Home Assistant's real
event loop, real state transitions, real point-in-time / call-later timers,
real storage persistence, and scripted (including adversarial) AI responses.

Covers Scenarios S1–S21:
- S1: Exact Dec 26 Movie Night replay (early exit + slow Ecobee hold lag)
- S2: Adversarial Nightly AI emitting already-satisfied certainty.occupied > 70
- S3: Adversarial Intraday AI emitting already-satisfied off watch at 21:15:52
- S4: AI exhausts all 3 retries -> fail-open fallback + journal watch_warnings
- S5: Movie Night ends at 21:30:00.08 with lingering Ecobee occupancy (playbook kept)
- S6: Movie Night runs late past 21:30 sitting still in the dark (SHIELD 'on' only)
- S7: Movie Night without ever turning on light.movie_light (SHIELD 'on' only)
- S8: Mid-movie pause / brief light toggle (< for_minutes) -> zero false wakes
- S9: Natural Movie Night end with all sensors clear -> silent lease renewal (0 AI)
- S10: Fresh arrival 2m ago + certainty.occupied > 70 for 15m -> exact 15m wake
- S11: NumericTrigger already above threshold (steady & wobbling) -> no ticking bomb
- S12: Media player device_class matrix (tv/projector vs speaker)
- S13: armed_away at 20:30 before 21:00 Nightly -> Nightly sees live alarm & sensors
- S14: Nightly <-> Intraday concurrency race -> deterministic causal timestamp order
- S15: Sensor unavailable mid-movie, transient target-state revert, midnight rollover
- S16: Call Butler "Movie night is done now" (update end=now & delete)
- S17: Call Butler "extend Movie Night by 30 minutes" (pre-21:00 & post-21:00)
- S18: "Movie Night" discovered on external calendar functions like Call Butler
- S19: "Movie Night" on multiple calendars with overlapping/differing start/end times
- S20: Simulated HA restart mid-Movie Night preserves active watch (0 spurious wakes)
- S21: Simulated HA restart with expired watch waits for HA started + entities online
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerState,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    CONF_NAME,
    EVENT_HOMEASSISTANT_STARTED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.hvac_butler.const import (
    CONF_AI_TASK_ENTITY,
    CONF_ALARM_ENTITY,
    CONF_CALENDARS,
    CONF_CLIMATE_ENTITY,
    CONF_DEFAULT_MODE,
    CONF_OCCUPIED_SCHEDULE,
    CONF_PRESENCE_SENSORS,
    CONF_SPACES,
    CONF_UNOCCUPIED_SCHEDULE,
    CONF_WEATHER_ENTITY,
    DAYS_OF_WEEK,
    DOMAIN,
    MODE_OCCUPIED,
    MODE_UNOCCUPIED,
    CrudAction,
    NotebookScope,
)
from custom_components.hvac_butler.coordinator import HvacButlerCoordinator
from custom_components.hvac_butler.diagnostics import (
    async_get_config_entry_diagnostics,
)

EST = ZoneInfo("America/New_York")

MOVIE_NIGHT_PLAYBOOK = (
    "Movie Night: 1) Loft: treat as occupied when media_player.shield is "
    "on/playing/paused or light.movie_light is 'on' (ignore motion lulls). "
    "2) First Floor & Primary BR: hold setbacks; require >15 min continuous "
    "motion before waking."
)


def _est(
    year: int, month: int, day: int, hour: int, minute: int, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=EST)


def _week(heat_to: float, cool_to: float) -> dict[str, list[dict[str, Any]]]:
    return {
        day: [
            {
                "from": "00:00:00",
                "to": "24:00:00",
                "data": {
                    "hvac_mode": "heat_cool",
                    "heat_to": heat_to,
                    "cool_to": cool_to,
                },
            }
        ]
        for day in DAYS_OF_WEEK
    }


def _block(
    start: str, end: str, heat_to: float, cool_to: float = 74.0
) -> dict[str, Any]:
    return {
        "from": start,
        "to": end,
        "data": {"hvac_mode": "heat_cool", "heat_to": heat_to, "cool_to": cool_to},
    }


def _extract_context_from_prompt(instructions: str) -> dict[str, Any]:
    """Parse the JSON object following 'Context:' from an AI prompt."""
    marker = "\nContext:\n"
    idx = instructions.find(marker)
    assert idx != -1, f"Prompt missing Context block: {instructions[:200]}"
    tail = instructions[idx + len(marker) :]
    # Strip any retry reminder appended after the closing brace
    retry_idx = tail.find("\n\nIMPORTANT:")
    if retry_idx != -1:
        tail = tail[:retry_idx]
    return json.loads(tail.strip())


def _extract_retry_note(instructions: str) -> str:
    """Return any appended remediation error text from a retry prompt."""
    idx = instructions.find("\n\nIMPORTANT:")
    return instructions[idx:].strip() if idx != -1 else ""


@dataclass
class AICallRecord:
    """Captured black-box record of an AI task invocation."""

    at_local: datetime
    task_name: str
    instructions: str
    context: dict[str, Any]
    retry_note: str
    response: dict[str, Any]


class FakeScheduleCollection:
    """Writable in-memory stand-in for HA's native ScheduleStorageCollection."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    async def async_create_item(self, data: dict[str, Any]) -> dict[str, Any]:
        slug = data["name"].lower().replace(" ", "_")
        item = {"id": slug, **data}
        self.data[slug] = item
        return item

    async def async_update_item(
        self, item_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        item = {"id": item_id, **data}
        self.data[item_id] = item
        return item


class MovieNightHouseHarness:
    """Black-box simulation harness mirroring the Victorian house Loft + First Floor."""

    def __init__(
        self,
        hass: HomeAssistant,
        freezer: Any,
        *,
        start_at: datetime,
        extra_loft_sensors: list[str] | None = None,
        external_calendars: list[str] | None = None,
    ) -> None:
        self.hass = hass
        self.freezer = freezer
        self.now = start_at
        self.collection = FakeScheduleCollection()
        self.ai_calls: list[AICallRecord] = []
        self.ai_handler: Callable[[str, dict[str, Any], str], dict[str, Any]] | None = (
            None
        )
        self.async_ai_hook: Callable[[str, dict[str, Any], str], Any] | None = None
        self.external_calendar_events: dict[str, list[dict[str, Any]]] = {}
        self.loft_sensors = [
            "binary_sensor.tv_side_occupancy",
            "binary_sensor.loft_heat_occupancy",
            "media_player.shield",
            "light.movie_light",
            *(extra_loft_sensors or []),
        ]
        self.external_calendars = list(external_calendars or [])
        self.entry: MockConfigEntry | None = None

        self.occ_loft = _week(68.0, 74.0)
        self.unocc_loft = _week(56.0, 80.0)
        self.occ_ff = _week(68.0, 74.0)
        self.unocc_ff = _week(60.0, 78.0)
        self._retry_patch: Any = None

    def _wire_storage_and_services(self) -> None:
        ws_owner = MagicMock()
        ws_owner.storage_collection = self.collection
        bound = MagicMock()
        bound.__self__ = ws_owner
        self.hass.data.setdefault("websocket_api", {})["schedule/update"] = (
            bound,
            None,
        )

        async def _handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
            eid = call.data["entity_id"]
            if eid == "schedule.loft_occupied":
                return {eid: self.occ_loft}
            if eid == "schedule.loft_unoccupied":
                return {eid: self.unocc_loft}
            if eid == "schedule.first_floor_occupied":
                return {eid: self.occ_ff}
            if eid == "schedule.first_floor_unoccupied":
                return {eid: self.unocc_ff}
            slug = eid.removeprefix("schedule.")
            stored = self.collection.data.get(slug)
            if stored:
                return {eid: {day: stored.get(day, []) for day in DAYS_OF_WEEK}}
            return {eid: {day: [] for day in DAYS_OF_WEEK}}

        async def _handle_get_forecasts(call: ServiceCall) -> dict[str, Any]:
            return {
                "weather.nws": {
                    "forecast": [
                        {
                            "datetime": (self.now + timedelta(hours=2)).isoformat(),
                            "temperature": 40.0,
                            "wind_speed": 6.0,
                            "condition": "clear-night",
                        }
                    ]
                }
            }

        async def _handle_generate_data(call: ServiceCall) -> dict[str, Any]:
            task_name = str(call.data["task_name"])
            instructions = str(call.data["instructions"])
            ctx = _extract_context_from_prompt(instructions)
            retry_note = _extract_retry_note(instructions)
            if self.async_ai_hook is not None:
                resp = await self.async_ai_hook(task_name, ctx, retry_note)
            else:
                assert self.ai_handler is not None, f"No AI handler for {task_name}"
                resp = self.ai_handler(task_name, ctx, retry_note)
            self.ai_calls.append(
                AICallRecord(
                    at_local=dt_util.now(),
                    task_name=task_name,
                    instructions=instructions,
                    context=ctx,
                    retry_note=retry_note,
                    response=resp,
                )
            )
            return {"data": resp}

        self.hass.services.async_register(
            "schedule",
            "get_schedule",
            _handle_get_schedule,
            supports_response=SupportsResponse.ONLY,
        )
        self.hass.services.async_register(
            "weather",
            "get_forecasts",
            _handle_get_forecasts,
            supports_response=SupportsResponse.ONLY,
        )
        self.hass.services.async_register(
            "ai_task",
            "generate_data",
            _handle_generate_data,
            supports_response=SupportsResponse.ONLY,
        )

    def _wire_external_calendar_service(self) -> None:
        async def _handle_calendar_get_events(call: ServiceCall) -> dict[str, Any]:
            eid = call.data["entity_id"]
            return {eid: {"events": list(self.external_calendar_events.get(eid, []))}}

        self.hass.services.async_register(
            "calendar",
            "get_events",
            _handle_calendar_get_events,
            supports_response=SupportsResponse.ONLY,
        )

    def seed_entities(self, *, online: bool = True) -> None:
        """Populate HA state machine with the house's climate, weather, alarm, and sensors."""
        if not online:
            return
        self.hass.states.async_set(
            "weather.nws", "clear-night", {"temperature": 42.0, "wind_speed": 6.0}
        )
        self.hass.states.async_set(
            "alarm_control_panel.27_fuller_ter",
            AlarmControlPanelState.DISARMED,
            {"friendly_name": "House Alarm"},
        )
        self.hass.states.async_set("person.doug_2", "home", {"friendly_name": "Doug"})
        self.hass.states.async_set("person.lis_2", "home", {"friendly_name": "Alissa"})
        self.hass.states.async_set(
            "climate.loft_space",
            "heat_cool",
            {
                "friendly_name": "Loft Space",
                "space_id": "loft",
                "current_temperature": 62.0,
                "preset_mode": "Butler",
                "preset_modes": ["Baseline", "Butler"],
                "hvac_modes": ["heat_cool", "heat", "cool", "off"],
                "schedule_editing": False,
            },
        )
        self.hass.states.async_set(
            "climate.first_floor_space",
            "heat_cool",
            {
                "friendly_name": "First Floor Space",
                "space_id": "first_floor",
                "current_temperature": 68.0,
                "preset_mode": "Butler",
                "preset_modes": ["Baseline", "Butler"],
                "hvac_modes": ["heat_cool", "heat", "cool", "off"],
                "schedule_editing": False,
            },
        )
        self.hass.states.async_set(
            "binary_sensor.tv_side_occupancy",
            STATE_OFF,
            {
                "friendly_name": "TV side Occupancy",
                "device_class": BinarySensorDeviceClass.OCCUPANCY,
            },
        )
        self.hass.states.async_set(
            "binary_sensor.loft_heat_occupancy",
            STATE_OFF,
            {
                "friendly_name": "Loft Heat Occupancy",
                "device_class": BinarySensorDeviceClass.OCCUPANCY,
            },
        )
        self.hass.states.async_set(
            "media_player.shield",
            MediaPlayerState.OFF,
            {
                "friendly_name": "SHIELD",
                "device_class": MediaPlayerDeviceClass.TV,
            },
        )
        self.hass.states.async_set(
            "light.movie_light",
            STATE_OFF,
            {"friendly_name": "Movie light"},
        )
        self.hass.states.async_set(
            "binary_sensor.first_floor_heat_occupancy",
            STATE_ON,
            {
                "friendly_name": "First Floor Occupancy",
                "device_class": BinarySensorDeviceClass.OCCUPANCY,
            },
        )
        for cal_eid in self.external_calendars:
            self.hass.states.async_set(cal_eid, STATE_OFF, {"friendly_name": cal_eid})

    async def setup(self, *, seed_playbook: bool = True, online: bool = True) -> None:
        self._retry_patch = patch(
            "custom_components.hvac_butler.coordinator.AI_RETRY_DELAYS_SECONDS",
            (0.0, 0.0),
        )
        self._retry_patch.start()
        await self.hass.config.async_set_time_zone("America/New_York")
        self.freezer.move_to(self.now)
        self._wire_storage_and_services()
        self.seed_entities(online=online)

        self.entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_NAME: "HVAC Butler",
                CONF_AI_TASK_ENTITY: "ai_task.mock",
                CONF_WEATHER_ENTITY: "weather.nws",
                CONF_ALARM_ENTITY: "alarm_control_panel.27_fuller_ter",
                CONF_CALENDARS: self.external_calendars,
                CONF_SPACES: [
                    {
                        CONF_CLIMATE_ENTITY: "climate.first_floor_space",
                        CONF_OCCUPIED_SCHEDULE: "schedule.first_floor_occupied",
                        CONF_UNOCCUPIED_SCHEDULE: "schedule.first_floor_unoccupied",
                        CONF_DEFAULT_MODE: MODE_OCCUPIED,
                        CONF_PRESENCE_SENSORS: [
                            "binary_sensor.first_floor_heat_occupancy"
                        ],
                    },
                    {
                        CONF_CLIMATE_ENTITY: "climate.loft_space",
                        CONF_OCCUPIED_SCHEDULE: "schedule.loft_occupied",
                        CONF_UNOCCUPIED_SCHEDULE: "schedule.loft_unoccupied",
                        CONF_DEFAULT_MODE: MODE_UNOCCUPIED,
                        CONF_PRESENCE_SENSORS: self.loft_sensors,
                    },
                ],
            },
        )
        self.entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()
        if self.external_calendars:
            self._wire_external_calendar_service()

        if seed_playbook:
            await self.coordinator.notebook_store.async_apply_actions(
                [
                    {
                        "action": CrudAction.ADD.value,
                        "scope": NotebookScope.PLAYBOOK.value,
                        "name": "Movie Night",
                        "text": MOVIE_NIGHT_PLAYBOOK,
                        "triggers": None,
                    },
                    {
                        "action": CrudAction.ADD.value,
                        "scope": NotebookScope.HOUSE.value,
                        "text": (
                            "Household: Doug (calendar.doug) and Alissa "
                            "(calendar.alissa)."
                        ),
                    },
                ],
                now=self.now,
            )

    @property
    def coordinator(self) -> HvacButlerCoordinator:
        assert self.entry is not None
        return self.hass.data[DOMAIN][self.entry.entry_id]

    async def set_state(
        self, entity_id: str, state: str, attrs: dict[str, Any] | None = None
    ) -> None:
        existing = self.hass.states.get(entity_id)
        merged = dict(existing.attributes) if existing is not None else {}
        if attrs:
            merged.update(attrs)
        self.hass.states.async_set(entity_id, state, merged)
        await self.hass.async_block_till_done()

    async def advance_to(self, target: datetime) -> None:
        """Advance virtual clock to `target`, firing any due HA timers along the way."""
        assert target >= self.now, f"Cannot move clock backward: {target} < {self.now}"
        self.now = target
        self.freezer.move_to(target)
        async_fire_time_changed(self.hass, target)
        await self.hass.async_block_till_done()

    async def advance_by(self, **kwargs: float) -> None:
        await self.advance_to(self.now + timedelta(**kwargs))

    def loft_schedule_for_day(self, day: str = "saturday") -> list[dict[str, Any]]:
        stored = self.collection.data.get("loft_butler") or {}
        return list(stored.get(day, []))

    def loft_heat_at(self, hhmm: str, day: str = "saturday") -> float | None:
        hh, mm = (int(p) for p in hhmm.split(":"))
        target_min = hh * 60 + mm
        for blk in self.loft_schedule_for_day(day):
            fh, fm = (int(p) for p in blk["from"].split(":")[:2])
            th, tm = (int(p) for p in blk["to"].split(":")[:2])
            if fh * 60 + fm <= target_min < th * 60 + tm:
                return float(blk["data"]["heat_to"])
        return None

    async def get_diagnostics(self) -> dict[str, Any]:
        assert self.entry is not None
        return await async_get_config_entry_diagnostics(self.hass, self.entry)

    async def teardown(self) -> None:
        if self.entry is not None and self.entry.entry_id in self.hass.data.get(
            DOMAIN, {}
        ):
            await self.hass.config_entries.async_unload(self.entry.entry_id)
            await self.hass.async_block_till_done()
        if self._retry_patch is not None:
            self._retry_patch.stop()
            self._retry_patch = None


def _ff_quiet_nightly(start: str) -> dict[str, Any]:
    return {
        "tonight_remaining": [_block(start, "24:00:00", 68.0, 74.0)],
        "tomorrow": [_block("00:00:00", "24:00:00", 68.0, 74.0)],
        "daily_plan_summary": "First Floor baseline maintained.",
        "watch": {
            "triggers": [
                {
                    "entity": "alarm_control_panel.27_fuller_ter",
                    "state": "armed_away",
                }
            ],
            "recheck_at": None,
            "watching_summary": "Watch for alarm arming away.",
        },
    }


def _ff_quiet_intraday() -> dict[str, Any]:
    return {
        "schedule_updates": None,
        "comfort_boost": None,
        "intraday_explanation": "First Floor unchanged.",
        "watch": {
            "triggers": [
                {
                    "entity": "alarm_control_panel.27_fuller_ter",
                    "state": "armed_away",
                }
            ],
            "recheck_at": None,
            "watching_summary": "Watch for alarm arming away.",
        },
    }


# ---------------------------------------------------------------------------
# S1: Exact Dec 26 Movie Night Replay (Early Exit + Slow Ecobee Hold Lag)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s1_exact_dec26_movie_night_replay_early_exit_with_ecobee_lag(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Replays Dec 26 18:54->21:25: SHIELD on, light on, 21:00 Nightly, 21:14 exit.

    Even while slow Ecobee occupancy sensors linger 'on', the Movie Night watch
    must survive 21:00 Nightly, NOT fire a bogus 21:15:52 wake, and fire cleanly
    5m after SHIELD & Movie light turn off (~21:19:46) to set Loft back to 56F.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 18, 54, 0))
    await h.setup()

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        if task == "hvac_butler_nightly_plan":
            start = "00:00:00" if dt_util.now().hour < 21 else "21:00:00"
            loft_ctx = ctx["spaces"]["loft"]
            loft_cert = loft_ctx.get("occupancy_certainty") or {}
            # Realistic AI: if Nightly sees live occupancy, it watches wrap-up only;
            # if Nightly is blind, it also adds tomorrow's arrival trigger.
            if loft_cert.get("occupied", 0) >= 70:
                loft_watch = {
                    "triggers": [
                        {
                            "all_of": [
                                {
                                    "entity": "media_player.shield",
                                    "not_state": ["playing", "paused", "on"],
                                    "for_minutes": 5,
                                },
                                {
                                    "entity": "light.movie_light",
                                    "state": "off",
                                    "for_minutes": 5,
                                },
                            ]
                        }
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for SHIELD & movie light off for 5m.",
                }
            else:
                loft_watch = {
                    "triggers": [
                        {"entity": "media_player.shield", "state": ["on", "playing"]},
                        {"entity": "light.movie_light", "state": "on"},
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for Movie Night to start.",
                }
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly(start),
                    "loft": {
                        "tonight_remaining": [
                            *(
                                [_block("00:00:00", "18:54:00", 56.0, 80.0)]
                                if start == "00:00:00"
                                else []
                            ),
                            _block(
                                "18:54:00" if start == "00:00:00" else "21:00:00",
                                "21:30:00",
                                68.0,
                                74.0,
                            ),
                            _block("21:30:00", "24:00:00", 56.0, 80.0),
                        ],
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": "Movie Night 68F until 21:30.",
                        "watch": loft_watch,
                    },
                }
            }

        # Intraday
        spaces_out: dict[str, Any] = {}
        if "first_floor" in ctx["spaces"]:
            spaces_out["first_floor"] = _ff_quiet_intraday()
        if "loft" in ctx["spaces"]:
            sensors = ctx["spaces"]["loft"]["presence_sensors"]
            shield_on = sensors["media_player.shield"]["state"] in ("on", "playing")
            light_on = sensors["light.movie_light"]["state"] == "on"
            now_time = ctx["now_time"]
            if not shield_on and not light_on and now_time >= "21:15:00":
                spaces_out["loft"] = {
                    "schedule_updates": [_block(now_time, "24:00:00", 56.0, 80.0)],
                    "comfort_boost": None,
                    "intraday_explanation": "SHIELD and Movie light off for 5m; ending Movie Night early.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "media_player.shield",
                                "state": ["on", "playing"],
                            },
                            {"entity": "light.movie_light", "state": "on"},
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch for Loft media/light to resume.",
                    },
                }
            elif shield_on or light_on:
                spaces_out["loft"] = {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Movie Night active.",
                    "watch": {
                        "triggers": [
                            {
                                "all_of": [
                                    {
                                        "entity": "media_player.shield",
                                        "not_state": ["playing", "paused", "on"],
                                        "for_minutes": 5,
                                    },
                                    {
                                        "entity": "light.movie_light",
                                        "state": "off",
                                        "for_minutes": 5,
                                    },
                                ]
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch for Movie Night early wrap-up.",
                    },
                }
            else:
                spaces_out["loft"] = {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Pre-warming for Movie Night.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "media_player.shield",
                                "state": ["on", "playing"],
                            },
                            {"entity": "light.movie_light", "state": "on"},
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch for Movie Night start.",
                    },
                }
        return {"spaces": spaces_out}

    h.ai_handler = _ai

    # 18:54:30 Call Butler commits Movie Night 18:54:30 - 21:30:00
    await h.advance_to(_est(2026, 12, 26, 18, 54, 30))
    await h.coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Movie night now until 9:30"}],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Movie Night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-26T18:54:30-05:00",
                "end": "2026-12-26T21:30:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
                "people": {"Doug": "home", "Alissa": "home"},
            }
        ],
    )
    await hass.async_block_till_done()
    assert h.loft_heat_at("19:00") == 68.0
    assert h.loft_heat_at("21:35") == 56.0

    # 19:04:24 SHIELD turns 'on'; 19:05:29 Movie light & Ecobee occupancy turn 'on'
    await h.advance_to(_est(2026, 12, 26, 19, 4, 24))
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.advance_to(_est(2026, 12, 26, 19, 5, 29))
    await h.set_state("light.movie_light", STATE_ON)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.set_state("binary_sensor.tv_side_occupancy", STATE_ON)
    await h.advance_by(seconds=6)

    # Verify SHIELD 'on' actually contributes occupied certainty (not 0!)
    diag_mid = await h.get_diagnostics()
    shield_contrib = next(
        c
        for c in diag_mid["occupancy"]["loft"]["certainty"]["contributions"]
        if c["source"] == "media_player.shield"
    )
    assert shield_contrib["occupied"] > 0

    # 21:00:00 Scheduled Nightly Plan fires
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))
    nightly_calls = [c for c in h.ai_calls if c.task_name == "hvac_butler_nightly_plan"]
    assert len(nightly_calls) >= 2
    last_nightly = nightly_calls[-1]
    assert "occupancy_certainty" in last_nightly.context["spaces"]["loft"]
    assert (
        last_nightly.context["spaces"]["loft"]["occupancy_certainty"]["occupied"] >= 80
    )

    # 21:14:00 SHIELD turns off; 21:14:46 Movie light turns off; Ecobee sensors stay 'on'!
    calls_before_exit = len(h.ai_calls)
    await h.advance_to(_est(2026, 12, 26, 21, 14, 0))
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.advance_to(_est(2026, 12, 26, 21, 14, 46))
    await h.set_state("light.movie_light", STATE_OFF)

    # At 21:16:00 (after the old 21:15:52 bomb time): must be ZERO spurious wakes!
    await h.advance_to(_est(2026, 12, 26, 21, 16, 0))
    assert len(h.ai_calls) == calls_before_exit

    # At 21:19:55 (5m after 21:14:46 + 5s coalesce): wrap-up watch MUST fire and set back to 56F!
    await h.advance_to(_est(2026, 12, 26, 21, 19, 55))
    assert len(h.ai_calls) == calls_before_exit + 1
    assert h.loft_heat_at("21:20") == 56.0
    await h.teardown()


# ---------------------------------------------------------------------------
# S2: Adversarial Nightly AI Emits Already-Satisfied certainty.occupied > 70
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s2_adversarial_nightly_emits_already_satisfied_certainty_trigger(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Even if Nightly AI emits certainty.occupied > 70 for 15m while occupied for 2h,
    it must be caught at emission time (remediation retry) so no 21:15:52 wake ever fires.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 5, 0))
    await h.setup()

    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)

    nightly_attempts: list[str] = []

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        if task != "hvac_butler_nightly_plan":
            return {
                "spaces": {
                    sid: {
                        "schedule_updates": None,
                        "comfort_boost": None,
                        "intraday_explanation": "Movie Night active.",
                        "watch": {
                            "triggers": [
                                {
                                    "all_of": [
                                        {
                                            "entity": "media_player.shield",
                                            "not_state": ["playing", "paused", "on"],
                                            "for_minutes": 5,
                                        },
                                        {
                                            "entity": "light.movie_light",
                                            "state": "off",
                                            "for_minutes": 5,
                                        },
                                    ]
                                }
                            ],
                            "recheck_at": None,
                            "watching_summary": "Watch for wrap-up.",
                        },
                    }
                    for sid in ctx["spaces"]
                }
            }
        nightly_attempts.append(retry_note)
        # Attempt 1 (adversarial): includes already-satisfied certainty.occupied > 70 for 15m
        triggers: list[dict[str, Any]] = [
            {
                "all_of": [
                    {
                        "entity": "media_player.shield",
                        "not_state": ["playing", "paused", "on"],
                        "for_minutes": 5,
                    },
                    {"entity": "light.movie_light", "state": "off", "for_minutes": 5},
                ]
            }
        ]
        if not retry_note:
            triggers.append(
                {"certainty": "occupied", "above": 70.0, "for_minutes": 15.0}
            )
        return {
            "spaces": {
                "first_floor": _ff_quiet_nightly("21:00:00"),
                "loft": {
                    "tonight_remaining": [
                        _block("21:00:00", "21:30:00", 68.0, 74.0),
                        _block("21:30:00", "24:00:00", 56.0, 80.0),
                    ],
                    "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                    "daily_plan_summary": "Movie Night until 21:30.",
                    "watch": {
                        "triggers": triggers,
                        "recheck_at": None,
                        "watching_summary": "Watch for wrap-up.",
                    },
                },
            }
        }

    h.ai_handler = _ai

    # Advance 1h55m to 21:00:00 so Loft has been occupied for 115 minutes
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))
    # Emission-time remediation must have kicked back the already-satisfied certainty trigger!
    assert len(nightly_attempts) == 2
    assert "already satisfied" in nightly_attempts[1].lower()
    assert "certainty" in nightly_attempts[1].lower()

    # Advance to 21:16:00 while still occupied: ZERO bogus 15m wake!
    calls_after_nightly = len(h.ai_calls)
    await h.advance_to(_est(2026, 12, 26, 21, 16, 0))
    assert len(h.ai_calls) == calls_after_nightly
    await h.teardown()


# ---------------------------------------------------------------------------
# S3: Adversarial Intraday AI Emits Already-Satisfied 'off' Watch at 21:15:52
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s3_adversarial_intraday_already_satisfied_off_watch_retries_instead_of_default(
    hass: HomeAssistant, freezer: Any
) -> None:
    """At 21:15:52 with SHIELD off 1m52s & Movie light off 1m06s, emitting
    all_of(shield==off, movie_light==off) with for_minutes=0 must trigger AI retry
    so the AI adds for_minutes=10 rather than silently reverting to Default startup watch.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 21, 14, 0))
    await h.setup()
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.advance_to(_est(2026, 12, 26, 21, 14, 46))
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_to(_est(2026, 12, 26, 21, 15, 52))

    retry_notes: list[str] = []

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        retry_notes.append(retry_note)
        for_min = 10 if retry_note else 0
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Waiting for sustained movie wrap-up.",
                    "watch": {
                        "triggers": [
                            {
                                "all_of": [
                                    {
                                        "entity": "media_player.shield",
                                        "state": "off",
                                        "for_minutes": for_min,
                                    },
                                    {
                                        "entity": "light.movie_light",
                                        "state": "off",
                                        "for_minutes": for_min,
                                    },
                                ]
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch for movie wrap-up.",
                    },
                }
            }
        }

    h.ai_handler = _ai
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(retry_notes) == 2
    assert "already satisfied" in retry_notes[1].lower()

    diag = await h.get_diagnostics()
    loft_watch = diag["occupancy"]["loft"]["watch"]
    assert loft_watch["is_default"] is False
    assert "media_player.shield" in json.dumps(loft_watch["triggers"])
    assert "light.movie_light" in json.dumps(loft_watch["triggers"])
    await h.teardown()


# ---------------------------------------------------------------------------
# S4: AI Exhausts All 3 Retries -> Fail-Open Fallback + Journal watch_warnings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s4_exhausted_retries_fail_open_and_persist_journal_watch_warnings(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When AI stubbornly emits only already-satisfied triggers on all 3 attempts,
    fail-open fallback installs default watch AND records watch_warnings in journal.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 21, 15, 52))
    await h.setup()
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.set_state("light.movie_light", STATE_OFF)

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Stubborn bad watch.",
                    "watch": {
                        "triggers": [{"entity": "light.movie_light", "state": "off"}],
                        "recheck_at": None,
                        "watching_summary": "Bad already-satisfied watch.",
                    },
                }
            }
        }

    h.ai_handler = _ai
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(h.ai_calls) == 3  # Initial + 2 remediation retries

    diag = await h.get_diagnostics()
    assert diag["occupancy"]["loft"]["watch"]["is_default"] is True
    latest_journal = diag["recent_journal"][0]
    loft_j = latest_journal["spaces"]["loft"]
    assert loft_j.get(
        "watch_warnings"
    ), "Journal must record watch_warnings on fallback"
    assert any("already satisfied" in w.lower() for w in loft_j["watch_warnings"])
    await h.teardown()


# ---------------------------------------------------------------------------
# S5: Movie Night Ends at 21:30:00.08 with Lingering Ecobee Occupancy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s5_movie_night_end_boundary_preserves_event_and_playbook_context(
    hass: HomeAssistant, freezer: Any
) -> None:
    """At 21:30:01 (just after Movie Night 18:54-21:30 ends), Intraday must still
    receive Movie Night as a recently ended event AND retain the Movie Night playbook.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 18, 54, 30))
    await h.setup()

    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Movie Night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-26T18:54:30-05:00",
                "end": "2026-12-26T21:30:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
                "people": {"Doug": "home", "Alissa": "home"},
            }
        ],
        now=h.now,
    )

    # SHIELD & light turned off at 21:14, Ecobee sensors still 'on' at 21:30:01
    await h.advance_to(_est(2026, 12, 26, 21, 14, 0))
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.set_state("light.movie_light", STATE_OFF)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.set_state("binary_sensor.tv_side_occupancy", STATE_ON)

    await h.advance_to(_est(2026, 12, 26, 21, 30, 1))

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Movie Night just ended; SHIELD & light off 16m.",
                "watch": {
                    "triggers": [
                        {"entity": "media_player.shield", "state": ["on", "playing"]}
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for media to resume.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    ctx = h.ai_calls[-1].context

    # Movie Night is NOT active anymore, so it must be in recently_ended_events (not active calendar_events)
    assert not ctx.get("calendar_events")
    ended = ctx.get("recently_ended_events") or []
    assert any(ev["summary"] == "Movie Night" for ev in ended)
    # And the Movie Night playbook MUST still be present!
    assert "Movie Night" in (ctx.get("reference_playbooks") or {})
    await h.teardown()


# ---------------------------------------------------------------------------
# S6: Movie Night Runs Late Past 21:30 (Sitting Still in Dark, SHIELD 'on' Only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s6_movie_night_runs_late_sitting_still_in_dark_shield_on_only(
    hass: HomeAssistant, freezer: Any
) -> None:
    """At 21:30:01, Ecobee sensors timed out 'off' and Movie light is 'off',
    but SHIELD (device_class: tv) is 'on'. Certainty must show occupied >= 75 and
    playbook + recently_ended_events must be present so comfort can extend.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 0, 0))
    await h.setup()
    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Movie Night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-26T19:00:00-05:00",
                "end": "2026-12-26T21:30:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
                "people": {"Doug": "home"},
            }
        ],
        now=h.now,
    )
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_OFF)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_OFF)
    await h.set_state("binary_sensor.tv_side_occupancy", STATE_OFF)

    await h.advance_to(_est(2026, 12, 26, 21, 30, 1))
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": [
                    _block("21:30:00", "22:30:00", 68.0, 74.0),
                    _block("22:30:00", "24:00:00", 56.0, 80.0),
                ],
                "comfort_boost": None,
                "intraday_explanation": "SHIELD still on past 21:30; extending comfort.",
                "watch": {
                    "triggers": [
                        {
                            "entity": "media_player.shield",
                            "not_state": ["on", "playing", "paused"],
                            "for_minutes": 10,
                        }
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for SHIELD off.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    ctx = h.ai_calls[-1].context
    cert = ctx["spaces"]["loft"]["occupancy_certainty"]
    assert cert["occupied"] >= 75
    assert "Movie Night" in (ctx.get("reference_playbooks") or {})
    assert any(
        ev["summary"] == "Movie Night"
        for ev in (ctx.get("recently_ended_events") or [])
    )
    assert h.loft_heat_at("22:00") == 68.0
    await h.teardown()


# ---------------------------------------------------------------------------
# S7: Movie Night Without Ever Turning On light.movie_light (SHIELD 'on' Only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s7_shield_tv_on_alone_wakes_default_watch_without_movie_light(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With default startup watch on a clear Loft, turning ONLY media_player.shield
    (device_class: tv) from off -> on for 3m must wake Intraday even if movie_light stays off.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": [_block(c["now_time"], "24:00:00", 68.0, 74.0)],
                "comfort_boost": None,
                "intraday_explanation": "SHIELD turned on; warming Loft.",
                "watch": {
                    "triggers": [
                        {
                            "entity": "media_player.shield",
                            "not_state": ["on", "playing", "paused"],
                            "for_minutes": 10,
                        }
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for SHIELD off.",
                },
            }
        }
    }

    await h.advance_to(_est(2026, 12, 26, 19, 4, 24))
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.advance_by(seconds=6)
    assert len(h.ai_calls) == 0  # Still within 3m on-debounce

    await h.advance_to(_est(2026, 12, 26, 19, 7, 30))
    assert len(h.ai_calls) == 1
    assert h.loft_heat_at("19:10") == 68.0
    await h.teardown()


# ---------------------------------------------------------------------------
# S8: Mid-Movie Pause / Brief Light Toggle (Anti-Chatter)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s8_mid_movie_pause_and_light_toggle_zero_false_wakes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Toggling light.movie_light off while SHIELD stays on, or turning both off
    for 3m (< 5m debounce) and back on must produce zero spurious wakes.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 5, 0))
    await h.setup()
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Active.",
                "watch": {
                    "triggers": [
                        {
                            "all_of": [
                                {
                                    "entity": "media_player.shield",
                                    "not_state": ["on", "playing", "paused"],
                                    "for_minutes": 5,
                                },
                                {
                                    "entity": "light.movie_light",
                                    "state": "off",
                                    "for_minutes": 5,
                                },
                            ]
                        }
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for wrap-up.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    calls = len(h.ai_calls)

    # Toggle light off for 20m while SHIELD stays on -> 0 wakes
    await h.advance_to(_est(2026, 12, 26, 19, 10, 0))
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_to(_est(2026, 12, 26, 19, 30, 0))
    assert len(h.ai_calls) == calls

    # Turn SHIELD off too for 3m (< 5m), then back on -> 0 wakes even past 19:36
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.advance_to(_est(2026, 12, 26, 19, 33, 0))
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.advance_to(_est(2026, 12, 26, 19, 40, 0))
    assert len(h.ai_calls) == calls
    await h.teardown()


# ---------------------------------------------------------------------------
# S9: Natural Movie Night End with All Sensors Clear -> Silent Lease Renewal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s9_natural_movie_end_all_clear_silently_renews_with_zero_ai_calls(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When Movie Night finishes at 21:30 and nothing changed since 21:00,
    the 21:30 safety lease must renew silently with 0 AI calls (recently_ended_events
    must NOT defeat anti-spam fingerprint matching).
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 59, 0))
    await h.setup()
    # Loft is already warmed to target 68F during Movie Night
    await h.set_state("climate.loft_space", "heat_cool", {"current_temperature": 68.0})
    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Movie Night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-26T19:00:00-05:00",
                "end": "2026-12-26T21:30:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
                "people": {"Doug": "home"},
            }
        ],
        now=h.now,
    )

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "first_floor": _ff_quiet_nightly("21:00:00"),
            "loft": {
                "tonight_remaining": [
                    _block("21:00:00", "21:30:00", 68.0, 74.0),
                    _block("21:30:00", "24:00:00", 56.0, 80.0),
                ],
                "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                "daily_plan_summary": "Movie Night ends at 21:30.",
                "watch": {
                    "triggers": [
                        {"entity": "media_player.shield", "state": ["on", "playing"]}
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for SHIELD.",
                },
            },
        }
    }

    # 21:00 Nightly runs and sets safety lease at 21:30 (next schedule boundary)
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))
    calls_after_nightly = len(h.ai_calls)

    # 21:30:05 safety lease expires with all sensors still off -> 0 AI calls!
    await h.advance_to(_est(2026, 12, 26, 21, 30, 5))
    assert len(h.ai_calls) == calls_after_nightly
    await h.teardown()


# ---------------------------------------------------------------------------
# S10: Fresh Arrival 2m Ago + certainty.occupied > 70 for 15m -> Exact 15m Wake
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s10_fresh_arrival_certainty_debounce_not_suppressed_and_fires_at_exact_15m(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Occupant arrives at 20:58:00 (2m ago). Installing certainty.occupied > 70 for 15m
    at 21:00:00 must NOT reject it as already satisfied, and must wake at 21:13:00
    (15m after arrival), NOT 21:15:00.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 55, 0))
    await h.setup()

    # Keep default watch quiet by installing an unrelated watch before arrival
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Quiet.",
                "watch": {
                    "triggers": [{"entity": "light.movie_light", "state": "on"}],
                    "recheck_at": None,
                    "watching_summary": "Quiet hold.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")

    # Occupant enters at 20:58:00
    await h.advance_to(_est(2026, 12, 26, 20, 58, 0))
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)

    # At 21:00:00 install certainty.occupied > 70 for 15m
    retry_notes: list[str] = []

    def _ai_2100(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        if task == "hvac_butler_nightly_plan":
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly("21:00:00"),
                    "loft": {
                        "tonight_remaining": [
                            _block("21:00:00", "24:00:00", 56.0, 80.0)
                        ],
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": "Baseline.",
                        "watch": {
                            "triggers": [
                                {"entity": "light.movie_light", "state": "on"}
                            ],
                            "recheck_at": None,
                            "watching_summary": "Nightly quiet hold.",
                        },
                    },
                }
            }
        retry_notes.append(retry_note)
        # Once 15m sustained occupancy actually wakes us, switch to watching vacancy
        woke_on_occ = ctx.get("trigger_event", {}).get("type") == "watch_triggered"
        trig = (
            {"certainty": "unoccupied", "above": 70.0, "for_minutes": 10.0}
            if woke_on_occ
            else {"certainty": "occupied", "above": 70.0, "for_minutes": 15.0}
        )
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Confirming 15m sustained arrival.",
                    "watch": {
                        "triggers": [trig],
                        "recheck_at": None,
                        "watching_summary": "Confirm sustained occupancy.",
                    },
                }
            }
        }

    h.ai_handler = _ai_2100
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))
    # Verify scheduled 21:00 Nightly succeeded cleanly (no hidden heuristic fallback!)
    assert h.coordinator.status == "ok"
    calls_before_intraday = len(h.ai_calls)
    retry_notes.clear()
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]  # Must NOT be rejected as already satisfied!
    assert len(h.ai_calls) == calls_before_intraday + 1
    calls_at_2100 = len(h.ai_calls)

    # At 21:12:30 (14m30s since 20:58): still quiet
    await h.advance_to(_est(2026, 12, 26, 21, 12, 30))
    assert len(h.ai_calls) == calls_at_2100

    # At 21:13:05 (15m05s since 20:58): MUST fire!
    await h.advance_to(_est(2026, 12, 26, 21, 13, 5))
    assert len(h.ai_calls) == calls_at_2100 + 1
    await h.teardown()


# ---------------------------------------------------------------------------
# S11: NumericTrigger Already Above Threshold (Steady & Wobbling)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s11_numeric_trigger_already_above_steady_and_wobbling_caught(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Power sensor continuously > 50W for 30m (even wobbling 118W <-> 122W) must
    cause numeric trigger `above: 50, for_minutes: 10` to be caught as already
    satisfied instead of arming a 10m ticking bomb.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()
    await h.set_state(
        "sensor.tv_power",
        "120.0",
        {"device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"},
    )

    # First watch sensor.tv_power with an unmet below trigger so hygiene tracks transitions
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Tracking power.",
                "watch": {
                    "triggers": [
                        {"entity": "sensor.tv_power", "below": 15.0, "for_minutes": 5}
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch for TV off.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")

    # Wobble 118 -> 122W over 30m while staying well above 50W
    await h.advance_to(_est(2026, 12, 26, 19, 15, 0))
    await h.set_state("sensor.tv_power", "118.5")
    await h.advance_to(_est(2026, 12, 26, 19, 28, 0))
    await h.set_state("sensor.tv_power", "122.0")
    await h.advance_to(_est(2026, 12, 26, 19, 30, 0))

    retry_notes: list[str] = []

    def _ai_bad_numeric(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        retry_notes.append(retry_note)
        trig = (
            {"entity": "sensor.tv_power", "below": 15.0, "for_minutes": 5}
            if retry_note
            else {"entity": "sensor.tv_power", "above": 50.0, "for_minutes": 10}
        )
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Numeric watch.",
                    "watch": {
                        "triggers": [trig],
                        "recheck_at": None,
                        "watching_summary": "Watch TV power.",
                    },
                }
            }
        }

    h.ai_handler = _ai_bad_numeric
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(retry_notes) == 2
    assert "already satisfied" in retry_notes[1].lower()
    await h.teardown()


# ---------------------------------------------------------------------------
# S12: Media Player Device-Class Matrix (tv/projector vs speaker)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s12_media_player_device_class_tv_projector_vs_speaker(
    hass: HomeAssistant, freezer: Any
) -> None:
    """TV & projector media_players count 'on' as active in certainty and AreaTrigger;
    speakers count only 'playing'/'buffering' as active (ignoring 'on'/'idle'/'paused').
    """
    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)
    loft_area = area_reg.async_create("Loft")

    e_tv = ent_reg.async_get_or_create(
        "media_player", "test", "tv_1", suggested_object_id="loft_tv"
    )
    e_proj = ent_reg.async_get_or_create(
        "media_player", "test", "proj_1", suggested_object_id="loft_proj"
    )
    e_spk = ent_reg.async_get_or_create(
        "media_player", "test", "spk_1", suggested_object_id="loft_speaker"
    )
    for entry in (e_tv, e_proj, e_spk):
        ent_reg.async_update_entity(entry.entity_id, area_id=loft_area.id)

    h = MovieNightHouseHarness(
        hass,
        freezer,
        start_at=_est(2026, 12, 26, 19, 0, 0),
        extra_loft_sensors=[e_proj.entity_id, e_spk.entity_id],
    )
    await h.setup()
    await h.set_state(
        e_tv.entity_id,
        MediaPlayerState.OFF,
        {"device_class": MediaPlayerDeviceClass.TV},
    )
    await h.set_state(
        e_proj.entity_id,
        MediaPlayerState.ON,
        {"device_class": MediaPlayerDeviceClass.PROJECTOR},
    )
    await h.set_state(
        e_spk.entity_id,
        MediaPlayerState.ON,
        {"device_class": MediaPlayerDeviceClass.SPEAKER},
    )

    diag = await h.get_diagnostics()
    contribs = {
        c["source"]: c["occupied"]
        for c in diag["occupancy"]["loft"]["certainty"]["contributions"]
    }
    assert contribs[e_proj.entity_id] >= 75  # Projector 'on' -> active!
    assert contribs[e_spk.entity_id] == 0  # Speaker 'on' -> NOT active!

    # Speaker switching to 'playing' -> active!
    await h.set_state(e_spk.entity_id, MediaPlayerState.PLAYING)
    diag2 = await h.get_diagnostics()
    contribs2 = {
        c["source"]: c["occupied"]
        for c in diag2["occupancy"]["loft"]["certainty"]["contributions"]
    }
    assert contribs2[e_spk.entity_id] >= 75

    # AreaTrigger(domain="media_player", condition="any_on"): speaker 'on' alone does NOT wake,
    # while TV 'on' DOES wake!
    await h.set_state(e_proj.entity_id, MediaPlayerState.OFF)
    await h.set_state(e_spk.entity_id, MediaPlayerState.ON)
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Watching area media.",
                "watch": {
                    "triggers": [
                        {
                            "area": loft_area.id,
                            "domain": "media_player",
                            "condition": (
                                "all_off"
                                if c.get("trigger_event", {}).get("type")
                                == "watch_triggered"
                                else "any_on"
                            ),
                        }
                    ],
                    "recheck_at": None,
                    "watching_summary": "Watch loft media.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    calls = len(h.ai_calls)
    await h.advance_by(minutes=2)
    assert len(h.ai_calls) == calls  # Speaker 'on' must NOT wake area any_on!

    await h.set_state(e_tv.entity_id, MediaPlayerState.ON)
    await h.advance_by(seconds=6)
    assert len(h.ai_calls) == calls + 1  # TV 'on' MUST wake area any_on!
    await h.teardown()


# ---------------------------------------------------------------------------
# S13: armed_away at 20:30 Before 21:00 Nightly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s13_armed_away_before_2100_nightly_passes_live_alarm_and_sensors(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When alarm arms away at 20:30 before 21:00 Nightly, Nightly must receive
    current_alarm_state='armed_away', live occupancy_certainty, and presence_sensors.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 29, 0))
    await h.setup()

    h.ai_handler = lambda t, c, r: (
        {
            "spaces": {
                "first_floor": _ff_quiet_nightly("21:00:00"),
                "loft": {
                    "tonight_remaining": [_block("21:00:00", "24:00:00", 56.0, 80.0)],
                    "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                    "daily_plan_summary": "Away.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "alarm_control_panel.27_fuller_ter",
                                "state": "disarmed",
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch for disarm.",
                    },
                },
            }
        }
        if t == "hvac_butler_nightly_plan"
        else {
            "spaces": {
                sid: {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Away.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "alarm_control_panel.27_fuller_ter",
                                "state": "disarmed",
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch for disarm.",
                    },
                }
                for sid in c["spaces"]
            }
        }
    )

    await h.advance_to(_est(2026, 12, 26, 20, 30, 0))
    await h.set_state(
        "alarm_control_panel.27_fuller_ter", AlarmControlPanelState.ARMED_AWAY
    )
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))

    nightly = [c for c in h.ai_calls if c.task_name == "hvac_butler_nightly_plan"][-1]
    assert (
        nightly.context.get("current_alarm", {}).get("state")
        == AlarmControlPanelState.ARMED_AWAY
    )
    assert nightly.context["spaces"]["loft"]["occupancy_certainty"]["unoccupied"] == 100
    assert "presence_sensors" in nightly.context["spaces"]["loft"]
    await h.teardown()


# ---------------------------------------------------------------------------
# S14: Nightly <-> Intraday Concurrency Race -> Deterministic Causal Order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s14_nightly_intraday_concurrency_runs_in_causal_order_no_clobber(
    hass: HomeAssistant, freezer: Any
) -> None:
    """If alarm_change arrives while 21:00 Nightly AI call is in flight, Nightly
    must finish before Intraday starts so Nightly never overwrites Intraday's
    newer away schedule & watch.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 59, 55))
    await h.setup()

    nightly_started = asyncio.Event()
    release_nightly = asyncio.Event()
    execution_order: list[str] = []

    async def _async_ai(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        if task == "hvac_butler_nightly_plan":
            execution_order.append("nightly_start")
            nightly_started.set()
            await release_nightly.wait()
            execution_order.append("nightly_end")
            ff_plan = _ff_quiet_nightly("21:00:00")
            if retry_note:
                # If alarm flipped armed_away while Nightly was in flight, watch for disarm
                ff_plan["watch"]["triggers"] = [
                    {
                        "entity": "alarm_control_panel.27_fuller_ter",
                        "state": "disarmed",
                    }
                ]
            return {
                "spaces": {
                    "first_floor": ff_plan,
                    "loft": {
                        "tonight_remaining": [
                            _block("21:00:00", "24:00:00", 68.0, 74.0)
                        ],
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": "Home plan.",
                        "watch": {
                            "triggers": [
                                {"entity": "light.movie_light", "state": "on"}
                            ],
                            "recheck_at": None,
                            "watching_summary": "Nightly watch.",
                        },
                    },
                }
            }

        execution_order.append("intraday")
        return {
            "spaces": {
                sid: {
                    "schedule_updates": [_block("21:00:00", "24:00:00", 56.0, 80.0)]
                    if sid == "loft"
                    else [_block("21:00:00", "24:00:00", 60.0, 78.0)],
                    "comfort_boost": None,
                    "intraday_explanation": "Armed away setback.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "alarm_control_panel.27_fuller_ter",
                                "state": "disarmed",
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Away watch.",
                    },
                }
                for sid in ctx["spaces"]
            }
        }

    h.async_ai_hook = _async_ai

    # Start 21:00 Nightly without blocking
    h.now = _est(2026, 12, 26, 21, 0, 0)
    freezer.move_to(h.now)
    nightly_task = hass.async_create_task(h.coordinator.async_run_nightly_plan())
    await asyncio.wait_for(nightly_started.wait(), timeout=2.0)

    # While Nightly is still awaiting AI, alarm arms away!
    hass.states.async_set(
        "alarm_control_panel.27_fuller_ter", AlarmControlPanelState.ARMED_AWAY
    )
    for _ in range(5):
        await asyncio.sleep(0)

    # Release Nightly and drain everything
    release_nightly.set()
    await nightly_task
    await hass.async_block_till_done()

    # Intraday MUST have run strictly AFTER Nightly finished, and its 56F away schedule & watch must win!
    assert execution_order[-1] == "intraday"
    assert execution_order.index("nightly_end") < execution_order.index("intraday")
    assert h.loft_heat_at("21:30") == 56.0
    diag = await h.get_diagnostics()
    assert diag["occupancy"]["loft"]["watch"]["watching_summary"] == "Away watch."
    await h.teardown()


# ---------------------------------------------------------------------------
# S15: Sensor Unavailable, Transient Target-State Revert, Midnight Rollover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s15_unavailable_grace_transient_revert_and_midnight_rollover(
    hass: HomeAssistant, freezer: Any
) -> None:
    """(a) light.movie_light unavailable 20m -> held by grace; >1h expires cleanly.
    (b) Timed event ending 23:45 is in recently_ended_events at 00:10; all-day event is not.
    (c) Entity, Certainty, and Numeric triggers entering target state for < for_minutes
        and reverting must NOT fire at the old deadline and must reset fresh on re-entry.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 0, 0))
    await h.setup()
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)
    await h.set_state(
        "sensor.tv_power",
        "10.0",
        {"device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"},
    )

    def _ai_s15(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        sensors = ctx["spaces"]["loft"]["presence_sensors"]
        both_off = (
            sensors["media_player.shield"]["state"] == "off"
            and sensors["light.movie_light"]["state"] == "off"
        )
        trigs: list[dict[str, Any]] = (
            [
                {"entity": "media_player.shield", "state": ["on", "playing"]},
                {"entity": "light.movie_light", "state": "on"},
            ]
            if both_off
            else [
                {
                    "all_of": [
                        {
                            "entity": "media_player.shield",
                            "state": "off",
                            "for_minutes": 5,
                        },
                        {
                            "entity": "light.movie_light",
                            "state": "off",
                            "for_minutes": 5,
                        },
                    ]
                },
                {
                    "certainty": "occupied",
                    "above": 92.0,
                    "for_minutes": 10.0,
                },
                {
                    "entity": "sensor.tv_power",
                    "above": 50.0,
                    "for_minutes": 10.0,
                },
            ]
        )
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Watching.",
                    "watch": {
                        "triggers": trigs,
                        "recheck_at": None,
                        "watching_summary": "Combined watch.",
                    },
                }
            }
        }

    h.ai_handler = _ai_s15
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    calls = len(h.ai_calls)

    # (a) light.movie_light goes unavailable for 20m -> grace holds 'on', 0 wakes
    await h.advance_to(_est(2026, 12, 26, 20, 5, 0))
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)
    await h.advance_to(_est(2026, 12, 26, 20, 25, 0))
    assert len(h.ai_calls) == calls
    await h.set_state("light.movie_light", STATE_ON)
    await h.advance_by(seconds=6)
    assert len(h.ai_calls) == calls

    # (c) Transient target-state revert for ALL THREE trigger types (< for_minutes):
    # 1. Entity all_of: both off for 3m (< 5m), then light turns back on at 20:33
    await h.advance_to(_est(2026, 12, 26, 20, 30, 0))
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_to(_est(2026, 12, 26, 20, 33, 0))
    await h.set_state("light.movie_light", STATE_ON)
    # 2. Numeric: >50W for 6m (< 10m), then drops back to 10W at 20:36
    await h.set_state("sensor.tv_power", "100.0")
    await h.advance_to(_est(2026, 12, 26, 20, 36, 0))
    await h.set_state("sensor.tv_power", "10.0")
    # 3. Certainty: occupied > 92 for 5m (< 10m), then drops back at 20:38
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.set_state("binary_sensor.tv_side_occupancy", STATE_ON)
    await h.advance_to(_est(2026, 12, 26, 20, 38, 0))
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_OFF)
    await h.set_state("binary_sensor.tv_side_occupancy", STATE_OFF)

    # Past ALL original deadlines (20:35, 20:43, 20:48): MUST be 0 spurious wakes!
    await h.advance_to(_est(2026, 12, 26, 20, 50, 0))
    assert len(h.ai_calls) == calls

    # Re-enter entity all_of at 20:51:00 -> must wait FULL 5m (not fire at 20:53)!
    await h.advance_to(_est(2026, 12, 26, 20, 51, 0))
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_to(_est(2026, 12, 26, 20, 54, 0))
    assert len(h.ai_calls) == calls
    await h.advance_to(_est(2026, 12, 26, 20, 56, 10))
    assert len(h.ai_calls) == calls + 1

    # Also verify NumericTrigger & CertaintyTrigger fresh full for_minutes reset on re-entry
    # AND >1h unavailable grace expiry!
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Resetting thresholds.",
                "watch": {
                    "triggers": (
                        [{"entity": "light.movie_light", "state": "on"}]
                        if c.get("trigger_event", {}).get("type") == "watch_triggered"
                        else [
                            {
                                "entity": "sensor.tv_power",
                                "above": 50.0,
                                "for_minutes": 10.0,
                            },
                            {
                                "certainty": "occupied",
                                "above": 92.0,
                                "for_minutes": 10.0,
                            },
                        ]
                    ),
                    "recheck_at": None,
                    "watching_summary": "Numeric & certainty re-entry test.",
                },
            }
        }
    }
    await h.advance_to(_est(2026, 12, 26, 21, 5, 0))
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    calls_re = len(h.ai_calls)
    # Numeric enters >50W for 6m (21:06->21:12), reverts, then re-enters at 21:15 -> must wait full 10m (21:25)
    await h.advance_to(_est(2026, 12, 26, 21, 6, 0))
    await h.set_state("sensor.tv_power", "100.0")
    await h.advance_to(_est(2026, 12, 26, 21, 12, 0))
    await h.set_state("sensor.tv_power", "10.0")
    await h.advance_to(_est(2026, 12, 26, 21, 15, 0))
    await h.set_state("sensor.tv_power", "100.0")
    await h.advance_to(_est(2026, 12, 26, 21, 22, 0))
    assert len(h.ai_calls) == calls_re  # 7m < 10m -> must NOT inherit aborted 6m!
    await h.advance_to(_est(2026, 12, 26, 21, 25, 10))
    assert len(h.ai_calls) == calls_re + 1

    # >1h unavailable grace expiry: light.movie_light unavailable for 65m stops holding last valid state
    await h.set_state("light.movie_light", STATE_ON)
    await h.advance_by(seconds=10)
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)
    await h.advance_by(minutes=30)
    diag_grace = await h.get_diagnostics()
    assert (
        diag_grace["occupancy"]["loft"]["sensors"]["light.movie_light"]["state"] == "on"
    )
    assert (
        diag_grace["occupancy"]["loft"]["sensors"]["light.movie_light"].get(
            "unavailable_grace"
        )
        is True
    )
    await h.advance_by(minutes=35)
    diag_expired = await h.get_diagnostics()
    assert (
        diag_expired["occupancy"]["loft"]["sensors"]["light.movie_light"]["state"]
        == STATE_UNAVAILABLE
    )
    await h.set_state("light.movie_light", STATE_OFF)

    # (b) Midnight rollover: timed event ending 23:45 vs all-day event ending 00:00
    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Late Movie Night",
                "description": "Late showing.",
                "playbook": "Movie Night",
                "start": "2026-12-26T21:30:00-05:00",
                "end": "2026-12-26T23:45:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
            },
            {
                "action": "add",
                "summary": "All-Day Yesterday Event",
                "description": "Yesterday only.",
                "start": "2026-12-26",
                "end": "2026-12-27",
                "all_day": True,
                "spaces": {},
            },
        ],
        now=h.now,
    )
    await h.advance_to(_est(2026, 12, 27, 0, 10, 0))
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    ctx = h.ai_calls[-1].context
    ended_summaries = [ev["summary"] for ev in (ctx.get("recently_ended_events") or [])]
    assert "Late Movie Night" in ended_summaries
    assert "All-Day Yesterday Event" not in ended_summaries
    assert "Movie Night" in (ctx.get("reference_playbooks") or {})
    await h.teardown()


# ---------------------------------------------------------------------------
# S16: Call Butler "Movie night is done now" (Update end=now & Delete)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["update_end_now", "delete"])
async def test_s16_call_butler_movie_night_done_now_cleanly_replaces_watch(
    hass: HomeAssistant, freezer: Any, cancel_mode: str
) -> None:
    """Ending Movie Night early via Call Butler (either shortening end=now or deleting)
    while slow Ecobee occupancy sensors are still 'on' must revert Loft to 56F and
    replace the Movie Night watch cleanly without wake loops or Default fallback.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        active_movie = any(
            ev["summary"] == "Movie Night" for ev in (ctx.get("calendar_events") or [])
        )
        if task == "hvac_butler_nightly_plan":
            start = "00:00:00" if dt_util.now().hour < 21 else "21:00:00"
            if active_movie:
                loft_blocks = [
                    _block("00:00:00", "19:00:00", 56.0, 80.0),
                    _block("19:00:00", "21:30:00", 68.0, 74.0),
                    _block("21:30:00", "24:00:00", 56.0, 80.0),
                ]
                loft_watch = {
                    "triggers": [
                        {
                            "all_of": [
                                {
                                    "entity": "media_player.shield",
                                    "not_state": ["on", "playing", "paused"],
                                    "for_minutes": 5,
                                },
                                {
                                    "entity": "light.movie_light",
                                    "state": "off",
                                    "for_minutes": 5,
                                },
                            ]
                        }
                    ],
                    "recheck_at": None,
                    "watching_summary": "Movie wrap-up.",
                }
            else:
                loft_blocks = [_block(start, "24:00:00", 56.0, 80.0)]
                loft_watch = {
                    "triggers": [
                        {"entity": "media_player.shield", "state": ["on", "playing"]},
                        {"entity": "light.movie_light", "state": "on"},
                    ],
                    "recheck_at": None,
                    "watching_summary": "Post-movie unoccupied watch.",
                }
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly(start),
                    "loft": {
                        "tonight_remaining": loft_blocks,
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": "Updated Loft.",
                        "watch": loft_watch,
                    },
                }
            }
        # Intraday
        return {
            "spaces": {
                **(
                    {"first_floor": _ff_quiet_intraday()}
                    if "first_floor" in ctx["spaces"]
                    else {}
                ),
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Matches plan.",
                    "watch": {
                        "triggers": (
                            [
                                {
                                    "all_of": [
                                        {
                                            "entity": "media_player.shield",
                                            "not_state": ["on", "playing", "paused"],
                                            "for_minutes": 5,
                                        },
                                        {
                                            "entity": "light.movie_light",
                                            "state": "off",
                                            "for_minutes": 5,
                                        },
                                    ]
                                }
                            ]
                            if active_movie
                            else [
                                {
                                    "entity": "media_player.shield",
                                    "state": ["on", "playing"],
                                },
                                {"entity": "light.movie_light", "state": "on"},
                            ]
                        ),
                        "recheck_at": None,
                        "watching_summary": (
                            "Movie wrap-up."
                            if active_movie
                            else "Post-movie unoccupied watch."
                        ),
                    },
                },
            }
        }

    h.ai_handler = _ai
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)

    await h.coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Movie night until 9:30"}],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Movie Night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-26T19:00:00-05:00",
                "end": "2026-12-26T21:30:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
            }
        ],
    )
    await hass.async_block_till_done()
    movie_uid = h.coordinator.calendar_store.events[0].uid
    assert h.loft_heat_at("20:45") == 68.0

    # At 20:45 user turns off SHIELD & light (Ecobee still 'on') and tells Call Butler "Movie night is done now"
    await h.advance_to(_est(2026, 12, 26, 20, 45, 0))
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.set_state("light.movie_light", STATE_OFF)

    if cancel_mode == "update_end_now":
        action = {
            "action": "update",
            "uid": movie_uid,
            "summary": "Movie Night",
            "description": "Movie Night ended early.",
            "playbook": "Movie Night",
            "start": "2026-12-26T19:00:00-05:00",
            "end": "2026-12-26T20:45:00-05:00",
            "all_day": False,
            "spaces": {"loft": "Follow Movie Night playbook."},
        }
    else:
        action = {"action": "delete", "uid": movie_uid}

    await h.coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Movie night is done now"}],
        proposed_actions=[action],
    )
    await hass.async_block_till_done()

    # For update_end_now, single-call replan must see Movie Night in recently_ended_events + playbook
    if cancel_mode == "update_end_now":
        last_plan = [
            c for c in h.ai_calls if c.task_name == "hvac_butler_nightly_plan"
        ][-1]
        assert any(
            ev["summary"] == "Movie Night"
            for ev in (last_plan.context.get("recently_ended_events") or [])
        )
        assert "Movie Night" in (last_plan.context.get("reference_playbooks") or {})

    assert h.loft_heat_at("20:50") == 56.0
    diag = await h.get_diagnostics()
    assert diag["occupancy"]["loft"]["watch"]["is_default"] is False
    assert (
        diag["occupancy"]["loft"]["watch"]["watching_summary"]
        == "Post-movie unoccupied watch."
    )

    # No spurious wake over the next 15m while Ecobee decays off
    calls = len(h.ai_calls)
    await h.advance_to(_est(2026, 12, 26, 20, 58, 0))
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_OFF)
    await h.advance_by(minutes=1)
    assert len(h.ai_calls) == calls
    await h.teardown()


# ---------------------------------------------------------------------------
# S17: Call Butler "extend Movie Night by 30 minutes" (Pre-21:00 & Post-21:00)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("extend_hour,extend_min", [(20, 30), (21, 10)])
async def test_s17_call_butler_extend_movie_night_preserves_watches(
    hass: HomeAssistant, freezer: Any, extend_hour: int, extend_min: int
) -> None:
    """Extending Movie Night from 21:30 to 22:00 (pre- or post-21:00) must extend
    Loft comfort to 22:00, preserve the SHIELD/Movie light wrap-up watch, and
    move the safety ceiling cleanly to 22:00.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        ev = next(
            e
            for e in (ctx.get("calendar_events") or [])
            if e["summary"] == "Movie Night"
        )
        end_hm = ev["end"][11:16] + ":00"
        wrap_watch = {
            "triggers": [
                {
                    "all_of": [
                        {
                            "entity": "media_player.shield",
                            "not_state": ["on", "playing", "paused"],
                            "for_minutes": 5,
                        },
                        {
                            "entity": "light.movie_light",
                            "state": "off",
                            "for_minutes": 5,
                        },
                    ]
                }
            ],
            "recheck_at": None,
            "watching_summary": f"Watch for wrap-up through {end_hm}.",
        }
        if task == "hvac_butler_nightly_plan":
            start = "00:00:00" if dt_util.now().hour < 21 else "21:00:00"
            blocks = (
                [
                    _block("00:00:00", "19:00:00", 56.0, 80.0),
                    _block("19:00:00", end_hm, 68.0, 74.0),
                    _block(end_hm, "24:00:00", 56.0, 80.0),
                ]
                if start == "00:00:00"
                else [
                    _block("21:00:00", end_hm, 68.0, 74.0),
                    _block(end_hm, "24:00:00", 56.0, 80.0),
                ]
            )
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly(start),
                    "loft": {
                        "tonight_remaining": blocks,
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": f"Movie Night until {end_hm}.",
                        "watch": wrap_watch,
                    },
                }
            }
        return {
            "spaces": {
                **(
                    {"first_floor": _ff_quiet_intraday()}
                    if "first_floor" in ctx["spaces"]
                    else {}
                ),
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Movie Night active.",
                    "watch": wrap_watch,
                },
            }
        }

    h.ai_handler = _ai
    await h.coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Movie night until 9:30"}],
        proposed_actions=[
            {
                "action": "add",
                "summary": "Movie Night",
                "description": "Movie Night in Loft.",
                "playbook": "Movie Night",
                "start": "2026-12-26T19:00:00-05:00",
                "end": "2026-12-26T21:30:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
            }
        ],
    )
    await hass.async_block_till_done()
    movie_uid = h.coordinator.calendar_store.events[0].uid

    # Extend to 22:00 at extend_hour:extend_min
    await h.advance_to(_est(2026, 12, 26, extend_hour, extend_min, 0))
    await h.coordinator.async_commit_briefing(
        messages=[{"role": "user", "content": "Extend Movie Night by 30 minutes"}],
        proposed_actions=[
            {
                "action": "update",
                "uid": movie_uid,
                "summary": "Movie Night",
                "description": "Extended Movie Night.",
                "playbook": "Movie Night",
                "start": "2026-12-26T19:00:00-05:00",
                "end": "2026-12-26T22:00:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Follow Movie Night playbook."},
            }
        ],
    )
    await hass.async_block_till_done()

    assert h.loft_heat_at("21:45") == 68.0
    assert h.loft_heat_at("22:05") == 56.0
    diag = await h.get_diagnostics()
    loft_watch = diag["occupancy"]["loft"]["watch"]
    assert loft_watch["is_default"] is False
    assert "media_player.shield" in json.dumps(loft_watch["triggers"])
    assert "light.movie_light" in json.dumps(loft_watch["triggers"])
    # Silent safety ceiling uses DEFAULT_WATCH_TTL (4h from replan time), not clipped to schedule boundary
    assert loft_watch["is_safety_ceiling"] is True
    expected_recheck = (dt_util.as_utc(h.now) + timedelta(hours=4)).isoformat()
    assert loft_watch["recheck_at_utc"] == expected_recheck
    await h.teardown()


# ---------------------------------------------------------------------------
# S18: "Movie Night" Discovered on External Calendar Functions Like Call Butler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s18_external_calendar_movie_night_functions_like_call_butler(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Movie Night imported from an external calendar warms Loft at 19:00, transitions
    to wrap-up watch when SHIELD turns 'on' at 19:04:24, and sets back 5m after exit.
    """
    h = MovieNightHouseHarness(
        hass,
        freezer,
        start_at=_est(2026, 12, 26, 14, 0, 0),
        external_calendars=["calendar.alissa"],
    )
    await h.setup()

    h.external_calendar_events["calendar.alissa"] = [
        {
            "uid": "ext-movie-1",
            "summary": "Movie Night",
            "start": "2026-12-26T19:00:00-05:00",
            "end": "2026-12-26T21:30:00-05:00",
            "description": "Family movie in the loft",
        }
    ]

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        if task == "hvac_butler_calendar_triage":
            ev = ctx["events_to_triage"][0]
            return {
                "decisions": [
                    {
                        "event_key": ev["event_key"],
                        "decision": "import",
                        "summary": "Movie Night",
                        "description": "Movie Night in Loft.",
                        "playbook": "Movie Night",
                        "people": {"Doug": "home", "Alissa": "home"},
                        "spaces": {"loft": "Follow Movie Night playbook."},
                    }
                ]
            }
        if task == "hvac_butler_nightly_plan":
            start = "00:00:00" if dt_util.now().hour < 21 else "21:00:00"
            loft_cert = ctx["spaces"]["loft"].get("occupancy_certainty") or {}
            active_now = loft_cert.get("occupied", 0) >= 70
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly(start),
                    "loft": {
                        "tonight_remaining": (
                            [
                                _block("00:00:00", "19:00:00", 56.0, 80.0),
                                _block("19:00:00", "21:30:00", 68.0, 74.0),
                                _block("21:30:00", "24:00:00", 56.0, 80.0),
                            ]
                            if start == "00:00:00"
                            else [
                                _block("21:00:00", "21:30:00", 68.0, 74.0),
                                _block("21:30:00", "24:00:00", 56.0, 80.0),
                            ]
                        ),
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": "Movie Night 19:00-21:30.",
                        "watch": {
                            "triggers": (
                                [
                                    {
                                        "all_of": [
                                            {
                                                "entity": "media_player.shield",
                                                "not_state": [
                                                    "on",
                                                    "playing",
                                                    "paused",
                                                ],
                                                "for_minutes": 5,
                                            },
                                            {
                                                "entity": "light.movie_light",
                                                "state": "off",
                                                "for_minutes": 5,
                                            },
                                        ]
                                    }
                                ]
                                if active_now
                                else [
                                    {
                                        "entity": "media_player.shield",
                                        "state": ["on", "playing"],
                                    },
                                    {"entity": "light.movie_light", "state": "on"},
                                ]
                            ),
                            "recheck_at": None,
                            "watching_summary": "Watch loft.",
                        },
                    },
                }
            }
        # Intraday
        sensors = ctx["spaces"]["loft"]["presence_sensors"]
        shield_on = sensors["media_player.shield"]["state"] in ("on", "playing")
        light_on = sensors["light.movie_light"]["state"] == "on"
        now_time = ctx["now_time"]
        return {
            "spaces": {
                **(
                    {"first_floor": _ff_quiet_intraday()}
                    if "first_floor" in ctx["spaces"]
                    else {}
                ),
                "loft": {
                    "schedule_updates": (
                        [_block(now_time, "24:00:00", 56.0, 80.0)]
                        if (not shield_on and not light_on and now_time >= "21:15:00")
                        else None
                    ),
                    "comfort_boost": None,
                    "intraday_explanation": "Movie Night state reconciled.",
                    "watch": {
                        "triggers": (
                            [
                                {
                                    "all_of": [
                                        {
                                            "entity": "media_player.shield",
                                            "not_state": ["on", "playing", "paused"],
                                            "for_minutes": 5,
                                        },
                                        {
                                            "entity": "light.movie_light",
                                            "state": "off",
                                            "for_minutes": 5,
                                        },
                                    ]
                                }
                            ]
                            if (shield_on or light_on)
                            else [
                                {
                                    "entity": "media_player.shield",
                                    "state": ["on", "playing"],
                                },
                                {"entity": "light.movie_light", "state": "on"},
                            ]
                        ),
                        "recheck_at": None,
                        "watching_summary": "Movie Night watch.",
                    },
                },
            }
        }

    h.ai_handler = _ai
    await h.set_state("climate.loft_space", "heat_cool", {"current_temperature": 68.0})
    stats = await h.coordinator.async_scan_external_calendars(days=2)
    await hass.async_block_till_done()
    assert stats["imported"] == 1
    assert h.loft_heat_at("19:30") == 68.0

    # 19:00 baked boundary -> native schedule handles it, 0 AI wakes
    calls_before_1900 = len(h.ai_calls)
    await h.advance_to(_est(2026, 12, 26, 19, 0, 5))
    assert len(h.ai_calls) == calls_before_1900

    # 19:04:24 SHIELD turns 'on' -> wakes Intraday and installs wrap-up watch
    await h.advance_to(_est(2026, 12, 26, 19, 4, 24))
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.advance_by(seconds=6)
    assert len(h.ai_calls) == calls_before_1900 + 1

    # 21:00 Nightly preserves wrap-up watch; 21:14 exit triggers setback at 21:19:05
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))
    await h.advance_to(_est(2026, 12, 26, 21, 14, 0))
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.advance_to(_est(2026, 12, 26, 21, 19, 10))
    assert h.loft_heat_at("21:20") == 56.0
    await h.teardown()


# ---------------------------------------------------------------------------
# S19: "Movie Night" on Multiple Calendars with Overlapping / Differing Times
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s19_multiple_calendars_overlapping_movie_night_union_without_interference(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Alissa's calendar has Movie Night 19:00-21:30; Doug's has 19:30-22:00.
    Triage prompt must instruct preserving extended overlap; both events coexist
    to cover union 19:00-22:00 without 21:30 cutting off 22:00; deleting Doug's
    copy cleanly shrinks back to Alissa's 19:00-21:30.
    """
    h = MovieNightHouseHarness(
        hass,
        freezer,
        start_at=_est(2026, 12, 26, 14, 0, 0),
        external_calendars=["calendar.alissa", "calendar.doug"],
    )
    await h.setup()

    h.external_calendar_events["calendar.alissa"] = [
        {
            "uid": "alissa-mn",
            "summary": "Movie Night",
            "start": "2026-12-26T19:00:00-05:00",
            "end": "2026-12-26T21:30:00-05:00",
        }
    ]
    h.external_calendar_events["calendar.doug"] = [
        {
            "uid": "doug-mn",
            "summary": "Movie Night",
            "start": "2026-12-26T19:30:00-05:00",
            "end": "2026-12-26T22:00:00-05:00",
        }
    ]

    triage_prompts: list[str] = []

    def _ai(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        if task == "hvac_butler_calendar_triage":
            return {
                "decisions": [
                    {
                        "event_key": ev["event_key"],
                        "decision": "import",
                        "summary": "Movie Night",
                        "description": f"From {ev['calendar']}",
                        "playbook": "Movie Night",
                        "people": {"Doug": "home", "Alissa": "home"},
                        "spaces": {"loft": "Follow Movie Night playbook."},
                    }
                    for ev in ctx["events_to_triage"]
                ]
            }
        # Union across all active Movie Night events
        movie_evs = [
            ev
            for ev in (ctx.get("calendar_events") or [])
            if ev["summary"] == "Movie Night"
        ]
        min_start = min(ev["start"][11:16] for ev in movie_evs) + ":00"
        max_end = max(ev["end"][11:16] for ev in movie_evs) + ":00"
        if task == "hvac_butler_nightly_plan":
            start = "00:00:00" if dt_util.now().hour < 21 else "21:00:00"
            blocks = (
                [
                    _block("00:00:00", min_start, 56.0, 80.0),
                    _block(min_start, max_end, 68.0, 74.0),
                    _block(max_end, "24:00:00", 56.0, 80.0),
                ]
                if start == "00:00:00"
                else [
                    _block("21:00:00", max_end, 68.0, 74.0),
                    _block(max_end, "24:00:00", 56.0, 80.0),
                ]
            )
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly(start),
                    "loft": {
                        "tonight_remaining": blocks,
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": f"Movie Night union {min_start}-{max_end}.",
                        "watch": {
                            "triggers": [
                                {
                                    "entity": "media_player.shield",
                                    "state": ["on", "playing"],
                                }
                            ],
                            "recheck_at": None,
                            "watching_summary": "Watch SHIELD.",
                        },
                    },
                }
            }
        return {
            "spaces": {
                **(
                    {"first_floor": _ff_quiet_intraday()}
                    if "first_floor" in ctx["spaces"]
                    else {}
                ),
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Union active.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "media_player.shield",
                                "state": ["on", "playing"],
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch SHIELD.",
                    },
                },
            }
        }

    h.ai_handler = _ai
    await h.set_state("climate.loft_space", "heat_cool", {"current_temperature": 68.0})
    stats = await h.coordinator.async_scan_external_calendars(days=2)
    await hass.async_block_till_done()
    assert stats["imported"] == 2
    triage_prompts = [
        c.instructions
        for c in h.ai_calls
        if c.task_name == "hvac_butler_calendar_triage"
    ]
    # Triage prompt must explicitly warn not to ignore overlapping events with different spans
    assert "union window" in triage_prompts[0].lower()
    assert h.loft_heat_at("19:15") == 68.0
    assert h.loft_heat_at("21:45") == 68.0
    assert h.loft_heat_at("22:05") == 56.0

    # Advancing past Alissa's 21:30 end boundary must NOT drop Doug's 22:00 window!
    await h.advance_to(_est(2026, 12, 26, 21, 30, 5))
    assert h.loft_heat_at("21:45") == 68.0

    # Delete Doug's copy while Alissa's event is updated to 21:40 -> Alissa's survives untouched
    h.external_calendar_events["calendar.doug"] = []
    h.external_calendar_events["calendar.alissa"][0]["end"] = (
        "2026-12-26T21:40:00-05:00"
    )
    stats2 = await h.coordinator.async_scan_external_calendars(days=2)
    await hass.async_block_till_done()
    assert stats2["deleted"] == 1
    assert h.loft_heat_at("21:38") == 68.0
    assert h.loft_heat_at("21:45") == 56.0
    await h.teardown()


# ---------------------------------------------------------------------------
# S20: Simulated HA Restart Mid-Movie Night Preserves Active Watch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s20_simulated_ha_restart_mid_movie_preserves_watch_zero_spurious_wakes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """HA restarts at 20:30 during Movie Night. The active SHIELD/Movie light wrap-up
    watch must be restored across restart (NOT reset to Default startup watch), cause
    0 spurious AI wakes on boot, and still fire cleanly 5m after 21:14 exit.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 5, 0))
    await h.setup()
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)

    def _ai_s20(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        is_exit = ctx["now_time"] >= "21:15:00"
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": (
                        [_block(ctx["now_time"], "24:00:00", 56.0, 80.0)]
                        if is_exit
                        else [
                            _block(ctx["now_time"], "21:30:00", 68.0, 74.0),
                            _block("21:30:00", "24:00:00", 56.0, 80.0),
                        ]
                    ),
                    "comfort_boost": None,
                    "intraday_explanation": "Movie Night watch.",
                    "watch": {
                        "triggers": (
                            [
                                {
                                    "entity": "media_player.shield",
                                    "state": ["on", "playing"],
                                },
                                {"entity": "light.movie_light", "state": "on"},
                            ]
                            if is_exit
                            else [
                                {
                                    "all_of": [
                                        {
                                            "entity": "media_player.shield",
                                            "not_state": ["on", "playing", "paused"],
                                            "for_minutes": 5,
                                        },
                                        {
                                            "entity": "light.movie_light",
                                            "state": "off",
                                            "for_minutes": 5,
                                        },
                                    ]
                                }
                            ]
                        ),
                        "recheck_at": (
                            None if is_exit else "2026-12-26T21:30:00-05:00"
                        ),
                        "watching_summary": (
                            "Post-movie watch."
                            if is_exit
                            else "Movie Night wrap-up watch."
                        ),
                    },
                }
            }
        }

    h.ai_handler = _ai_s20
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(h.ai_calls) == 1

    # Simulate HA restart at 20:30: unload entry, set CoreState.starting, re-setup entry
    await h.advance_to(_est(2026, 12, 26, 20, 30, 0))
    assert h.entry is not None
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()

    hass.state = CoreState.starting
    # Simulate cold boot: entities start unavailable before integrations finish loading
    await h.set_state("media_player.shield", STATE_UNAVAILABLE)
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()

    # HA declares startup finished, then entities come back online as 'on'
    hass.state = CoreState.running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await h.advance_by(seconds=5)
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)
    await h.advance_by(seconds=15)

    # Active watch MUST be preserved verbatim and ZERO spurious AI calls on boot!
    assert len(h.ai_calls) == 1
    diag = await h.get_diagnostics()
    restored = diag["occupancy"]["loft"]["watch"]
    assert restored["is_default"] is False
    assert restored["watching_summary"] == "Movie Night wrap-up watch."
    assert "media_player.shield" in json.dumps(restored["triggers"])
    assert "light.movie_light" in json.dumps(restored["triggers"])

    # Exit at 21:14 -> preserved watch STILL fires cleanly at 21:19:05!
    await h.advance_to(_est(2026, 12, 26, 21, 14, 0))
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_to(_est(2026, 12, 26, 21, 19, 10))
    assert len(h.ai_calls) == 2
    assert h.loft_heat_at("21:20") == 56.0
    await h.teardown()


# ---------------------------------------------------------------------------
# S21: Simulated HA Restart with Expired Watch & Delayed Entity Startup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s21_ha_restart_expired_watch_waits_for_startup_and_entities_online(
    hass: HomeAssistant, freezer: Any
) -> None:
    """If a watch expires while HA is rebooting, it MUST NOT fire while HA is still
    starting OR while trigger entities or ANY configured climate entity are still
    unavailable/unknown; once all are online + settle delay, it fires cleanly.
    Also verifies 90s max cap if one permanently dead sensor never recovers.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 0, 0))
    await h.setup()
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)

    def _ai_s21(task: str, ctx: dict[str, Any], retry_note: str) -> dict[str, Any]:
        now_dt = dt_util.now()
        next_recheck = (now_dt + timedelta(minutes=2)).isoformat()
        light_is_off = (
            ctx["spaces"]["loft"]["presence_sensors"]["light.movie_light"]["state"]
            == "off"
        )
        return {
            "spaces": {
                sid: {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Post-restart check.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "light.movie_light",
                                "state": "on" if light_is_off else "off",
                                "for_minutes": 10,
                            }
                        ],
                        "recheck_at": (
                            "2026-12-26T21:00:00-05:00"
                            if now_dt.hour == 20
                            else next_recheck
                        ),
                        "watching_summary": "Recheck watch.",
                    },
                }
                for sid in ctx["spaces"]
            }
        }

    h.ai_handler = _ai_s21
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(h.ai_calls) == 1

    # Unload at 20:55; HA comes back at 21:05 (watch expired 5m ago while down!)
    await h.advance_to(_est(2026, 12, 26, 20, 55, 0))
    assert h.entry is not None
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()

    await h.advance_to(_est(2026, 12, 26, 21, 5, 0))
    hass.state = CoreState.starting
    # Simulate entities still booting / unavailable during HA startup
    await h.set_state("climate.loft_space", STATE_UNAVAILABLE)
    await h.set_state("media_player.shield", STATE_UNKNOWN)
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)

    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()

    # Still starting -> MUST NOT fire!
    await h.advance_by(seconds=15)
    assert len(h.ai_calls) == 1

    # HA declares started, but climate.loft_space and triggers are still offline -> MUST NOT fire!
    hass.state = CoreState.running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await h.advance_by(seconds=20)
    assert len(h.ai_calls) == 1

    # Triggers come online, but climate.loft_space is STILL unavailable -> MUST STILL wait!
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_by(seconds=20)
    assert len(h.ai_calls) == 1

    # climate.loft_space finally comes online -> after brief settle delay, expired watch fires cleanly!
    await h.set_state(
        "climate.loft_space",
        "heat_cool",
        {"current_temperature": 66.5, "preset_mode": "Butler"},
    )
    await h.advance_by(seconds=15)
    assert len(h.ai_calls) == 2
    # Verify AI received real live climate & trigger states (not unavailable!)
    post_boot_ctx = h.ai_calls[-1].context["spaces"]["loft"]
    assert post_boot_ctx["current_temp"] == 66.5
    assert post_boot_ctx["presence_sensors"]["media_player.shield"]["state"] == "off"
    assert post_boot_ctx["presence_sensors"]["light.movie_light"]["state"] == "off"

    # Part 2: Permanently dead sensor must NOT deadlock past 90s max wait!
    # Advance to 21:10 (past the 2m recheck_at installed at ~21:06) while HA is down!
    await h.advance_to(_est(2026, 12, 26, 21, 7, 0))
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()
    await h.advance_to(_est(2026, 12, 26, 21, 10, 0))
    hass.state = CoreState.starting
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()

    hass.state = CoreState.running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    calls_before_cap = len(h.ai_calls)

    # At 60s (< 90s cap): still waiting
    await h.advance_by(seconds=60)
    assert len(h.ai_calls) == calls_before_cap

    # Past 90s cap + settle: fires despite the dead bulb so system never deadlocks!
    await h.advance_by(seconds=45)
    assert len(h.ai_calls) == calls_before_cap + 1
    await h.teardown()


# ---------------------------------------------------------------------------
# S22: Persistence Integrity Across AI Outage Retry & Immediate Unload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s22_persistence_survives_ai_outage_immediate_unload_and_swept_renewal(
    hass: HomeAssistant, freezer: Any
) -> None:
    """(a) arm_retry_lease during an AI outage must NOT overwrite the real persisted watch.
    (b) Calling async_unload immediately after install_watch (without draining background
        tasks first) must flush the save so the watch survives restart.
    (c) ensure_timer_armed(renew_expired_as_ceiling=True) persists the renewed ceiling.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 5, 0))
    await h.setup()
    await h.set_state("media_player.shield", MediaPlayerState.ON)
    await h.set_state("light.movie_light", STATE_ON)

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Movie active.",
                "watch": {
                    "triggers": [
                        {
                            "all_of": [
                                {
                                    "entity": "media_player.shield",
                                    "not_state": ["on", "playing", "paused"],
                                    "for_minutes": 5,
                                },
                                {
                                    "entity": "light.movie_light",
                                    "state": "off",
                                    "for_minutes": 5,
                                },
                            ]
                        }
                    ],
                    "recheck_at": "2026-12-26T21:30:00-05:00",
                    "watching_summary": "Real Movie Night watch.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    h.coordinator.watch_manager.arm_retry_lease("loft")
    await hass.async_block_till_done()

    assert h.entry is not None
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()
    diag = await h.get_diagnostics()
    assert (
        diag["occupancy"]["loft"]["watch"]["watching_summary"]
        == "Real Movie Night watch."
    )

    # (b) Install a brand-new watch and IMMEDIATELY unload without awaiting block_till_done!
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [
                {"entity": "light.movie_light", "state": "off", "for_minutes": 8}
            ],
            "recheck_at": "2026-12-26T22:00:00-05:00",
            "watching_summary": "Flushed before unload.",
        },
    )
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()
    diag2 = await h.get_diagnostics()
    assert (
        diag2["occupancy"]["loft"]["watch"]["watching_summary"]
        == "Flushed before unload."
    )

    # (c) ensure_timer_armed(renew_expired_as_ceiling=True) must persist renewed ceiling
    await h.advance_to(_est(2026, 12, 26, 22, 5, 0))
    h.coordinator.watch_manager.sweep_due_rechecks(
        dt_util.as_utc(h.now) + timedelta(minutes=5), now_utc=dt_util.as_utc(h.now)
    )
    h.coordinator.watch_manager.ensure_timer_armed(
        "loft", now_utc=dt_util.as_utc(h.now), renew_expired_as_ceiling=True
    )
    renewed = h.coordinator.watch_manager.get_space_watch("loft")
    assert renewed is not None and renewed.recheck_at_utc > dt_util.as_utc(h.now)
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()
    after_restart = h.coordinator.watch_manager.get_space_watch("loft")
    assert after_restart is not None
    assert after_restart.recheck_at_utc == renewed.recheck_at_utc
    await h.teardown()


# ---------------------------------------------------------------------------
# S23: Restart with Persisted CertaintyTrigger + Cold Offline Entities
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s23_restart_certainty_trigger_not_poisoned_by_offline_boot_states(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Persisted CertaintyTrigger(occupied > 70, for_minutes=15) across HA restart:
    while entity boots unavailable -> on (with last_changed 30m ago), startup must NOT
    poison ThresholdSideTracker with matching=False and delay firing another 15m.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Watching certainty.",
                "watch": {
                    "triggers": (
                        [{"entity": "light.movie_light", "state": "on"}]
                        if c.get("trigger_event", {}).get("type") == "watch_triggered"
                        else [
                            {
                                "certainty": "occupied",
                                "above": 70.0,
                                "for_minutes": 15.0,
                            }
                        ]
                    ),
                    "recheck_at": None,
                    "watching_summary": "Watch loft occupied 15m.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(h.ai_calls) == 1

    assert h.entry is not None
    await h.advance_to(_est(2026, 12, 26, 19, 5, 0))
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()

    await h.advance_to(_est(2026, 12, 26, 19, 10, 0))
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    saved_state = hass.states.get("binary_sensor.loft_heat_occupancy")
    assert saved_state is not None

    await h.advance_to(_est(2026, 12, 26, 19, 40, 0))
    hass.state = CoreState.starting
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_UNAVAILABLE)
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()

    hass.state = CoreState.running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    hass.states.async_set(
        "binary_sensor.loft_heat_occupancy",
        STATE_ON,
        dict(saved_state.attributes),
    )
    st_live = hass.states.get("binary_sensor.loft_heat_occupancy")
    assert st_live is not None
    object.__setattr__(st_live, "last_changed", saved_state.last_changed)
    await hass.async_block_till_done()

    # After 10s settle: occupied > 70 has been true for 30m >= 15m -> MUST fire immediately!
    await h.advance_by(seconds=15)
    assert len(h.ai_calls) == 2
    await h.teardown()


# ---------------------------------------------------------------------------
# S24: Cold-Start Boot Without Persisted Watch While Entities Start Offline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s24_cold_start_boot_rebuilds_default_watch_once_entities_come_online(
    hass: HomeAssistant, freezer: Any
) -> None:
    """On cold start (no persisted watch) when entities start offline/missing during
    CoreState.starting, default watch MUST be rebuilt once entities come online so
    TV device_class is recognized and an already-occupied room watches vacancy (not == on).
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    hass.state = CoreState.starting
    await h.setup(online=False)

    hass.state = CoreState.running
    h.seed_entities(online=True)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await h.advance_by(seconds=15)

    diag = await h.get_diagnostics()
    loft_watch = diag["occupancy"]["loft"]["watch"]
    shield_trigs = [
        t for t in loft_watch["triggers"] if t.get("entity") == "media_player.shield"
    ]
    assert shield_trigs and "on" in shield_trigs[0]["state"]

    await h.teardown()
    h2 = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 5, 0))
    hass.state = CoreState.starting
    await h2.setup(online=False)
    hass.state = CoreState.running
    h2.seed_entities(online=True)
    await h2.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await h2.advance_by(seconds=15)

    diag2 = await h2.get_diagnostics()
    loft_watch2 = diag2["occupancy"]["loft"]["watch"]
    assert "all_of" in loft_watch2["triggers"][0]
    assert all(leaf["state"] == "off" for leaf in loft_watch2["triggers"][0]["all_of"])
    await h2.teardown()


# ---------------------------------------------------------------------------
# S25: Emission Validation Inside 5s Coalesce Window & Hysteresis Band
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s25_emission_validation_not_fooled_by_stale_numeric_or_certainty_tracker(
    hass: HomeAssistant, freezer: Any
) -> None:
    """(a) Numeric value dropping from 120W to 48W (inside hysteresis band of above: 50)
        must NOT falsely reject a new above: 50 trigger.
    (b) Certainty dipping within the 5s coalesce window must NOT falsely reject a new
        certainty.occupied > 70 trigger.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()
    await h.set_state(
        "sensor.tv_power",
        "120.0",
        {"device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"},
    )
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [
                {"entity": "sensor.tv_power", "above": 50.0, "for_minutes": 60}
            ],
            "recheck_at": None,
            "watching_summary": "Track power.",
        },
    )
    await h.advance_to(_est(2026, 12, 26, 19, 20, 0))

    # Drop to 48.0W (inside hysteresis band 50 - 2.5 = 47.5W)
    await h.set_state("sensor.tv_power", "48.0")
    retry_notes: list[str] = []
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Watching TV power.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "sensor.tv_power",
                                "above": 50.0,
                                "for_minutes": 10.0,
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch TV > 50W.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]
    # HIGH-2: install_watch must NOT inherit stale hysteresis and suppress/revert to default!
    loft_w = h.coordinator.watch_manager.get_space_watch("loft")
    assert loft_w is not None
    assert loft_w.is_default is False
    assert loft_w.watching_summary == "Watch TV > 50W."

    # Also verify a 30m watch installed at 48W (below 50W) does NOT falsely fire 10m later
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [
                {"entity": "sensor.tv_power", "above": 50.0, "for_minutes": 30.0}
            ],
            "recheck_at": None,
            "watching_summary": "Watch TV > 50W for 30m.",
        },
    )
    calls_before = len(h.ai_calls)
    await h.advance_by(minutes=12)
    assert len(h.ai_calls) == calls_before

    # (b) Certainty was occupied > 70 for 30m, then sensor just turned off 1s ago (inside 5s coalesce)
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    await h.advance_to(_est(2026, 12, 26, 19, 50, 0))
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [{"certainty": "occupied", "above": 70.0, "for_minutes": 60.0}],
            "recheck_at": None,
            "watching_summary": "Track certainty.",
        },
    )
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_OFF)
    retry_notes.clear()
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Room vacant; watch arrival.",
                    "watch": {
                        "triggers": [
                            {
                                "certainty": "occupied",
                                "above": 70.0,
                                "for_minutes": 10.0,
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch arrival.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]
    await h.teardown()


# ---------------------------------------------------------------------------
# S26: Numeric Continuity Across Unavailable Recovery & Chatty 5s Smart Plug
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s26_numeric_unavailable_recovery_and_chatty_5s_plug_continuity(
    hass: HomeAssistant, freezer: Any
) -> None:
    """(a) 120W -> unavailable -> recovers at 5W -> rises to 120W: continuity is BROKEN
        so emitting above: 50 for 10m 1m later must NOT be falsely rejected!
    (b) Chatty 5s smart plug emitting 100 samples over 8m staying >50W must STILL
        be caught as already satisfied for above: 50 for 5m (not evicted by maxlen=48)!
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()
    await h.set_state(
        "sensor.tv_power",
        "120.0",
        {"device_class": SensorDeviceClass.POWER, "unit_of_measurement": "W"},
    )
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [
                {"entity": "sensor.tv_power", "below": 15.0, "for_minutes": 5}
            ],
            "recheck_at": None,
            "watching_summary": "Track power.",
        },
    )
    await h.advance_to(_est(2026, 12, 26, 19, 5, 0))
    await h.set_state("sensor.tv_power", STATE_UNAVAILABLE)
    await h.advance_to(_est(2026, 12, 26, 19, 10, 0))
    await h.set_state("sensor.tv_power", "5.0")
    await h.advance_to(_est(2026, 12, 26, 19, 12, 0))
    await h.set_state("sensor.tv_power", "120.0")
    await h.advance_to(_est(2026, 12, 26, 19, 13, 0))

    retry_notes: list[str] = []
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Confirming 10m TV power.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "sensor.tv_power",
                                "above": 50.0,
                                "for_minutes": 10.0,
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch TV > 50W for 10m.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]

    for i in range(100):
        await h.advance_by(seconds=5)
        await h.set_state("sensor.tv_power", f"{118.0 + (i % 5):.1f}")

    retry_notes.clear()
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Power check.",
                    "watch": {
                        "triggers": [
                            (
                                {
                                    "entity": "sensor.tv_power",
                                    "below": 15.0,
                                    "for_minutes": 5.0,
                                }
                                if r
                                else {
                                    "entity": "sensor.tv_power",
                                    "above": 50.0,
                                    "for_minutes": 5.0,
                                }
                            )
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch power.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(retry_notes) == 2
    assert "already satisfied" in retry_notes[1].lower()

    # (c) HIGH-1 Trace A: same-minute spike 5W -> 120W -> 5W must keep 5W as closing state
    await h.advance_to(_est(2026, 12, 26, 20, 0, 5))
    await h.set_state("sensor.tv_power", "5.0")
    await h.advance_to(_est(2026, 12, 26, 20, 0, 10))
    await h.set_state("sensor.tv_power", "120.0")
    await h.advance_to(_est(2026, 12, 26, 20, 0, 15))
    await h.set_state("sensor.tv_power", "5.0")
    await h.advance_to(_est(2026, 12, 26, 20, 10, 0))
    await h.set_state("sensor.tv_power", "120.0")
    await h.advance_to(_est(2026, 12, 26, 20, 10, 5))
    retry_notes.clear()
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Fresh TV on.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "sensor.tv_power",
                                "above": 50.0,
                                "for_minutes": 5.0,
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch TV > 50W 5m.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]

    # Keep sensor.tv_power subscribed with a quiet watch before (d) so (c)'s 5m trigger doesn't fire & revert
    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [{"entity": "sensor.tv_power", "above": 500.0}],
            "recheck_at": None,
            "watching_summary": "Keep tv_power subscribed.",
        },
    )

    # (d) HIGH-1 Trace B: same-minute falling edge 120W -> 4.8W -> 4.7W preserves below-15 continuity
    await h.advance_to(_est(2026, 12, 26, 20, 20, 5))
    await h.set_state("sensor.tv_power", "120.0")
    await h.advance_to(_est(2026, 12, 26, 20, 20, 10))
    await h.set_state("sensor.tv_power", "4.8")
    await h.advance_to(_est(2026, 12, 26, 20, 20, 15))
    await h.set_state("sensor.tv_power", "4.7")
    await h.advance_to(_est(2026, 12, 26, 20, 25, 20))
    await h.set_state("sensor.tv_power", "4.8")
    await h.advance_to(_est(2026, 12, 26, 20, 25, 25))
    retry_notes.clear()
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Check below 15.",
                    "watch": {
                        "triggers": [
                            (
                                {
                                    "entity": "sensor.tv_power",
                                    "above": 50.0,
                                    "for_minutes": 5.0,
                                }
                                if r
                                else {
                                    "entity": "sensor.tv_power",
                                    "below": 15.0,
                                    "for_minutes": 5.0,
                                }
                            )
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch TV.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert len(retry_notes) == 2
    assert "already satisfied" in retry_notes[1].lower()

    # (e) LOW-1: >1h unavailable grace expiry breaks numeric_history continuity on same-value recovery
    await h.advance_to(_est(2026, 12, 26, 20, 30, 0))
    await h.set_state("sensor.tv_power", "120.0")
    await h.advance_to(_est(2026, 12, 26, 20, 35, 0))
    await h.set_state("sensor.tv_power", STATE_UNAVAILABLE)
    await h.advance_to(_est(2026, 12, 26, 21, 40, 0))  # >1h grace expired
    await h.set_state("sensor.tv_power", "120.0")
    await h.advance_to(_est(2026, 12, 26, 21, 41, 0))
    retry_notes.clear()
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Post-outage recovery.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "sensor.tv_power",
                                "above": 50.0,
                                "for_minutes": 10.0,
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Confirm post-outage > 50W 10m.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]
    await h.teardown()


# ---------------------------------------------------------------------------
# S27: Safety Lease Expiring While Nightly Holds _planning_lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s27_lease_expiry_racing_with_nightly_cannot_clobber_new_watch(
    hass: HomeAssistant, freezer: Any
) -> None:
    """If a space's old safety lease expires while 21:00 Nightly holds _planning_lock,
    _async_handle_lease_expired must NOT overwrite Nightly's new watch or fire a
    redundant stale LEASE_EXPIRED intraday run after Nightly finishes.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 59, 0))
    await h.setup()

    h.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [{"entity": "light.movie_light", "state": "on"}],
            "recheck_at": None,
            "watching_summary": "Old watch.",
        },
        next_boundary_utc=dt_util.as_utc(_est(2026, 12, 26, 21, 0, 2)),
    )

    nightly_started = asyncio.Event()
    release_nightly = asyncio.Event()

    async def _async_ai(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        if task == "hvac_butler_nightly_plan":
            nightly_started.set()
            await release_nightly.wait()
            return {
                "spaces": {
                    "first_floor": _ff_quiet_nightly("21:00:00"),
                    "loft": {
                        "tonight_remaining": [
                            _block("21:00:00", "24:00:00", 56.0, 80.0)
                        ],
                        "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                        "daily_plan_summary": "Nightly plan.",
                        "watch": {
                            "triggers": [
                                {"entity": "light.movie_light", "state": "on"}
                            ],
                            "recheck_at": "2026-12-26T22:30:00-05:00",
                            "watching_summary": "Brand new Nightly explicit watch.",
                        },
                    },
                }
            }
        raise AssertionError(
            f"Unexpected stale intraday call: {task} {ctx.get('trigger_event')}"
        )

    h.async_ai_hook = _async_ai

    h.now = _est(2026, 12, 26, 21, 0, 0)
    freezer.move_to(h.now)
    async_fire_time_changed(hass, h.now)
    await asyncio.wait_for(nightly_started.wait(), timeout=2.0)

    h.now = _est(2026, 12, 26, 21, 0, 2)
    freezer.move_to(h.now)
    async_fire_time_changed(hass, h.now)
    for _ in range(5):
        await asyncio.sleep(0)

    release_nightly.set()
    await hass.async_block_till_done()

    diag = await h.get_diagnostics()
    loft_w = diag["occupancy"]["loft"]["watch"]
    assert loft_w["watching_summary"] == "Brand new Nightly explicit watch."
    assert loft_w["is_safety_ceiling"] is False
    assert loft_w["recheck_at_utc"] == "2026-12-27T03:30:00+00:00"
    assert len(h.ai_calls) == 1
    await h.teardown()


# ---------------------------------------------------------------------------
# S28: Alarm Disarm 2m Ago + CertaintyTrigger(unoccupied < 50, for_minutes=15)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s28_alarm_disarm_bounds_unoccupied_below_certainty_estimation(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Occupancy sensor on for 2h, alarm was armed_away until 2m ago (now disarmed).
    Emitting CertaintyTrigger(unoccupied < 50, for_minutes=15) must NOT falsely walk
    past the disarm timestamp and reject it as already satisfied.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 19, 0, 0))
    await h.setup()
    await h.set_state("binary_sensor.loft_heat_occupancy", STATE_ON)
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            sid: {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "OK.",
                "watch": {
                    "triggers": [{"entity": "light.movie_light", "state": "on"}],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            }
            for sid in c["spaces"]
        }
    }
    await h.set_state(
        "alarm_control_panel.27_fuller_ter", AlarmControlPanelState.ARMED_AWAY
    )
    await h.advance_to(_est(2026, 12, 26, 20, 58, 0))
    await h.set_state(
        "alarm_control_panel.27_fuller_ter", AlarmControlPanelState.DISARMED
    )
    await h.advance_to(_est(2026, 12, 26, 21, 0, 0))

    retry_notes: list[str] = []
    h.ai_handler = lambda t, c, r: (
        retry_notes.append(r)
        or {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Confirming arrival after disarm.",
                    "watch": {
                        "triggers": [
                            {
                                "certainty": "unoccupied",
                                "below": 50.0,
                                "for_minutes": 15.0,
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch unoccupied < 50 for 15m.",
                    },
                }
            }
        }
    )
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    assert retry_notes == [""]
    await h.teardown()


# ---------------------------------------------------------------------------
# S29: Startup Gate Edge Cases (Flap, Late Alarm, Hot-Reload, Multi-Space Batch)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s29_startup_gate_flap_late_alarm_hot_reload_and_multi_space_batching(
    hass: HomeAssistant, freezer: Any
) -> None:
    """(a) Online entity flapping unavailable->valid during startup wait does NOT stall 90s.
    (b) Late alarm entity booting after climate/sensors is awaited before activation.
    (c) Live hot-reload (CoreState.running) with 1 dead sensor does NOT deafen healthy spaces 90s.
    (d) Two spaces with simultaneously expired recheck_at coalesce into 1 AI call on startup.
    """
    h = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 0, 0))
    await h.setup()
    for sid in ("first_floor", "loft"):
        h.coordinator.watch_manager.install_watch(
            sid,
            {
                "triggers": [{"entity": "light.movie_light", "state": "on"}],
                "recheck_at": "2026-12-26T20:30:00-05:00",
                "watching_summary": f"Expired recheck for {sid}.",
            },
        )
    await hass.async_block_till_done()

    h.ai_handler = lambda t, c, r: {
        "spaces": {
            sid: {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Batched post-restart.",
                "watch": {
                    "triggers": [{"entity": "light.movie_light", "state": "on"}],
                    "recheck_at": None,
                    "watching_summary": "Done.",
                },
            }
            for sid in c["spaces"]
        }
    }

    assert h.entry is not None
    await h.advance_to(_est(2026, 12, 26, 20, 10, 0))
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()

    await h.advance_to(_est(2026, 12, 26, 20, 35, 0))
    hass.state = CoreState.starting
    await h.set_state("alarm_control_panel.27_fuller_ter", STATE_UNAVAILABLE)
    await h.set_state("media_player.shield", STATE_UNAVAILABLE)
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()

    hass.state = CoreState.running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    # (a) Online entity light.movie_light flaps unavailable before shield recovers
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)
    await h.set_state("media_player.shield", MediaPlayerState.OFF)
    await h.advance_by(seconds=5)
    assert len(h.ai_calls) == 0

    # (b) light recovers, but alarm is STILL unavailable -> MUST still wait for alarm!
    await h.set_state("light.movie_light", STATE_OFF)
    await h.advance_by(seconds=15)
    assert len(h.ai_calls) == 0

    # Alarm comes online -> must activate after 10s settle (NOT stall 90s for flapped light!)
    await h.set_state(
        "alarm_control_panel.27_fuller_ter", AlarmControlPanelState.DISARMED
    )
    await h.advance_by(seconds=15)

    # (d) BOTH spaces' expired recheck_at watches MUST have coalesced into 1 single AI call!
    assert len(h.ai_calls) == 1
    assert set(h.ai_calls[0].context["spaces"].keys()) == {"first_floor", "loft"}

    # (c) Live hot-reload (CoreState.running) with 1 dead sensor must NOT defer healthy spaces 90s!
    await h.set_state("light.movie_light", STATE_UNAVAILABLE)
    await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(h.entry.entry_id)
    await hass.async_block_till_done()
    # Immediately trigger a healthy space watch (first_floor_heat_occupancy) -> must NOT stay deafened 90s!
    h.coordinator.watch_manager.install_watch(
        "first_floor",
        {
            "triggers": [
                {"entity": "binary_sensor.first_floor_heat_occupancy", "state": "off"}
            ],
            "recheck_at": None,
            "watching_summary": "Healthy space live watch.",
        },
    )
    await h.set_state("binary_sensor.first_floor_heat_occupancy", STATE_OFF)
    await h.advance_by(seconds=6)
    assert len(h.ai_calls) == 2

    # (e) MEDIUM-1: when unavailable light.movie_light recovers directly to ON after hot-reload
    # on Loft's persisted for_minutes=0 watch (`light.movie_light == on`), Loft MUST wake in ~5s!
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            sid: {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "Recovered light wake.",
                "watch": {
                    "triggers": [{"entity": "light.movie_light", "state": "off"}],
                    "recheck_at": None,
                    "watching_summary": "Watch light off.",
                },
            }
            for sid in c["spaces"]
        }
    }
    await h.set_state("light.movie_light", STATE_ON)
    await h.advance_by(seconds=6)
    assert any("loft" in call.context["spaces"] for call in h.ai_calls[2:])
    loft_after = h.coordinator.watch_manager.get_space_watch("loft")
    assert loft_after is not None and loft_after.watching_summary == "Watch light off."
    await h.teardown()


# ---------------------------------------------------------------------------
# S30: DST Fall-Back & Spring-Forward UTC Math for recently_ended_events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s30_dst_fallback_and_spring_forward_utc_recently_ended_events(
    hass: HomeAssistant, freezer: Any
) -> None:
    """All elapsed-time math for recently_ended_events MUST be strictly in UTC across DST."""
    fb_now = datetime(2026, 11, 1, 1, 15, 0, fold=1, tzinfo=EST)
    h = MovieNightHouseHarness(hass, freezer, start_at=fb_now)
    await h.setup()
    await h.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Too Old Before Fallback",
                "description": "Ended 90m ago.",
                "start": "2026-10-31T23:00:00-04:00",
                "end": "2026-11-01T00:45:00-04:00",
                "all_day": False,
                "spaces": {"loft": "Loft"},
            },
            {
                "action": "add",
                "summary": "Recent Across Fallback",
                "description": "Ended 30m ago.",
                "playbook": "Movie Night",
                "start": "2026-11-01T00:00:00-04:00",
                "end": "2026-11-01T01:45:00-04:00",
                "all_day": False,
                "spaces": {"loft": "Loft"},
            },
        ],
        now=fb_now,
    )
    h.ai_handler = lambda t, c, r: {
        "spaces": {
            "loft": {
                "schedule_updates": None,
                "comfort_boost": None,
                "intraday_explanation": "DST check.",
                "watch": {
                    "triggers": [{"entity": "light.movie_light", "state": "on"}],
                    "recheck_at": None,
                    "watching_summary": "Quiet.",
                },
            }
        }
    }
    await h.coordinator.async_run_manual_intraday(space_id="loft")
    ended_fb = [
        ev["summary"]
        for ev in (h.ai_calls[-1].context.get("recently_ended_events") or [])
    ]
    assert "Recent Across Fallback" in ended_fb
    assert "Too Old Before Fallback" not in ended_fb
    await h.teardown()

    sf_now = datetime(2026, 3, 8, 3, 15, 0, tzinfo=EST)
    h2 = MovieNightHouseHarness(hass, freezer, start_at=sf_now)
    await h2.setup()
    await h2.coordinator.calendar_store.async_apply_actions(
        [
            {
                "action": "add",
                "summary": "Recent Across Spring Forward",
                "description": "Ended 30m ago.",
                "playbook": "Movie Night",
                "start": "2026-03-08T00:30:00-05:00",
                "end": "2026-03-08T01:45:00-05:00",
                "all_day": False,
                "spaces": {"loft": "Loft"},
            }
        ],
        now=sf_now,
    )
    h2.ai_handler = h.ai_handler
    await h2.coordinator.async_run_manual_intraday(space_id="loft")
    ended_sf = [
        ev["summary"]
        for ev in (h2.ai_calls[-1].context.get("recently_ended_events") or [])
    ]
    assert "Recent Across Spring Forward" in ended_sf
    await h2.teardown()


# ---------------------------------------------------------------------------
# S31: Queued Cooldown Deferral, Nightly Hint Wording & Weather Recovery Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s31_queued_cooldown_deferral_nightly_hint_and_weather_recovery_guard(
    hass: HomeAssistant, freezer: Any
) -> None:
    """(a) A non-arrival watch trigger queued behind an in-flight intraday hits cooldown
        and MUST schedule a deferred recheck (firing after cooldown) rather than dropping.
    (b) Nightly remediation error for already-satisfied trigger must NOT mention `schedule_updates`.
    (c) async_replan_and_reconcile(weather_recovered=False) must NOT disarm weather recovery
        if the nightly plan exits early while weather is degraded.
    """
    h2 = MovieNightHouseHarness(hass, freezer, start_at=_est(2026, 12, 26, 20, 0, 0))
    await h2.setup()
    await h2.set_state("light.movie_light", STATE_ON)
    h2.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [{"entity": "light.movie_light", "state": "off"}],
            "recheck_at": None,
            "watching_summary": "Watch light off.",
        },
    )
    f_start = asyncio.Event()
    f_rel = asyncio.Event()
    runs: list[str] = []

    async def _async_ai2(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        runs.append(ctx["trigger_event"]["type"])
        if len(runs) == 1:
            f_start.set()
            await f_rel.wait()
            return {
                "spaces": {
                    "loft": {
                        "schedule_updates": None,
                        "comfort_boost": None,
                        "intraday_explanation": "Run 1.",
                        "watch": {
                            "triggers": [
                                {
                                    "entity": "binary_sensor.loft_heat_occupancy",
                                    "state": "on",
                                }
                            ],
                            "recheck_at": None,
                            "watching_summary": "Run 1 watch.",
                        },
                    }
                }
            }
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Run 2.",
                    "watch": {
                        "triggers": [{"entity": "light.movie_light", "state": "on"}],
                        "recheck_at": None,
                        "watching_summary": "Run 2 watch.",
                    },
                }
            }
        }

    h2.async_ai_hook = _async_ai2
    t_a = hass.async_create_task(
        h2.coordinator.async_run_manual_intraday(space_id="loft")
    )
    await asyncio.wait_for(f_start.wait(), timeout=2.0)

    # Light turns off while Run 1 holds _planning_lock -> queues watch_triggered Run 2
    hass.states.async_set("light.movie_light", STATE_OFF)
    h2.now = h2.now + timedelta(seconds=6)
    freezer.move_to(h2.now)
    async_fire_time_changed(hass, h2.now)
    for _ in range(5):
        await asyncio.sleep(0)

    f_rel.set()
    await t_a
    await hass.async_block_till_done()
    assert len(runs) == 1

    # Advance past 5m cooldown -> queued watch_triggered Run 2 MUST have been deferred and run!
    await h2.advance_by(minutes=5, seconds=5)
    assert len(runs) == 2
    assert runs[1] == "watch_triggered"

    # (a2) MEDIUM-2: If light reverts back ON during the 5m deferred cooldown window, stale
    # "light.movie_light == off" deferred dispatch MUST NOT blindly fire!
    await h2.advance_by(minutes=6)
    await h2.set_state("light.movie_light", STATE_ON)
    h2.coordinator.watch_manager.install_watch(
        "loft",
        {
            "triggers": [{"entity": "light.movie_light", "state": "off"}],
            "recheck_at": None,
            "watching_summary": "Watch light off again.",
        },
    )
    f_start2 = asyncio.Event()
    f_rel2 = asyncio.Event()
    runs_revert: list[str] = []

    async def _async_ai_revert(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        runs_revert.append(ctx["trigger_event"]["type"])
        if len(runs_revert) == 1:
            f_start2.set()
            await f_rel2.wait()
        return {
            "spaces": {
                "loft": {
                    "schedule_updates": None,
                    "comfort_boost": None,
                    "intraday_explanation": "Revert test.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "binary_sensor.loft_heat_occupancy",
                                "state": "on",
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch occ.",
                    },
                }
            }
        }

    h2.async_ai_hook = _async_ai_revert
    t_b = hass.async_create_task(
        h2.coordinator.async_run_manual_intraday(space_id="loft")
    )
    await asyncio.wait_for(f_start2.wait(), timeout=2.0)
    hass.states.async_set("light.movie_light", STATE_OFF)
    h2.now = h2.now + timedelta(seconds=6)
    freezer.move_to(h2.now)
    async_fire_time_changed(hass, h2.now)
    for _ in range(5):
        await asyncio.sleep(0)
    f_rel2.set()
    await t_b
    await hass.async_block_till_done()
    assert len(runs_revert) == 1
    # Revert light back ON during cooldown -> stale "off" trigger must NOT fire at +5m!
    await h2.set_state("light.movie_light", STATE_ON)
    await h2.advance_by(minutes=5, seconds=5)
    assert len(runs_revert) == 1

    # (b) Nightly remediation wording must NOT mention `schedule_updates`
    await h2.set_state("light.movie_light", STATE_OFF)
    nightly_retries: list[str] = []

    async def _async_ai_nightly(
        task: str, ctx: dict[str, Any], retry_note: str
    ) -> dict[str, Any]:
        nightly_retries.append(retry_note)
        return {
            "spaces": {
                "first_floor": _ff_quiet_nightly("21:00:00"),
                "loft": {
                    "tonight_remaining": [_block("21:00:00", "24:00:00", 56.0, 80.0)],
                    "tomorrow": [_block("00:00:00", "24:00:00", 56.0, 80.0)],
                    "daily_plan_summary": "Nightly.",
                    "watch": {
                        "triggers": [
                            {
                                "entity": "light.movie_light",
                                "state": "on" if retry_note else "off",
                            }
                        ],
                        "recheck_at": None,
                        "watching_summary": "Watch.",
                    },
                },
            }
        }

    h2.async_ai_hook = _async_ai_nightly
    await h2.advance_to(_est(2026, 12, 26, 21, 0, 0))
    assert len(nightly_retries) == 2
    assert "schedule_updates" not in nightly_retries[1]

    # (c) async_replan_and_reconcile(weather_recovered=False) must NOT disarm weather recovery
    h2.coordinator._weather_degraded = True
    h2.coordinator._arm_weather_recovery_listener()
    assert h2.coordinator._weather_runtime.recovery_unsub is not None
    orig_spaces = h2.coordinator.config[CONF_SPACES]
    h2.coordinator.config[CONF_SPACES] = []
    await h2.coordinator.async_replan_and_reconcile(
        trigger_event={"type": "calendar_event", "summary": "Test"},
        weather_recovered=False,
    )
    h2.coordinator.config[CONF_SPACES] = orig_spaces
    assert h2.coordinator._weather_runtime.recovery_unsub is not None
    await h2.teardown()
