"""Deterministic multi-sensor occupancy state machine for HVAC Butler.

Synthesizes raw hardware sensor behavior (slow-clearing occupancy sensors like
Ecobee, bare-metal PIR motion sensors without smoothing, passive mmWave
presence sensors, and supplemental activity entities like lights/switches) into
a uniform 4-state occupancy signal per space:

    unoccupied -> suspected_occupied -> occupied -> suspected_unoccupied -> unoccupied

Policy decisions about what each state means for HVAC control belong strictly
to the AI agent (or deterministic heuristic fallback), balanced against alarm
state, standing rules, calendar notes, and `default_mode`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_call_later

from .const import (
    ACTIVE_PRESENCE_STATES,
    INVALID_ENTITY_STATES,
    MODE_OCCUPIED,
    PRESENCE_OFF_DEBOUNCE_MINUTES,
    PRESENCE_ON_DEBOUNCE_MINUTES,
)

_SUPPLEMENTAL_DOMAINS = frozenset({"light", "switch", "media_player"})


class OccupancyState(StrEnum):
    """Canonical 4-state occupancy signal delivered to the policy layer."""

    UNOCCUPIED = "unoccupied"
    SUSPECTED_OCCUPIED = "suspected_occupied"
    OCCUPIED = "occupied"
    SUSPECTED_UNOCCUPIED = "suspected_unoccupied"


class SensorProfileKind(StrEnum):
    """Hardware sensor archetypes with distinct timing and evidence semantics."""

    OCCUPANCY_SLOW = "occupancy_slow"
    MOTION_PIR = "motion_pir"
    PRESENCE_MMWAVE = "presence_mmwave"
    SUPPLEMENTAL = "supplemental"


@dataclass(frozen=True, slots=True)
class SensorProfile:
    """Timing and evidence contract for a sensor archetype."""

    kind: SensorProfileKind
    on_debounce_min: int
    continued_occupied_min: int
    suspected_unoccupied_min: int
    continued_unoccupied_min: int
    smoothing_gap_min: int = 0
    can_indicate_presence: bool = True
    can_prove_vacancy: bool = True


SENSOR_PROFILES: dict[SensorProfileKind, SensorProfile] = {
    # Slow-clearing occupancy sensors (e.g., Ecobee remote sensors with ~30-40m hold)
    SensorProfileKind.OCCUPANCY_SLOW: SensorProfile(
        kind=SensorProfileKind.OCCUPANCY_SLOW,
        on_debounce_min=PRESENCE_ON_DEBOUNCE_MINUTES,
        continued_occupied_min=45,
        suspected_unoccupied_min=5,
        continued_unoccupied_min=PRESENCE_OFF_DEBOUNCE_MINUTES,
        smoothing_gap_min=0,
        can_indicate_presence=True,
        can_prove_vacancy=True,
    ),
    # Bare-metal PIR motion sensors (instant on, fast off, no internal smoothing)
    SensorProfileKind.MOTION_PIR: SensorProfile(
        kind=SensorProfileKind.MOTION_PIR,
        on_debounce_min=PRESENCE_ON_DEBOUNCE_MINUTES,
        continued_occupied_min=15,
        suspected_unoccupied_min=PRESENCE_OFF_DEBOUNCE_MINUTES,
        continued_unoccupied_min=30,
        smoothing_gap_min=3,
        can_indicate_presence=True,
        can_prove_vacancy=True,
    ),
    # High-resolution passive mmWave presence sensors (detects still humans, pet-sensitive)
    SensorProfileKind.PRESENCE_MMWAVE: SensorProfile(
        kind=SensorProfileKind.PRESENCE_MMWAVE,
        on_debounce_min=PRESENCE_ON_DEBOUNCE_MINUTES,
        continued_occupied_min=15,
        suspected_unoccupied_min=5,
        continued_unoccupied_min=PRESENCE_OFF_DEBOUNCE_MINUTES,
        smoothing_gap_min=1,
        can_indicate_presence=True,
        can_prove_vacancy=True,
    ),
    # Identified activity entities (lights, switches, TV power): active presence signal,
    # never proves vacancy (daytime use or uncontrolled lamps)
    SensorProfileKind.SUPPLEMENTAL: SensorProfile(
        kind=SensorProfileKind.SUPPLEMENTAL,
        on_debounce_min=1,
        continued_occupied_min=10,
        suspected_unoccupied_min=0,
        continued_unoccupied_min=0,
        smoothing_gap_min=0,
        can_indicate_presence=True,
        can_prove_vacancy=False,
    ),
}


def classify_sensor(
    entity_id: str,
    state: State | None,
    override: str | None = None,
) -> SensorProfile:
    """Classify a Home Assistant entity into a deterministic SensorProfile."""
    if override:
        try:
            return SENSOR_PROFILES[SensorProfileKind(override)]
        except ValueError:
            pass

    domain = entity_id.split(".", 1)[0].lower() if "." in entity_id else ""
    if domain in _SUPPLEMENTAL_DOMAINS:
        return SENSOR_PROFILES[SensorProfileKind.SUPPLEMENTAL]

    dev_class = (
        str(state.attributes.get("device_class") or "").lower()
        if state is not None
        else ""
    )
    if dev_class == BinarySensorDeviceClass.MOTION:
        return SENSOR_PROFILES[SensorProfileKind.MOTION_PIR]

    # Conservative default for 'occupancy', 'presence', or unspecified binary_sensors:
    # avoids false-escalating slow-clearing sensors like Ecobee.
    return SENSOR_PROFILES[SensorProfileKind.OCCUPANCY_SLOW]


def _is_entity_active(state: State | None) -> bool:
    """Return True if an entity state represents active presence/activity."""
    if state is None:
        return False
    return str(state.state).lower() in ACTIVE_PRESENCE_STATES


@dataclass(slots=True)
class SpacePresenceConfig:
    """Per-space configuration registered with OccupancyTracker."""

    space_id: str
    sensors: list[str]
    default_mode: str = MODE_OCCUPIED
    has_unoccupied_schedule: bool = False
    sensor_overrides: dict[str, str] = field(default_factory=dict)

    @property
    def two_stage_arrival(self) -> bool:
        """Return True if arrival uses 2-stage (suspected_occupied -> occupied) escalation."""
        return self.has_unoccupied_schedule and self.default_mode != MODE_OCCUPIED


@dataclass(slots=True)
class OccupancyTransition:
    """Structured occupancy transition emitted by OccupancyTracker."""

    space_id: str
    previous_state: OccupancyState
    state: OccupancyState
    for_minutes: int
    trigger_sensor: str
    sensor_profile: SensorProfileKind
    two_stage_arrival: bool
    has_unoccupied_schedule: bool
    default_mode: str


@dataclass(slots=True)
class _SpaceRuntime:
    """Mutable runtime state for a single space inside OccupancyTracker."""

    config: SpacePresenceConfig
    state: OccupancyState = OccupancyState.UNOCCUPIED
    was_confirmed_occupied: bool = False
    occupied_since: datetime | None = None
    vacant_since: datetime | None = None
    sensor_episode_since: dict[str, datetime] = field(default_factory=dict)
    sensor_last_off: dict[str, datetime] = field(default_factory=dict)
    last_trigger_sensor: str = ""
    last_trigger_profile: SensorProfileKind = SensorProfileKind.OCCUPANCY_SLOW
    timer_cancel: Callable[[], None] | None = None
    pending_target: OccupancyState | None = None


class OccupancyTracker:
    """Deterministic per-space 4-state occupancy tracker."""

    def __init__(
        self,
        hass: HomeAssistant,
        on_transition: Callable[[OccupancyTransition], None],
    ) -> None:
        self._hass = hass
        self._on_transition = on_transition
        self._spaces: dict[str, _SpaceRuntime] = {}
        self._sensor_to_spaces: dict[str, list[str]] = {}

    def configure(self, space_configs: list[SpacePresenceConfig]) -> list[str]:
        """Configure tracked spaces and return the deduplicated list of entity IDs to watch."""
        self.clear()
        sensor_to_spaces: dict[str, list[str]] = {}
        for cfg in space_configs:
            clean_sensors = [str(s).strip() for s in cfg.sensors if str(s).strip()]
            if not clean_sensors:
                continue
            normalized_cfg = SpacePresenceConfig(
                space_id=cfg.space_id,
                sensors=clean_sensors,
                default_mode=cfg.default_mode,
                has_unoccupied_schedule=cfg.has_unoccupied_schedule,
                sensor_overrides=dict(cfg.sensor_overrides),
            )
            self._spaces[cfg.space_id] = _SpaceRuntime(config=normalized_cfg)
            for eid in clean_sensors:
                sensor_to_spaces.setdefault(eid, []).append(cfg.space_id)

        self._sensor_to_spaces = sensor_to_spaces
        self._seed_initial_states()
        return list(sensor_to_spaces.keys())

    def clear(self) -> None:
        """Cancel all pending timers and reset tracker state."""
        for rt in self._spaces.values():
            self._cancel_timer(rt)
        self._spaces.clear()
        self._sensor_to_spaces.clear()

    def get_sensors_for_space(self, space_id: str) -> list[str]:
        """Return configured sensor entity IDs for a space."""
        rt = self._spaces.get(space_id)
        return list(rt.config.sensors) if rt is not None else []

    def get_space_config(self, space_id: str) -> SpacePresenceConfig | None:
        """Return SpacePresenceConfig for a space, if tracked."""
        rt = self._spaces.get(space_id)
        return rt.config if rt is not None else None

    def get_occupancy_state(self, space_id: str) -> OccupancyState | None:
        """Return the current canonical OccupancyState for a space, or None if untracked."""
        rt = self._spaces.get(space_id)
        return rt.state if rt is not None else None

    def is_space_active(self, space_id: str) -> bool:
        """Return True if ANY configured sensor for the space is currently active."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return False
        return any(
            _is_entity_active(self._hass.states.get(eid)) for eid in rt.config.sensors
        )

    def get_space_sensor_states(self, space_id: str) -> dict[str, dict[str, Any]]:
        """Return rich live sensor metadata including detected profile and for_minutes."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return {}
        now_utc = datetime.now(UTC)
        result: dict[str, dict[str, Any]] = {}
        for sensor_eid in rt.config.sensors:
            st = self._hass.states.get(sensor_eid)
            profile = classify_sensor(
                sensor_eid, st, rt.config.sensor_overrides.get(sensor_eid)
            )
            if st is None:
                result[sensor_eid] = {
                    "state": STATE_UNKNOWN,
                    "profile": profile.kind.value,
                }
                continue
            info: dict[str, Any] = {
                "state": str(st.state).lower(),
                "profile": profile.kind.value,
            }
            if st.last_changed is not None:
                delta_min = max(
                    0, int((now_utc - st.last_changed).total_seconds() // 60)
                )
                info["for_minutes"] = delta_min
            if friendly := st.attributes.get("friendly_name"):
                info["name"] = str(friendly)
            if dev_class := st.attributes.get("device_class"):
                info["device_class"] = str(dev_class)
            result[sensor_eid] = info
        return result

    def _profile_for(self, rt: _SpaceRuntime, entity_id: str) -> SensorProfile:
        st = self._hass.states.get(entity_id)
        return classify_sensor(entity_id, st, rt.config.sensor_overrides.get(entity_id))

    def _cancel_timer(self, rt: _SpaceRuntime) -> None:
        if rt.timer_cancel is not None:
            rt.timer_cancel()
            rt.timer_cancel = None
        rt.pending_target = None

    def _seed_initial_states(self) -> None:
        """Seed each space's initial OccupancyState from live HA sensor states on setup."""
        now_utc = datetime.now(UTC)
        for rt in self._spaces.values():
            active_eids: list[tuple[str, SensorProfile, datetime]] = []
            for eid in rt.config.sensors:
                st = self._hass.states.get(eid)
                if not _is_entity_active(st):
                    continue
                profile = classify_sensor(eid, st, rt.config.sensor_overrides.get(eid))
                if not profile.can_indicate_presence:
                    continue
                since = (
                    st.last_changed
                    if st is not None and st.last_changed is not None
                    else now_utc
                )
                active_eids.append((eid, profile, since))

            if not active_eids:
                rt.state = OccupancyState.UNOCCUPIED
                continue

            earliest_since = min(since for _, _, since in active_eids)
            rt.occupied_since = earliest_since
            for eid, _profile, since in active_eids:
                rt.sensor_episode_since[eid] = since
            rt.last_trigger_sensor = active_eids[0][0]
            rt.last_trigger_profile = active_eids[0][1].kind

            already_continued = any(
                (now_utc - since).total_seconds() >= profile.continued_occupied_min * 60
                for _, profile, since in active_eids
            )
            if already_continued:
                rt.state = OccupancyState.OCCUPIED
                rt.was_confirmed_occupied = True
            else:
                rt.state = OccupancyState.SUSPECTED_OCCUPIED
                rt.was_confirmed_occupied = False
                self._schedule_continued_occupied(rt, now_utc)

    def _get_active_presence_sensors(
        self, rt: _SpaceRuntime, now_utc: datetime
    ) -> list[tuple[str, SensorProfile]]:
        """Return sensors currently active (or within their PIR smoothing gap)."""
        active: list[tuple[str, SensorProfile]] = []
        for eid in rt.config.sensors:
            st = self._hass.states.get(eid)
            profile = classify_sensor(eid, st, rt.config.sensor_overrides.get(eid))
            if not profile.can_indicate_presence:
                continue
            if _is_entity_active(st) or (
                profile.smoothing_gap_min > 0
                and rt.state
                in (OccupancyState.SUSPECTED_OCCUPIED, OccupancyState.OCCUPIED)
                and eid in rt.sensor_last_off
                and (now_utc - rt.sensor_last_off[eid]).total_seconds()
                < profile.smoothing_gap_min * 60
            ):
                active.append((eid, profile))
        return active

    def _all_vacancy_sensors_off(self, rt: _SpaceRuntime) -> bool:
        """Return True if all sensors that can prove vacancy are off and no supplemental sensor is on."""
        vacancy_capable = [
            eid
            for eid in rt.config.sensors
            if self._profile_for(rt, eid).can_prove_vacancy
        ]
        if not vacancy_capable:
            # Spaces with ONLY supplemental sensors cannot prove vacancy
            return False
        for eid in rt.config.sensors:
            if _is_entity_active(self._hass.states.get(eid)):
                return False
        return True

    def _vacancy_thresholds(self, rt: _SpaceRuntime) -> tuple[int, int]:
        """Return (suspected_unoccupied_min, continued_unoccupied_min) for a space."""
        profiles = [
            self._profile_for(rt, eid)
            for eid in rt.config.sensors
            if self._profile_for(rt, eid).can_prove_vacancy
        ]
        if not profiles:
            return (PRESENCE_OFF_DEBOUNCE_MINUTES, PRESENCE_OFF_DEBOUNCE_MINUTES * 2)
        suspected_min = max(p.suspected_unoccupied_min for p in profiles)
        continued_min = max(p.continued_unoccupied_min for p in profiles)
        continued_min = max(continued_min, suspected_min)
        return suspected_min, continued_min

    @callback
    def handle_state_change(self, event: Event) -> None:
        """Handle a Home Assistant state_changed event for a watched sensor."""
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not entity_id or old_state is None or new_state is None:
            return

        new_val = str(new_state.state).lower()
        old_val = str(old_state.state).lower()
        if old_val in INVALID_ENTITY_STATES or new_val == old_val:
            return

        became_active = _is_entity_active(new_state)
        was_active = _is_entity_active(old_state)
        if became_active == was_active:
            return

        now_utc = datetime.now(UTC)
        for space_id in self._sensor_to_spaces.get(entity_id, []):
            rt = self._spaces.get(space_id)
            if rt is None:
                continue
            profile = self._profile_for(rt, entity_id)
            if became_active:
                rt.sensor_last_off.pop(entity_id, None)
                rt.sensor_episode_since.setdefault(entity_id, now_utc)
                self._handle_sensor_active(rt, entity_id, profile, now_utc)
            else:
                rt.sensor_last_off[entity_id] = now_utc
                self._handle_sensor_inactive(rt, entity_id, profile, now_utc)

    def _handle_sensor_active(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        now_utc: datetime,
    ) -> None:
        if not profile.can_indicate_presence:
            return

        rt.vacant_since = None
        rt.last_trigger_sensor = entity_id
        rt.last_trigger_profile = profile.kind

        if rt.state == OccupancyState.OCCUPIED:
            # Already confirmed occupied; nothing pending
            self._cancel_timer(rt)
            return

        if rt.state == OccupancyState.SUSPECTED_OCCUPIED:
            # Presence continues or a faster sensor joined; recalculate continued timer
            self._schedule_continued_occupied(rt, now_utc)
            return

        if rt.state == OccupancyState.SUSPECTED_UNOCCUPIED:
            target = (
                OccupancyState.OCCUPIED
                if rt.was_confirmed_occupied
                else OccupancyState.SUSPECTED_OCCUPIED
            )
            if rt.pending_target == target:
                return
            self._cancel_timer(rt)
            self._schedule_on_debounce(rt, entity_id, profile, target, now_utc)
            return

        # rt.state == OccupancyState.UNOCCUPIED
        if rt.pending_target == OccupancyState.SUSPECTED_OCCUPIED:
            return
        self._cancel_timer(rt)
        self._schedule_on_debounce(
            rt, entity_id, profile, OccupancyState.SUSPECTED_OCCUPIED, now_utc
        )

    def _handle_sensor_inactive(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        now_utc: datetime,
    ) -> None:
        # If any other sensor is still active, stay in presence mode
        if not self._all_vacancy_sensors_off(rt):
            if rt.state == OccupancyState.SUSPECTED_OCCUPIED:
                # Recompute continued timer in case the faster sensor just turned off
                self._schedule_continued_occupied(rt, now_utc)
            return

        if rt.state == OccupancyState.UNOCCUPIED:
            # Walk-through cleared before on_debounce completed -> cancel pending arrival
            self._cancel_timer(rt)
            rt.sensor_episode_since.clear()
            return

        if rt.state == OccupancyState.SUSPECTED_UNOCCUPIED:
            # Already counting down to UNOCCUPIED; if an arrival debounce was running, cancel it
            # and resume the UNOCCUPIED countdown
            if rt.pending_target != OccupancyState.UNOCCUPIED:
                self._cancel_timer(rt)
                self._schedule_continued_unoccupied(rt, entity_id, profile, now_utc)
            return

        # rt.state in (SUSPECTED_OCCUPIED, OCCUPIED): start suspected_unoccupied timer
        if rt.pending_target == OccupancyState.SUSPECTED_UNOCCUPIED:
            return
        self._cancel_timer(rt)
        rt.vacant_since = rt.vacant_since or now_utc
        rt.last_trigger_sensor = entity_id
        rt.last_trigger_profile = profile.kind
        suspected_min, _continued_min = self._vacancy_thresholds(rt)
        self._schedule_timer(
            rt,
            delay_seconds=suspected_min * 60,
            target=OccupancyState.SUSPECTED_UNOCCUPIED,
            action=lambda _now,
            _rt=rt,
            _eid=entity_id,
            _prof=profile,
            _mins=suspected_min: (
                self._on_suspected_unoccupied_timer(_rt, _eid, _prof, _mins)
            ),
        )

    def _schedule_timer(
        self,
        rt: _SpaceRuntime,
        *,
        delay_seconds: float,
        target: OccupancyState,
        action: Callable[[datetime], None],
    ) -> None:
        self._cancel_timer(rt)
        rt.pending_target = target
        rt.timer_cancel = async_call_later(
            self._hass, max(0.0, delay_seconds), callback(action)
        )

    def _schedule_on_debounce(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        target: OccupancyState,
        now_utc: datetime,
    ) -> None:
        delay_min = profile.on_debounce_min
        self._schedule_timer(
            rt,
            delay_seconds=delay_min * 60,
            target=target,
            action=lambda _now,
            _rt=rt,
            _eid=entity_id,
            _prof=profile,
            _tgt=target,
            _mins=delay_min: (
                self._on_arrival_debounced(_rt, _eid, _prof, _tgt, _mins)
            ),
        )

    def _schedule_continued_occupied(
        self, rt: _SpaceRuntime, now_utc: datetime
    ) -> None:
        """Schedule the earliest suspected_occupied -> occupied promotion across active sensors."""
        active = self._get_active_presence_sensors(rt, now_utc)
        if not active:
            return

        best_delay: float | None = None
        best_sensor = rt.last_trigger_sensor or active[0][0]
        best_profile = rt.last_trigger_profile
        for eid, profile in active:
            since = rt.sensor_episode_since.get(eid) or rt.occupied_since or now_utc
            target_dt = since + timedelta(minutes=profile.continued_occupied_min)
            remaining = max(0.0, (target_dt - now_utc).total_seconds())
            if best_delay is None or remaining < best_delay:
                best_delay = remaining
                best_sensor = eid
                best_profile = profile.kind

        assert best_delay is not None
        self._schedule_timer(
            rt,
            delay_seconds=best_delay,
            target=OccupancyState.OCCUPIED,
            action=lambda _now, _rt=rt, _eid=best_sensor, _pk=best_profile: (
                self._on_continued_occupied_timer(_rt, _eid, _pk)
            ),
        )

    def _schedule_continued_unoccupied(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        now_utc: datetime,
    ) -> None:
        suspected_min, continued_min = self._vacancy_thresholds(rt)
        vacant_since = rt.vacant_since or now_utc
        target_dt = vacant_since + timedelta(minutes=continued_min)
        remaining = max(0.0, (target_dt - now_utc).total_seconds())
        if remaining <= 0 and continued_min > suspected_min:
            remaining = (continued_min - suspected_min) * 60
        self._schedule_timer(
            rt,
            delay_seconds=remaining,
            target=OccupancyState.UNOCCUPIED,
            action=lambda _now,
            _rt=rt,
            _eid=entity_id,
            _prof=profile,
            _mins=continued_min: (
                self._on_continued_unoccupied_timer(_rt, _eid, _prof, _mins)
            ),
        )

    @callback
    def _on_arrival_debounced(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        target: OccupancyState,
        delay_min: int,
    ) -> None:
        rt.timer_cancel = None
        rt.pending_target = None
        now_utc = datetime.now(UTC)

        # Re-verify presence is still active
        if not self.is_space_active(rt.config.space_id):
            return

        prev = rt.state
        rt.state = target
        rt.vacant_since = None
        if rt.occupied_since is None:
            rt.occupied_since = now_utc - timedelta(minutes=delay_min)
        if target == OccupancyState.OCCUPIED:
            rt.was_confirmed_occupied = True

        for_minutes = max(
            delay_min,
            int((now_utc - rt.occupied_since).total_seconds() // 60),
        )
        self._emit(rt, prev, target, for_minutes, entity_id, profile.kind)

        if target == OccupancyState.SUSPECTED_OCCUPIED:
            self._schedule_continued_occupied(rt, now_utc)

    @callback
    def _on_continued_occupied_timer(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile_kind: SensorProfileKind,
    ) -> None:
        rt.timer_cancel = None
        rt.pending_target = None
        now_utc = datetime.now(UTC)

        if rt.state != OccupancyState.SUSPECTED_OCCUPIED:
            return
        if not self._get_active_presence_sensors(rt, now_utc):
            return

        prev = rt.state
        rt.state = OccupancyState.OCCUPIED
        rt.was_confirmed_occupied = True
        since = rt.occupied_since or now_utc
        for_minutes = max(1, int((now_utc - since).total_seconds() // 60))
        self._emit(
            rt, prev, OccupancyState.OCCUPIED, for_minutes, entity_id, profile_kind
        )

    @callback
    def _on_suspected_unoccupied_timer(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        suspected_min: int,
    ) -> None:
        rt.timer_cancel = None
        rt.pending_target = None
        now_utc = datetime.now(UTC)

        if not self._all_vacancy_sensors_off(rt):
            return

        prev = rt.state
        rt.state = OccupancyState.SUSPECTED_UNOCCUPIED
        vacant_since = rt.vacant_since or (now_utc - timedelta(minutes=suspected_min))
        for_minutes = max(
            suspected_min,
            int((now_utc - vacant_since).total_seconds() // 60),
        )
        self._emit(
            rt,
            prev,
            OccupancyState.SUSPECTED_UNOCCUPIED,
            for_minutes,
            entity_id,
            profile.kind,
        )
        self._schedule_continued_unoccupied(rt, entity_id, profile, now_utc)

    @callback
    def _on_continued_unoccupied_timer(
        self,
        rt: _SpaceRuntime,
        entity_id: str,
        profile: SensorProfile,
        continued_min: int,
    ) -> None:
        rt.timer_cancel = None
        rt.pending_target = None
        now_utc = datetime.now(UTC)

        if not self._all_vacancy_sensors_off(rt):
            return

        prev = rt.state
        rt.state = OccupancyState.UNOCCUPIED
        rt.was_confirmed_occupied = False
        rt.occupied_since = None
        rt.sensor_episode_since.clear()
        vacant_since = rt.vacant_since or (now_utc - timedelta(minutes=continued_min))
        for_minutes = max(
            continued_min,
            int((now_utc - vacant_since).total_seconds() // 60),
        )
        self._emit(
            rt,
            prev,
            OccupancyState.UNOCCUPIED,
            for_minutes,
            entity_id,
            profile.kind,
        )

    def _emit(
        self,
        rt: _SpaceRuntime,
        previous_state: OccupancyState,
        new_state: OccupancyState,
        for_minutes: int,
        trigger_sensor: str,
        sensor_profile: SensorProfileKind,
    ) -> None:
        self._on_transition(
            OccupancyTransition(
                space_id=rt.config.space_id,
                previous_state=previous_state,
                state=new_state,
                for_minutes=for_minutes,
                trigger_sensor=trigger_sensor,
                sensor_profile=sensor_profile,
                two_stage_arrival=rt.config.two_stage_arrival,
                has_unoccupied_schedule=rt.config.has_unoccupied_schedule,
                default_mode=rt.config.default_mode,
            )
        )
