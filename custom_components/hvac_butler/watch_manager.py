"""Home Assistant runtime watch manager and signal hygiene layer for HVAC Butler.

Why this exists & what it is used for:
HVAC Butler's AI makes all occupancy and comfort policy decisions, but waking
the AI on every raw sensor flicker, multi-bulb scene burst, or brief Wi-Fi
dropout wastes tokens, adds latency, and causes noisy schedule churn.
`WatchManager` lets the AI hand back a short-lived per-space "wake me if..."
delegation ("watch") so deterministic HA listeners keep quiet periods silent
and only wake the coordinator when a genuinely meaningful state, area, numeric,
or certainty condition trips (or a safety lease expires).

It bridges Home Assistant's live state machine and Area/Device/Entity registries
into the pure-Python `watch_engine.py` core while handling runtime hygiene:
- 1-hour `unavailable` grace window (holds last valid state; always re-evaluates on recovery)
- Rolling 60-minute recent transition history per watched entity
- 5-second burst coalescing for multi-bulb / multi-sensor scenes
- Dynamic entity subscriptions plus on-demand HA Area resolution (only while an AreaTrigger is active)
- Numeric & certainty threshold side-tracking with hysteresis
- Already-satisfied trigger suppression on watch install (prevents wake loops)
- Exact single-timer `async_track_point_in_time` scheduling per space (zero polling)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
)

from .butler_llm_api import (
    area_exists,
    entity_exists,
    get_entity_area_id,
    resolve_area_entity_ids,
)
from .const import (
    AI_FAILED_RETRY_LEASE,
    DEFAULT_WATCH_TTL,
    DOMAIN,
    INVALID_ENTITY_STATES,
    MAX_RECENT_TRANSITIONS,
    MIN_WATCH_RECHECK,
    MODE_OCCUPIED,
    RECENT_TRANSITIONS_WINDOW,
    REGISTRY_REFRESH_DEBOUNCE,
    STATE_CHANGE_COALESCE_PERIOD,
    UNAVAILABLE_GRACE_PERIOD,
    CertaintyAxis,
    SensorProfileKind,
    TriggerType,
    WatchWakeReason,
)
from .store_utils import JsonStoreBase
from .watch_engine import (
    AllOfTrigger,
    AreaSnapshot,
    CertaintyTrigger,
    EntitySnapshot,
    EntityTransition,
    EntityTrigger,
    NumericTrigger,
    SpaceCertainty,
    SpaceWatch,
    ThresholdSideTracker,
    WatchEvaluationContext,
    WatchParseResult,
    WatchTrigger,
    build_default_watch,
    classify_entity_archetype,
    compute_space_certainty,
    deserialize_persisted_watch,
    estimate_certainty_entered_utc,
    estimate_numeric_entered_utc,
    evaluate_watch,
    parse_space_watch,
)

_LOGGER = logging.getLogger(__name__)

WATCH_STORAGE_VERSION = 1
WATCH_STORAGE_KEY = f"{DOMAIN}.watches"


class WatchStore(JsonStoreBase):
    """HA Store-backed persistence for active per-space ephemeral watches."""

    _store_log_name = "HVAC Butler watches"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass, WATCH_STORAGE_VERSION, WATCH_STORAGE_KEY)
        self._watches: dict[str, dict[str, Any]] = {}

    def _load_from_data(self, data: dict[str, Any] | None) -> None:
        raw_map = data.get("watches") if isinstance(data, dict) else None
        if isinstance(raw_map, dict):
            self._watches = {
                str(sid): dict(w)
                for sid, w in raw_map.items()
                if isinstance(sid, str) and isinstance(w, dict)
            }
        else:
            self._watches = {}

    def _dump_to_data(self) -> dict[str, Any]:
        return {"watches": {sid: dict(w) for sid, w in self._watches.items()}}

    def get_persisted_watches(self) -> dict[str, dict[str, Any]]:
        """Return shallow copy of stored raw watch dicts keyed by space_id."""
        return {sid: dict(w) for sid, w in self._watches.items()}

    def stage_watch(self, space_id: str, watch: SpaceWatch) -> None:
        """Update in-memory persisted watch immediately before async disk flush."""
        self._watches[space_id] = watch.to_dict()

    async def async_flush(self) -> None:
        """Persist all staged watches to HA storage safely under lock."""
        async with self._lock:
            self._loaded = True
            await self._async_save()

    async def async_prune_spaces(self, valid_space_ids: set[str]) -> None:
        """Remove persisted watches for spaces no longer configured."""
        async with self._lock:
            await self._async_ensure_loaded_locked()
            stale = [sid for sid in self._watches if sid not in valid_space_ids]
            if stale:
                for sid in stale:
                    del self._watches[sid]
                await self._async_save()


@dataclass(slots=True)
class SpaceWatchConfig:
    """Per-space configuration registered with WatchManager."""

    space_id: str
    sensors: list[str]
    default_mode: str = MODE_OCCUPIED
    has_unoccupied_schedule: bool = False
    sensor_overrides: dict[str, SensorProfileKind] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WatchWakeEvent:
    """Structured wake notification emitted by WatchManager to the coordinator."""

    space_id: str
    reason: WatchWakeReason
    matched_trigger: str | None
    watch: SpaceWatch
    certainty: SpaceCertainty
    event_seq: int | None = None

    def to_trigger_dict(self) -> dict[str, Any]:
        """Serialize as a standard `watch_triggered` trigger_event dict."""
        return {
            "type": TriggerType.WATCH_TRIGGERED.value,
            "space_id": self.space_id,
            "reason": self.reason.value,
            "matched_trigger": self.matched_trigger,
            "watching_summary": self.watch.watching_summary,
        }

    def to_recheck_entry(self) -> dict[str, Any]:
        """Serialize as a compact coalesced recheck item."""
        return {
            "space_id": self.space_id,
            "matched_trigger": self.matched_trigger,
            "watching_summary": self.watch.watching_summary,
        }


@dataclass(slots=True)
class _EntityHygiene:
    """Per-entity signal hygiene: 1h unavailable grace + rolling transition history."""

    last_valid_state: str | None = None
    last_valid_changed_utc: datetime | None = None
    unavailable_since_utc: datetime | None = None
    grace_expired: bool = False
    grace_cancel: Callable[[], None] | None = None
    transitions: deque[EntityTransition] = field(
        default_factory=lambda: deque(maxlen=MAX_RECENT_TRANSITIONS)
    )
    numeric_history: deque[EntityTransition] = field(
        default_factory=lambda: deque(maxlen=768)
    )


@dataclass(slots=True)
class _SpaceWatchRuntime:
    """Mutable runtime state for a single space inside WatchManager."""

    config: SpaceWatchConfig
    watch: SpaceWatch
    sensor_set: frozenset[str] = field(default_factory=frozenset)
    timer_cancel: Callable[[], None] | None = None
    timer_token: int = 0
    coalesce_cancel: Callable[[], None] | None = None
    previous_warnings: tuple[str, ...] = ()
    cached_area_snapshots: dict[str, AreaSnapshot] = field(default_factory=dict)
    used_persisted: bool = False
    next_boundary_utc: datetime | None = None
    last_state_change_seq: int | None = None


def _numeric_hysteresis(above: float | None, below: float | None) -> float:
    """Compute a small anti-chatter hysteresis band for a watched numeric threshold."""
    ref = above if above is not None else below
    if ref is None:
        return 0.0
    hyst = min(5.0, abs(float(ref)) * 0.05)
    if above is not None and below is not None and below > above:
        hyst = min(hyst, (below - above) * 0.25)
    return max(0.0, hyst)


def _parse_float(raw: str) -> float | None:
    try:
        val = float(raw.strip())
    except (ValueError, AttributeError):
        return None
    return val if math.isfinite(val) else None


def _state_last_changed_utc(st: State | None, fallback_utc: datetime) -> datetime:
    if st is not None and st.last_changed is not None:
        if st.last_changed.tzinfo is not None:
            return st.last_changed.astimezone(UTC)
        return st.last_changed.replace(tzinfo=UTC)
    return fallback_utc


class WatchManager:
    """HA-wired runtime manager for ephemeral space watches and signal hygiene."""

    def __init__(
        self,
        hass: HomeAssistant,
        on_wake: Callable[[WatchWakeEvent], None],
        *,
        get_alarm_state: Callable[[], str | None],
        get_alarm_last_changed: Callable[[], datetime | None] | None = None,
        on_watch_persisted: Callable[[str, SpaceWatch], None] | None = None,
        next_causal_seq: Callable[..., int] | None = None,
    ) -> None:
        self._hass = hass
        self._on_wake = on_wake
        self._get_alarm_state = get_alarm_state
        self._get_alarm_last_changed = get_alarm_last_changed
        self._on_watch_persisted = on_watch_persisted
        self._next_causal_seq = next_causal_seq

        self._spaces: dict[str, _SpaceWatchRuntime] = {}
        self._hygiene: dict[str, _EntityHygiene] = {}
        self._numeric_tracker = ThresholdSideTracker()
        self._certainty_tracker = ThresholdSideTracker()
        self._startup_deferred: bool = False

        self._watched_entities: frozenset[str] = frozenset()
        self._entity_to_spaces: dict[str, set[str]] = {}
        self._state_unsub: Callable[[], None] | None = None
        self._registry_unsubs: list[Callable[[], None]] = []
        self._registry_debounce_cancel: Callable[[], None] | None = None

    def configure(
        self,
        space_configs: list[SpaceWatchConfig],
        *,
        next_boundaries_by_space: Mapping[str, datetime | None] | None = None,
        persisted_watches: Mapping[str, Mapping[str, Any]] | None = None,
        defer_arming: bool = False,
    ) -> frozenset[str]:
        """Configure tracked spaces (restoring persisted watches when valid) and attach listeners."""
        self.clear()
        now_utc = datetime.now(UTC)
        boundaries = next_boundaries_by_space or {}
        stored = persisted_watches or {}
        self._startup_deferred = bool(defer_arming)

        for cfg in space_configs:
            clean_sensors = list(
                dict.fromkeys(
                    str(s).strip().lower() for s in cfg.sensors if str(s).strip()
                )
            )
            norm_cfg = SpaceWatchConfig(
                space_id=cfg.space_id,
                sensors=clean_sensors,
                default_mode=cfg.default_mode,
                has_unoccupied_schedule=cfg.has_unoccupied_schedule,
                sensor_overrides={
                    str(k).strip().lower(): v for k, v in cfg.sensor_overrides.items()
                },
            )
            for eid in clean_sensors:
                self._seed_entity_hygiene(eid, now_utc)
            seed_snapshots = {
                eid: self._build_entity_snapshot(
                    eid, now_utc, override=norm_cfg.sensor_overrides.get(eid)
                )
                for eid in clean_sensors
            }
            restored_watch: SpaceWatch | None = None
            if norm_cfg.space_id in stored:
                restored_watch = deserialize_persisted_watch(
                    stored[norm_cfg.space_id],
                    space_id=norm_cfg.space_id,
                    known_entities=None,
                    known_areas=None,
                )
            initial_watch = restored_watch or build_default_watch(
                space_id=norm_cfg.space_id,
                presence_sensors=clean_sensors,
                has_unoccupied_schedule=norm_cfg.has_unoccupied_schedule,
                now_utc=now_utc,
                entities=seed_snapshots,
                next_boundary_utc=boundaries.get(norm_cfg.space_id),
            )
            self._spaces[norm_cfg.space_id] = _SpaceWatchRuntime(
                config=norm_cfg,
                watch=initial_watch,
                sensor_set=frozenset(clean_sensors),
                used_persisted=restored_watch is not None,
                next_boundary_utc=boundaries.get(norm_cfg.space_id),
            )

        self._sync_subscriptions_and_trackers(now_utc)
        if not self._startup_deferred:
            for space_id in list(self._spaces):
                self._schedule_initial_timer(space_id, now_utc)
        return self._watched_entities

    def get_required_startup_entities(self) -> set[str]:
        """Return all configured sensor and active-watch trigger entity IDs across spaces."""
        required: set[str] = set()
        for rt in self._spaces.values():
            required.update(self._collect_space_subscribed_entities(rt))
        return required

    def activate_after_startup(self, *, now_utc: datetime | None = None) -> None:
        """Release startup deferral, rebuild cold-start defaults, re-sync trackers, and arm/evaluate."""
        now = now_utc or datetime.now(UTC)
        self._startup_deferred = False

        # 1. Rebuild cold-start (non-persisted) default watches against live online states
        for space_id, rt in self._spaces.items():
            if rt.watch.is_default and not rt.used_persisted:
                live_snaps = {
                    eid: self._build_entity_snapshot(
                        eid, now, override=rt.config.sensor_overrides.get(eid)
                    )
                    for eid in rt.config.sensors
                }
                rt.watch = build_default_watch(
                    space_id=space_id,
                    presence_sensors=rt.config.sensors,
                    has_unoccupied_schedule=rt.config.has_unoccupied_schedule,
                    now_utc=now,
                    entities=live_snaps,
                    next_boundary_utc=rt.next_boundary_utc,
                )

        # 2. Clear any offline-boot tracker entries so initial_entered_utc back-calculates cleanly
        self._numeric_tracker.clear()
        self._certainty_tracker.clear()
        self._sync_subscriptions_and_trackers(now)

        # 3. Pre-arm due explicit recheck_at spaces so sweep_due_rechecks() coalesces multi-space boots
        due_recheck_sids: set[str] = set()
        for space_id, rt in self._spaces.items():
            if (
                not rt.watch.is_default
                and not rt.watch.is_safety_ceiling
                and rt.watch.recheck_at_utc <= now
            ):
                due_recheck_sids.add(space_id)
                self._arm_point_in_time(rt, now + timedelta(seconds=1))

        # 4. Evaluate restored/expired watches and arm remaining timers
        for space_id in list(self._spaces):
            rt = self._spaces.get(space_id)
            if rt is None:
                continue
            if space_id in due_recheck_sids and rt.timer_cancel is None:
                # Already swept into an earlier sibling space's batched RECHECK_AT call
                continue
            if rt.watch.is_default and rt.watch.recheck_at_utc > now:
                self._schedule_initial_timer(space_id, now)
            else:
                self.evaluate_space(space_id, now_utc=now)

    def clear(self) -> None:
        """Cancel all listeners, timers, coalescers, and grace periods cleanly."""
        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        for unsub in self._registry_unsubs:
            unsub()
        self._registry_unsubs.clear()
        if self._registry_debounce_cancel is not None:
            self._registry_debounce_cancel()
            self._registry_debounce_cancel = None

        for rt in self._spaces.values():
            self._cancel_space_timers(rt)
        self._spaces.clear()

        for hyg in self._hygiene.values():
            if hyg.grace_cancel is not None:
                hyg.grace_cancel()
                hyg.grace_cancel = None
        self._hygiene.clear()
        self._numeric_tracker.clear()
        self._certainty_tracker.clear()
        self._watched_entities = frozenset()
        self._entity_to_spaces.clear()
        self._startup_deferred = False

    def refresh_area_watches(self) -> None:
        """Re-resolve HA Area members for active AreaTriggers and re-evaluate changed spaces."""
        now_utc = datetime.now(UTC)
        prev_by_space = {
            sid: self._entity_to_spaces_for_space(sid) for sid in self._spaces
        }
        prev_areas = {
            sid: dict(rt.cached_area_snapshots) for sid, rt in self._spaces.items()
        }
        self._sync_subscriptions_and_trackers(now_utc)
        for sid, rt in self._spaces.items():
            if self._entity_to_spaces_for_space(sid) != prev_by_space.get(
                sid
            ) or rt.cached_area_snapshots != prev_areas.get(sid):
                self._schedule_coalesced_eval(sid)

    def _entity_to_spaces_for_space(self, space_id: str) -> set[str]:
        return {
            eid for eid, spaces in self._entity_to_spaces.items() if space_id in spaces
        }

    # -----------------------------------------------------------------------
    # Public Observability & Context Helpers
    # -----------------------------------------------------------------------

    def get_space_watch(self, space_id: str) -> SpaceWatch | None:
        rt = self._spaces.get(space_id)
        return rt.watch if rt is not None else None

    def get_previous_watch_warnings(self, space_id: str) -> tuple[str, ...]:
        rt = self._spaces.get(space_id)
        return rt.previous_warnings if rt is not None else ()

    def is_known_entity(self, entity_id: str, *, space_id: str | None = None) -> bool:
        """O(1) check whether an entity is configured for the space or exists in HA."""
        eid = str(entity_id or "").strip().lower()
        if (
            space_id is not None
            and (rt := self._spaces.get(space_id)) is not None
            and eid in rt.sensor_set
        ):
            return True
        return entity_exists(self._hass, eid)

    def is_known_area(self, area_id: str) -> bool:
        """O(1) check whether an exact canonical HA area_id is registered."""
        return area_exists(self._hass, area_id)

    def get_space_certainty(
        self, space_id: str, *, now_utc: datetime | None = None
    ) -> SpaceCertainty:
        """Compute live dual-axis 0-100 certainty for a space."""
        now = now_utc or datetime.now(UTC)
        sensors = self._collect_certainty_snapshots(space_id, now)
        return compute_space_certainty(
            sensors, now, alarm_state=self._get_alarm_state()
        )

    def get_space_sensor_states(
        self,
        space_id: str,
        *,
        now_utc: datetime | None = None,
        compact: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Return live sensor metadata including archetype, for_minutes, and transitions.

        When `compact=True` (used by Nightly Planner), returns minimal `{state, for_minutes}`
        dicts since `occupancy_certainty` already summarizes the space's occupancy score.
        """
        rt = self._spaces.get(space_id)
        if rt is None:
            return {}
        now = now_utc or datetime.now(UTC)
        area_members: list[str] = []
        for area_trig in rt.watch.referenced_areas():
            area_members.extend(
                resolve_area_entity_ids(
                    self._hass,
                    area_trig.area_id,
                    domain=area_trig.domain,
                    exclude=area_trig.exclude,
                )
            )
        entity_ids = list(
            dict.fromkeys(
                [
                    *rt.config.sensors,
                    *sorted(rt.watch.referenced_entities()),
                    *area_members,
                ]
            )
        )
        result: dict[str, dict[str, Any]] = {}
        for eid in entity_ids:
            snap = self._build_entity_snapshot(
                eid, now, override=rt.config.sensor_overrides.get(eid)
            )
            info: dict[str, Any] = {
                "state": snap.state,
            }
            if snap.last_changed_utc is not None:
                delta_min = max(
                    0, int((now - snap.last_changed_utc).total_seconds() // 60)
                )
                info["for_minutes"] = delta_min
            if snap.is_stale_unavailable:
                info["unavailable_grace"] = True
            if compact:
                result[eid] = info
                continue
            profile = classify_entity_archetype(
                eid, snap.device_class, snap.profile_override
            )
            if profile is not None:
                info["profile"] = profile.value
            elif snap.device_class:
                info["device_class"] = snap.device_class
            if snap.friendly_name:
                info["name"] = snap.friendly_name
            if snap.area_id:
                info["area_id"] = snap.area_id
            if snap.recent_transitions and not (
                len(snap.recent_transitions) == 1
                and snap.recent_transitions[0].state == snap.state
            ):
                info["recent_transitions"] = [
                    {
                        "state": tr.state,
                        "minutes_ago": max(
                            0, int((now - tr.at_utc).total_seconds() // 60)
                        ),
                    }
                    for tr in snap.recent_transitions
                ]
            result[eid] = info
        return result

    def _is_numeric_only_for_space(
        self, rt: _SpaceWatchRuntime, entity_id: str
    ) -> bool:
        """Return True if `entity_id` is watched solely by NumericTrigger(s) for `rt`."""
        if entity_id in rt.config.sensors:
            return False
        num_ids = {t.entity_id for t in rt.watch.referenced_numeric_triggers()}
        if entity_id not in num_ids:
            return False
        for leaf in rt.watch.iter_leaves():
            if getattr(leaf, "entity_id", None) == entity_id and not isinstance(
                leaf, NumericTrigger
            ):
                return False
        return True

    def _is_numeric_only_globally(self, entity_id: str) -> bool:
        """Return True if every space watching `entity_id` watches it solely via NumericTrigger."""
        spaces = self._entity_to_spaces.get(entity_id)
        if not spaces:
            return False
        return all(
            (rt := self._spaces.get(sid)) is not None
            and self._is_numeric_only_for_space(rt, entity_id)
            for sid in spaces
        )

    def get_watched_state_signature(
        self, space_id: str, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        """Return a comparable signature of actively watched entities/areas for anti-spam gating.

        Scopes strictly to entities referenced by the active watch's triggers (plus
        configured space sensors only on default fallback watches) so unwatched room
        sensor flickers never break silent safety-lease renewal.
        """
        rt = self._spaces.get(space_id)
        if rt is None:
            return {}
        now = now_utc or datetime.now(UTC)
        self._refresh_trackers_for_space(space_id, now)
        watched_ids: set[str] = set(rt.watch.referenced_entities())
        for area_trig in rt.watch.referenced_areas():
            watched_ids.update(
                resolve_area_entity_ids(
                    self._hass,
                    area_trig.area_id,
                    domain=area_trig.domain,
                    exclude=area_trig.exclude,
                )
            )
        if rt.watch.is_default:
            watched_ids.update(rt.config.sensors)

        ent_states: dict[str, Any] = {}
        num_triggers = rt.watch.referenced_numeric_triggers()
        for eid in sorted(watched_ids):
            if self._is_numeric_only_for_space(rt, eid):
                # Track side-of-threshold booleans so wattage wobble never defeats anti-spam
                ent_states[eid] = {
                    nt.threshold_key: (
                        self._numeric_tracker.get_entered_utc(eid, nt.threshold_key)
                        is not None
                    )
                    for nt in num_triggers
                    if nt.entity_id == eid
                }
            else:
                snap = self._build_entity_snapshot(eid, now)
                ent_states[eid] = snap.state

        sig: dict[str, Any] = {"entities": ent_states}
        cert_triggers = rt.watch.referenced_certainty_triggers()
        if cert_triggers:
            # Track side-of-threshold booleans so routine time-decay never defeats anti-spam
            sig["certainty"] = {
                ct.threshold_key: (
                    self._certainty_tracker.get_entered_utc(space_id, ct.threshold_key)
                    is not None
                )
                for ct in cert_triggers
            }
        return sig

    def find_already_satisfied_triggers(
        self,
        space_id: str,
        raw_watch: Any,
        *,
        now_utc: datetime | None = None,
    ) -> list[str]:
        """Read-only emission-time check for watch triggers already satisfied right now.

        Never mutates active watches, hygiene state, or threshold trackers. Returns
        actionable remediation errors for `_async_call_ai_task` retry prompts.
        """
        rt = self._spaces.get(space_id)
        if rt is None or not isinstance(raw_watch, dict):
            return []
        now = now_utc or datetime.now(UTC)
        seed_snapshots = {
            eid: self._build_entity_snapshot(
                eid, now, override=rt.config.sensor_overrides.get(eid)
            )
            for eid in rt.config.sensors
        }
        default_watch = build_default_watch(
            space_id=space_id,
            presence_sensors=rt.config.sensors,
            has_unoccupied_schedule=rt.config.has_unoccupied_schedule,
            now_utc=now,
            entities=seed_snapshots,
        )
        parsed = parse_space_watch(
            raw_watch,
            space_id=space_id,
            now_utc=now,
            known_entities=lambda eid: self.is_known_entity(eid, space_id=space_id),
            known_areas=self.is_known_area,
            default_watch=default_watch,
        )
        if parsed.used_fallback or not parsed.watch.triggers:
            return []

        cand = parsed.watch
        cand_entities: set[str] = set(rt.config.sensors)
        cand_entities.update(cand.referenced_entities())
        area_triggers = cand.referenced_areas()
        for at in area_triggers:
            cand_entities.update(
                resolve_area_entity_ids(
                    self._hass, at.area_id, domain=at.domain, exclude=at.exclude
                )
            )

        num_triggers = cand.referenced_numeric_triggers()
        num_by_entity: dict[str, list[NumericTrigger]] = {}
        for nt in num_triggers:
            num_by_entity.setdefault(nt.entity_id, []).append(nt)

        entities: dict[str, EntitySnapshot] = {}
        for eid in cand_entities:
            base_snap = self._build_entity_snapshot(
                eid, now, override=rt.config.sensor_overrides.get(eid)
            )
            if eid in num_by_entity:
                # Never copy stale _numeric_tracker state (could be outdated inside 5s coalesce
                # window or held by hysteresis); compute strictly from live value & history.
                entered_map: dict[str, datetime] = {}
                hyg = self._hygiene.get(eid)
                hist = hyg.numeric_history if hyg is not None else None
                for nt in num_by_entity[eid]:
                    est = estimate_numeric_entered_utc(
                        base_snap,
                        now,
                        above=nt.above,
                        below=nt.below,
                        history=hist,
                    )
                    if est is not None:
                        entered_map[nt.threshold_key] = est
                base_snap = EntitySnapshot(
                    entity_id=base_snap.entity_id,
                    state=base_snap.state,
                    last_changed_utc=base_snap.last_changed_utc,
                    device_class=base_snap.device_class,
                    friendly_name=base_snap.friendly_name,
                    area_id=base_snap.area_id,
                    numeric_value=base_snap.numeric_value,
                    profile_override=base_snap.profile_override,
                    recent_transitions=base_snap.recent_transitions,
                    threshold_entered_utc=entered_map,
                    is_stale_unavailable=base_snap.is_stale_unavailable,
                )
            entities[eid] = base_snap

        # Build area snapshots for candidate AreaTriggers
        areas: dict[str, AreaSnapshot] = {}
        if area_triggers:
            area_reg = ar.async_get(self._hass)
            by_area: dict[str, dict[str, tuple[str, ...]]] = {}
            for at in area_triggers:
                dom_map = by_area.setdefault(at.area_id, {})
                if at.domain not in dom_map:
                    dom_map[at.domain] = tuple(
                        resolve_area_entity_ids(
                            self._hass, at.area_id, domain=at.domain
                        )
                    )
            for aid, dom_map in by_area.items():
                a_entry = area_reg.async_get_area(aid)
                areas[aid] = AreaSnapshot(
                    area_id=aid,
                    name=a_entry.name if a_entry is not None else aid,
                    entities_by_domain=dom_map,
                )

        cert_snaps = [entities[eid] for eid in sorted(cand_entities)]
        alarm_state = self._get_alarm_state()
        alarm_changed = (
            self._get_alarm_last_changed()
            if self._get_alarm_last_changed is not None
            else None
        )
        certainty = compute_space_certainty(cert_snaps, now, alarm_state=alarm_state)
        # Always compute fresh against candidate's live cert_snaps (never inherit stale tracker)
        cert_entered: dict[str, datetime] = {}
        for ct in cand.referenced_certainty_triggers():
            est_c = estimate_certainty_entered_utc(
                cert_snaps,
                now,
                axis=ct.axis,
                above=ct.above,
                below=ct.below,
                alarm_state=alarm_state,
                alarm_last_changed_utc=alarm_changed,
            )
            if est_c is not None:
                cert_entered[ct.threshold_key] = est_c

        ctx = WatchEvaluationContext(
            entities=entities,
            areas=areas,
            certainty=certainty,
            certainty_sensors=cert_snaps,
            certainty_entered_utc=cert_entered,
            alarm_state=alarm_state,
        )
        future_check = now + DEFAULT_WATCH_TTL
        errors: list[str] = []
        for idx, trig in enumerate(cand.triggers):
            probe = SpaceWatch(
                space_id=space_id,
                triggers=(trig,),
                recheck_at_utc=future_check,
                watching_summary="",
            )
            dec = evaluate_watch(probe, ctx, now)
            if dec.should_wake and dec.reason == WatchWakeReason.TRIGGER:
                detail = self._describe_satisfied_trigger_state(
                    trig, entities, certainty, now
                )
                errors.append(
                    f"spaces[{space_id!r}].watch.triggers[{idx}] ({trig.describe()}) "
                    f"is already satisfied right now ({detail}). Either reflect this "
                    "live state in the schedule, add a longer for_minutes debounce, "
                    "or emit only future exception triggers that are NOT currently satisfied."
                )
        return errors

    def is_watch_still_triggered(
        self, space_id: str, watch: SpaceWatch, *, now_utc: datetime | None = None
    ) -> bool:
        """Return True if `watch`'s triggers still match live state for `space_id`."""
        if space_id not in self._spaces or not watch.triggers:
            return False
        now = now_utc or datetime.now(UTC)
        return bool(
            self.find_already_satisfied_triggers(
                space_id,
                {
                    "triggers": [t.to_dict() for t in watch.triggers],
                    "recheck_at": None,
                    "watching_summary": watch.watching_summary,
                },
                now_utc=now,
            )
        )

    @staticmethod
    def _describe_satisfied_trigger_state(
        trig: WatchTrigger,
        entities: Mapping[str, EntitySnapshot],
        certainty: SpaceCertainty,
        now_utc: datetime,
    ) -> str:
        leaves = trig.leaves if isinstance(trig, AllOfTrigger) else (trig,)
        parts: list[str] = []
        for leaf in leaves:
            if isinstance(leaf, (EntityTrigger, NumericTrigger)):
                snap = entities.get(leaf.entity_id)
                if snap is not None:
                    dur = (
                        f" for {max(0, int((now_utc - snap.last_changed_utc).total_seconds() // 60))}m"
                        if snap.last_changed_utc is not None
                        else ""
                    )
                    parts.append(f"{leaf.entity_id}={snap.state!r}{dur}")
            elif isinstance(leaf, CertaintyTrigger):
                score = (
                    certainty.occupied
                    if leaf.axis == CertaintyAxis.OCCUPIED
                    else certainty.unoccupied
                )
                parts.append(f"certainty.{leaf.axis.value}={score}")
            else:
                parts.append(leaf.describe())
        return ", ".join(parts) if parts else "live condition already met"

    # -----------------------------------------------------------------------
    # Watch Installation, Renewal & Retry Leases
    # -----------------------------------------------------------------------

    def install_watch(
        self,
        space_id: str,
        raw_watch: Any,
        *,
        next_boundary_utc: datetime | None = None,
        now_utc: datetime | None = None,
    ) -> WatchParseResult | None:
        """Parse, validate, install, and schedule a new ephemeral watch for `space_id`."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return None

        now = now_utc or datetime.now(UTC)
        seed_snapshots = {
            eid: self._build_entity_snapshot(
                eid, now, override=rt.config.sensor_overrides.get(eid)
            )
            for eid in rt.config.sensors
        }
        default_watch = build_default_watch(
            space_id=space_id,
            presence_sensors=rt.config.sensors,
            has_unoccupied_schedule=rt.config.has_unoccupied_schedule,
            now_utc=now,
            entities=seed_snapshots,
            next_boundary_utc=next_boundary_utc,
        )
        parsed = parse_space_watch(
            raw_watch,
            space_id=space_id,
            now_utc=now,
            known_entities=lambda eid: self.is_known_entity(eid, space_id=space_id),
            known_areas=self.is_known_area,
            default_watch=default_watch,
            next_boundary_utc=next_boundary_utc,
        )

        watch = parsed.watch
        warnings = list(parsed.warnings)

        # Install temporarily so tracker seeding + dry-run use the new watch's entity scope.
        # Clear any stale hysteresis-held tracker state for this space's newly installed triggers
        # so installing a fresh watch never inherits a prior watch's in-band latch.
        other_num_keys = {
            (nt.entity_id, nt.threshold_key)
            for sid, other_rt in self._spaces.items()
            if sid != space_id
            for nt in other_rt.watch.referenced_numeric_triggers()
        }
        for nt in watch.referenced_numeric_triggers():
            if (nt.entity_id, nt.threshold_key) not in other_num_keys:
                self._numeric_tracker.drop(nt.entity_id, nt.threshold_key)
        for ct in watch.referenced_certainty_triggers():
            self._certainty_tracker.drop(space_id, ct.threshold_key)

        self._cancel_space_timers(rt)
        rt.watch = watch
        self._sync_subscriptions_and_trackers(now)

        # Guard against wake loops: suppress any trigger already satisfied at install time
        used_fallback = parsed.used_fallback
        if watch.triggers:
            kept: list[WatchTrigger] = []
            ctx = self._build_eval_context(space_id, now)
            future_check = now + DEFAULT_WATCH_TTL
            for trig in watch.triggers:
                probe = SpaceWatch(
                    space_id=space_id,
                    triggers=(trig,),
                    recheck_at_utc=future_check,
                    watching_summary="",
                )
                dec = evaluate_watch(probe, ctx, now)
                if dec.should_wake and dec.reason == WatchWakeReason.TRIGGER:
                    if not watch.is_default:
                        warnings.append(
                            f"trigger ({trig.describe()}) was already satisfied when installed; suppressed to prevent wake loop"
                        )
                else:
                    kept.append(trig)
            if len(kept) != len(watch.triggers):
                if not watch.is_default and not kept:
                    # All AI-submitted triggers were already satisfied -> fail open to safe default watch
                    warnings.append(
                        "all watch triggers were already satisfied when installed; reverted to default watch"
                    )
                    used_fallback = True
                    # Re-sync trackers & rebuild eval context strictly for default_watch before dry-running
                    rt.watch = default_watch
                    self._sync_subscriptions_and_trackers(now)
                    default_ctx = self._build_eval_context(space_id, now)
                    safe_default_triggers: list[WatchTrigger] = []
                    for dtrig in default_watch.triggers:
                        dprobe = SpaceWatch(
                            space_id=space_id,
                            triggers=(dtrig,),
                            recheck_at_utc=future_check,
                            watching_summary="",
                        )
                        if not evaluate_watch(dprobe, default_ctx, now).should_wake:
                            safe_default_triggers.append(dtrig)
                    watch = SpaceWatch(
                        space_id=space_id,
                        triggers=tuple(safe_default_triggers),
                        recheck_at_utc=default_watch.recheck_at_utc,
                        watching_summary=default_watch.watching_summary,
                        is_default=True,
                        is_safety_ceiling=True,
                        created_at_utc=now,
                    )
                else:
                    watch = SpaceWatch(
                        space_id=watch.space_id,
                        triggers=tuple(kept),
                        recheck_at_utc=watch.recheck_at_utc,
                        watching_summary=watch.watching_summary,
                        is_default=watch.is_default,
                        is_safety_ceiling=watch.is_safety_ceiling,
                        created_at_utc=watch.created_at_utc,
                    )
                rt.watch = watch
                self._sync_subscriptions_and_trackers(now)

        rt.previous_warnings = tuple(warnings)
        if self._on_watch_persisted is not None:
            self._on_watch_persisted(space_id, watch)
        if not self._startup_deferred:
            self._schedule_initial_timer(space_id, now)
        return WatchParseResult(
            watch=watch,
            warnings=tuple(warnings),
            used_fallback=used_fallback,
        )

    def renew_safety_lease(
        self,
        space_id: str,
        *,
        next_boundary_utc: datetime | None = None,
        now_utc: datetime | None = None,
    ) -> SpaceWatch | None:
        """Silently extend a space's safety ceiling after an unchanged-context check."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return None
        now = now_utc or datetime.now(UTC)
        new_recheck = now + DEFAULT_WATCH_TTL
        if (
            next_boundary_utc is not None
            and next_boundary_utc >= now + MIN_WATCH_RECHECK
        ):
            new_recheck = min(next_boundary_utc, new_recheck)
        rt.watch = SpaceWatch(
            space_id=rt.watch.space_id,
            triggers=rt.watch.triggers,
            recheck_at_utc=new_recheck,
            watching_summary=rt.watch.watching_summary,
            is_default=rt.watch.is_default,
            is_safety_ceiling=True,
            created_at_utc=now,
        )
        if self._on_watch_persisted is not None:
            self._on_watch_persisted(space_id, rt.watch)
        if not self._startup_deferred:
            self._schedule_initial_timer(space_id, now)
        return rt.watch

    def ensure_timer_armed(
        self,
        space_id: str,
        *,
        now_utc: datetime | None = None,
        renew_expired_as_ceiling: bool = False,
    ) -> None:
        """Guarantee `space_id` has an active timer so it can never become unwatched.

        With `renew_expired_as_ceiling`, a still-expired watch (e.g. a space swept into a
        batched run that did not install a new watch) is renewed as a silent safety
        ceiling instead of arming an AI-outage retry lease.
        """
        rt = self._spaces.get(space_id)
        if rt is None or rt.timer_cancel is not None or rt.coalesce_cancel is not None:
            return
        now = now_utc or datetime.now(UTC)
        if rt.watch.recheck_at_utc <= now and renew_expired_as_ceiling:
            rt.watch = SpaceWatch(
                space_id=rt.watch.space_id,
                triggers=rt.watch.triggers,
                recheck_at_utc=now + DEFAULT_WATCH_TTL,
                watching_summary=rt.watch.watching_summary,
                is_default=rt.watch.is_default,
                is_safety_ceiling=True,
                created_at_utc=now,
            )
            if self._on_watch_persisted is not None:
                self._on_watch_persisted(space_id, rt.watch)
            if not self._startup_deferred:
                self._schedule_initial_timer(space_id, now)
        elif rt.watch.recheck_at_utc <= now:
            self.arm_retry_lease(space_id, delay=AI_FAILED_RETRY_LEASE, now_utc=now)
        else:
            self._schedule_initial_timer(space_id, now)

    def arm_retry_lease(
        self,
        space_id: str,
        *,
        delay: timedelta = AI_FAILED_RETRY_LEASE,
        now_utc: datetime | None = None,
    ) -> SpaceWatch | None:
        """Schedule a shorter retry lease after an AI evaluation outage/failure."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return None
        now = now_utc or datetime.now(UTC)
        retry_at = now + delay
        rt.watch = SpaceWatch(
            space_id=rt.watch.space_id,
            triggers=rt.watch.triggers,
            recheck_at_utc=retry_at,
            watching_summary=f"Retrying after AI outage at {retry_at.strftime('%H:%M UTC')}.",
            is_default=rt.watch.is_default,
            is_safety_ceiling=False,
            created_at_utc=now,
        )
        # Intentionally do NOT persist ephemeral AI-outage retry leases so restarts restore the real watch
        if not self._startup_deferred:
            self._schedule_initial_timer(space_id, now)
        return rt.watch

    # -----------------------------------------------------------------------
    # Signal Hygiene, Registry Listeners & Coalescing
    # -----------------------------------------------------------------------

    @staticmethod
    def _record_numeric_history(
        hyg: _EntityHygiene, state: str, at_utc: datetime
    ) -> None:
        """Append a state transition to internal numeric_history with 1-min order-preserving thinning.

        Keeps up to 4 points per UTC minute bucket (`first`, `min`, `max`, `last`) in true
        chronological order without mutating timestamps, so closing states and mid-minute
        excursions are never inverted while 5s smart plugs never evict multi-hour history.
        """
        new_tr = EntityTransition(state=state, at_utc=at_utc)
        new_num = _parse_float(state)
        hist = hyg.numeric_history
        if new_num is None:
            hist.append(new_tr)
            return

        bucket = int(at_utc.timestamp()) // 60
        bucket_items: list[tuple[float, EntityTransition]] = []
        while hist:
            tail = hist[-1]
            t_num = _parse_float(tail.state)
            if t_num is None or int(tail.at_utc.timestamp()) // 60 != bucket:
                break
            bucket_items.append((t_num, hist.pop()))
        bucket_items.reverse()
        bucket_items.append((new_num, new_tr))

        if len(bucket_items) <= 4:
            for _num, tr in bucket_items:
                hist.append(tr)
            return

        min_idx = min(range(len(bucket_items)), key=lambda i: bucket_items[i][0])
        max_idx = max(range(len(bucket_items)), key=lambda i: bucket_items[i][0])
        for idx in sorted({0, min_idx, max_idx, len(bucket_items) - 1}):
            hist.append(bucket_items[idx][1])

    def _seed_entity_hygiene(self, entity_id: str, now_utc: datetime) -> None:
        if entity_id in self._hygiene:
            return
        st = self._hass.states.get(entity_id)
        hyg = _EntityHygiene()
        if st is not None:
            norm = str(st.state).strip().lower()
            if norm not in INVALID_ENTITY_STATES:
                changed_at = _state_last_changed_utc(st, now_utc)
                hyg.last_valid_state = norm
                hyg.last_valid_changed_utc = changed_at
                self._record_numeric_history(hyg, norm, changed_at)
            else:
                hyg.unavailable_since_utc = now_utc
        self._hygiene[entity_id] = hyg

    def _build_entity_snapshot(
        self,
        entity_id: str,
        now_utc: datetime,
        *,
        override: SensorProfileKind | None = None,
    ) -> EntitySnapshot:
        st = self._hass.states.get(entity_id)
        hyg = self._hygiene.get(entity_id)
        raw_state = (
            str(st.state).strip().lower() if st is not None else STATE_UNAVAILABLE
        )
        is_stale_unavail = False
        effective_state = raw_state
        changed_utc: datetime | None = None

        if raw_state in INVALID_ENTITY_STATES:
            if (
                hyg is not None
                and not hyg.grace_expired
                and hyg.last_valid_state is not None
                and hyg.unavailable_since_utc is not None
                and (now_utc - hyg.unavailable_since_utc) < UNAVAILABLE_GRACE_PERIOD
            ):
                effective_state = hyg.last_valid_state
                changed_utc = hyg.last_valid_changed_utc
                is_stale_unavail = True
            else:
                effective_state = raw_state
                changed_utc = (
                    hyg.unavailable_since_utc
                    if hyg is not None and hyg.unavailable_since_utc is not None
                    else (_state_last_changed_utc(st, now_utc) if st else None)
                )
                is_stale_unavail = False
        else:
            st_changed = _state_last_changed_utc(st, now_utc)
            if (
                hyg is not None
                and hyg.last_valid_state == raw_state
                and hyg.last_valid_changed_utc is not None
            ):
                changed_utc = min(hyg.last_valid_changed_utc, st_changed)
            else:
                changed_utc = st_changed

        attrs = st.attributes if st is not None else {}
        dev_class = (
            str(attrs.get("device_class")).strip().lower()
            if attrs.get("device_class")
            else None
        )
        friendly = str(attrs["friendly_name"]) if attrs.get("friendly_name") else None

        cutoff = now_utc - RECENT_TRANSITIONS_WINDOW
        recent = (
            tuple(tr for tr in hyg.transitions if tr.at_utc >= cutoff)
            if hyg is not None
            else ()
        )
        return EntitySnapshot(
            entity_id=entity_id,
            state=effective_state,
            last_changed_utc=changed_utc,
            device_class=dev_class,
            friendly_name=friendly,
            area_id=get_entity_area_id(self._hass, entity_id),
            numeric_value=_parse_float(effective_state),
            profile_override=override,
            recent_transitions=recent,
            threshold_entered_utc=self._numeric_tracker.snapshot_for_subject(entity_id),
            is_stale_unavailable=is_stale_unavail,
        )

    def _collect_space_subscribed_entities(self, rt: _SpaceWatchRuntime) -> set[str]:
        """Return every HA entity_id that should wake evaluation for `rt`."""
        entities: set[str] = set(rt.config.sensors)
        entities.update(rt.watch.referenced_entities())
        for area_trig in rt.watch.referenced_areas():
            entities.update(
                resolve_area_entity_ids(
                    self._hass,
                    area_trig.area_id,
                    domain=area_trig.domain,
                    exclude=area_trig.exclude,
                )
            )
        return entities

    def _collect_certainty_snapshots(
        self, space_id: str, now_utc: datetime
    ) -> list[EntitySnapshot]:
        rt = self._spaces.get(space_id)
        if rt is None:
            return []
        candidate_ids: list[str] = list(rt.config.sensors)
        candidate_ids.extend(sorted(rt.watch.referenced_entities()))
        for area_trig in rt.watch.referenced_areas():
            candidate_ids.extend(
                resolve_area_entity_ids(
                    self._hass,
                    area_trig.area_id,
                    domain=area_trig.domain,
                    exclude=area_trig.exclude,
                )
            )

        seen: set[str] = set()
        snapshots: list[EntitySnapshot] = []
        for eid in candidate_ids:
            if eid in seen:
                continue
            seen.add(eid)
            snapshots.append(
                self._build_entity_snapshot(
                    eid, now_utc, override=rt.config.sensor_overrides.get(eid)
                )
            )
        return snapshots

    def _build_active_area_snapshots(
        self, rt: _SpaceWatchRuntime
    ) -> dict[str, AreaSnapshot]:
        """Build AreaSnapshot objects on demand only for active AreaTriggers on `rt`."""
        area_triggers = rt.watch.referenced_areas()
        if not area_triggers:
            return {}
        area_reg = ar.async_get(self._hass)
        by_area: dict[str, dict[str, tuple[str, ...]]] = {}
        for trig in area_triggers:
            dom_map = by_area.setdefault(trig.area_id, {})
            if trig.domain not in dom_map:
                dom_map[trig.domain] = tuple(
                    resolve_area_entity_ids(
                        self._hass, trig.area_id, domain=trig.domain
                    )
                )
        snapshots: dict[str, AreaSnapshot] = {}
        for area_id, dom_map in by_area.items():
            entry = area_reg.async_get_area(area_id)
            snapshots[area_id] = AreaSnapshot(
                area_id=area_id,
                name=entry.name if entry is not None else area_id,
                entities_by_domain=dom_map,
            )
        return snapshots

    def _sync_subscriptions_and_trackers(self, now_utc: datetime) -> None:
        """Rebuild entity->space map, update HA state listener, and seed/prune trackers."""
        ent_to_spaces: dict[str, set[str]] = {}
        active_num_keys: set[tuple[str, str]] = set()
        active_cert_keys: set[tuple[str, str]] = set()

        for space_id, rt in self._spaces.items():
            rt.cached_area_snapshots = self._build_active_area_snapshots(rt)
            for eid in self._collect_space_subscribed_entities(rt):
                self._seed_entity_hygiene(eid, now_utc)
                ent_to_spaces.setdefault(eid, set()).add(space_id)
            for ntrig in rt.watch.referenced_numeric_triggers():
                active_num_keys.add((ntrig.entity_id, ntrig.threshold_key))
            for ctrig in rt.watch.referenced_certainty_triggers():
                active_cert_keys.add((space_id, ctrig.threshold_key))

        self._entity_to_spaces = ent_to_spaces
        new_watched = frozenset(ent_to_spaces.keys())
        if new_watched != self._watched_entities:
            if self._state_unsub is not None:
                self._state_unsub()
                self._state_unsub = None
            self._watched_entities = new_watched
            if new_watched:
                self._state_unsub = async_track_state_change_event(
                    self._hass, sorted(new_watched), self._handle_state_change
                )

        # Drop hygiene state for entities no longer watched anywhere
        for eid in list(self._hygiene):
            if eid not in new_watched:
                hyg = self._hygiene.pop(eid)
                if hyg.grace_cancel is not None:
                    hyg.grace_cancel()

        self._numeric_tracker.prune(active_num_keys)
        self._certainty_tracker.prune(active_cert_keys)
        self._sync_registry_listeners()
        if not self._startup_deferred:
            for space_id in self._spaces:
                self._refresh_trackers_for_space(space_id, now_utc)

    def _refresh_trackers_for_space(self, space_id: str, now_utc: datetime) -> None:
        """Update numeric and certainty threshold side-trackers BEFORE evaluate_watch."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return
        for ntrig in rt.watch.referenced_numeric_triggers():
            snap = self._build_entity_snapshot(ntrig.entity_id, now_utc)
            val = (
                snap.numeric_value if snap.state not in INVALID_ENTITY_STATES else None
            )
            hyg = self._hygiene.get(ntrig.entity_id)
            init_num_utc = estimate_numeric_entered_utc(
                snap,
                now_utc,
                above=ntrig.above,
                below=ntrig.below,
                history=hyg.numeric_history if hyg is not None else None,
            )
            self._numeric_tracker.update(
                ntrig.entity_id,
                ntrig.threshold_key,
                val,
                above=ntrig.above,
                below=ntrig.below,
                now_utc=now_utc,
                hysteresis=_numeric_hysteresis(ntrig.above, ntrig.below),
                initial_entered_utc=init_num_utc,
            )

        cert_triggers = rt.watch.referenced_certainty_triggers()
        if cert_triggers:
            cert_snaps = self._collect_certainty_snapshots(space_id, now_utc)
            alarm_state = self._get_alarm_state()
            alarm_changed = (
                self._get_alarm_last_changed()
                if self._get_alarm_last_changed is not None
                else None
            )
            cert = compute_space_certainty(cert_snaps, now_utc, alarm_state=alarm_state)
            for ctrig in cert_triggers:
                score = (
                    cert.occupied
                    if ctrig.axis == CertaintyAxis.OCCUPIED
                    else cert.unoccupied
                )
                init_cert_utc = estimate_certainty_entered_utc(
                    cert_snaps,
                    now_utc,
                    axis=ctrig.axis,
                    above=ctrig.above,
                    below=ctrig.below,
                    alarm_state=alarm_state,
                    alarm_last_changed_utc=alarm_changed,
                )
                self._certainty_tracker.update(
                    space_id,
                    ctrig.threshold_key,
                    float(score),
                    above=ctrig.above,
                    below=ctrig.below,
                    now_utc=now_utc,
                    hysteresis=0.0,
                    initial_entered_utc=init_cert_utc,
                )

    def _build_eval_context(
        self, space_id: str, now_utc: datetime
    ) -> WatchEvaluationContext:
        rt = self._spaces[space_id]
        entity_ids = self._collect_space_subscribed_entities(rt)
        entities = {
            eid: self._build_entity_snapshot(
                eid, now_utc, override=rt.config.sensor_overrides.get(eid)
            )
            for eid in entity_ids
        }
        certainty_sensors = self._collect_certainty_snapshots(space_id, now_utc)
        alarm_state = self._get_alarm_state()
        certainty = compute_space_certainty(
            certainty_sensors, now_utc, alarm_state=alarm_state
        )
        return WatchEvaluationContext(
            entities=entities,
            areas=self._build_active_area_snapshots(rt),
            certainty=certainty,
            certainty_sensors=certainty_sensors,
            certainty_entered_utc=self._certainty_tracker.snapshot_for_subject(
                space_id
            ),
            alarm_state=alarm_state,
        )

    def _sync_registry_listeners(self) -> None:
        """Attach HA registry listeners only while at least one AreaTrigger is active."""
        needs_registry = any(
            bool(rt.watch.referenced_areas()) for rt in self._spaces.values()
        )
        if needs_registry and not self._registry_unsubs:
            for ev_name in (
                ar.EVENT_AREA_REGISTRY_UPDATED,
                dr.EVENT_DEVICE_REGISTRY_UPDATED,
                er.EVENT_ENTITY_REGISTRY_UPDATED,
            ):
                self._registry_unsubs.append(
                    self._hass.bus.async_listen(ev_name, self._handle_registry_updated)
                )
        elif not needs_registry and self._registry_unsubs:
            for unsub in self._registry_unsubs:
                unsub()
            self._registry_unsubs.clear()
            if self._registry_debounce_cancel is not None:
                self._registry_debounce_cancel()
                self._registry_debounce_cancel = None

    @callback
    def _handle_registry_updated(self, _event: Event) -> None:
        if self._registry_debounce_cancel is not None:
            self._registry_debounce_cancel()
            self._registry_debounce_cancel = None

        @callback
        def _do_refresh(_now: datetime) -> None:
            self._registry_debounce_cancel = None
            self.refresh_area_watches()

        self._registry_debounce_cancel = async_call_later(
            self._hass,
            REGISTRY_REFRESH_DEBOUNCE.total_seconds(),
            _do_refresh,
        )

    @callback
    def _handle_state_change(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        if not entity_id or new_state is None:
            return

        new_val = str(new_state.state).strip().lower()
        now_utc = datetime.now(UTC)
        self._seed_entity_hygiene(entity_id, now_utc)
        hyg = self._hygiene[entity_id]

        # 0. Newly-registered entity (old_state is None): seed hygiene; eval active AI watches
        if old_state is None:
            if new_val not in INVALID_ENTITY_STATES:
                changed_at = _state_last_changed_utc(new_state, now_utc)
                hyg.last_valid_state = new_val
                hyg.last_valid_changed_utc = changed_at
                hyg.unavailable_since_utc = None
                hyg.grace_expired = False
                self._record_numeric_history(hyg, new_val, changed_at)
                for sid in list(self._entity_to_spaces.get(entity_id, ())):
                    rt = self._spaces.get(sid)
                    if rt is not None and not rt.watch.is_default:
                        self._schedule_coalesced_eval(sid, event=event)
                    else:
                        self._schedule_initial_timer(sid, now_utc)
            return

        old_val = str(old_state.state).strip().lower()
        if new_val == old_val:
            return

        # 1. Valid -> unavailable/unknown: hold last_valid_state for 1h grace window
        if new_val in INVALID_ENTITY_STATES:
            if old_val not in INVALID_ENTITY_STATES and hyg.last_valid_state is None:
                hyg.last_valid_state = old_val
                hyg.last_valid_changed_utc = _state_last_changed_utc(old_state, now_utc)
            if hyg.unavailable_since_utc is None:
                hyg.unavailable_since_utc = now_utc
            if (
                hyg.last_valid_state is not None
                and hyg.grace_cancel is None
                and not hyg.grace_expired
            ):

                @callback
                def _on_grace_expired(_now: datetime, _eid: str = entity_id) -> None:
                    h = self._hygiene.get(_eid)
                    if h is not None:
                        h.grace_cancel = None
                        h.grace_expired = True
                        self._record_numeric_history(
                            h, STATE_UNAVAILABLE, datetime.now(UTC)
                        )
                    for sid in list(self._entity_to_spaces.get(_eid, ())):
                        self._schedule_coalesced_eval(sid)

                hyg.grace_cancel = async_call_later(
                    self._hass,
                    UNAVAILABLE_GRACE_PERIOD.total_seconds(),
                    _on_grace_expired,
                )
            return

        # 2. Unavailable/unknown -> valid: cancel grace; arm timers on boot init, eval recovery
        if old_val in INVALID_ENTITY_STATES:
            had_prior_valid = hyg.last_valid_state is not None
            was_grace_expired = hyg.grace_expired
            if hyg.grace_cancel is not None:
                hyg.grace_cancel()
                hyg.grace_cancel = None
            hyg.unavailable_since_utc = None
            hyg.grace_expired = False
            prev_valid = hyg.last_valid_state
            hyg.last_valid_state = new_val
            if not had_prior_valid:
                changed_at = _state_last_changed_utc(new_state, now_utc)
                hyg.last_valid_changed_utc = changed_at
                self._record_numeric_history(hyg, new_val, changed_at)
                for sid in list(self._entity_to_spaces.get(entity_id, ())):
                    rt = self._spaces.get(sid)
                    if rt is not None and not rt.watch.is_default:
                        self._schedule_coalesced_eval(sid, event=event)
                    else:
                        self._schedule_initial_timer(sid, now_utc)
                return
            if prev_valid != new_val or was_grace_expired:
                hyg.last_valid_changed_utc = now_utc
                hyg.transitions.append(EntityTransition(state=new_val, at_utc=now_utc))
                self._record_numeric_history(hyg, new_val, now_utc)
            # Always re-evaluate affected spaces on recovery from unavailable
            for sid in list(self._entity_to_spaces.get(entity_id, ())):
                self._schedule_coalesced_eval(sid, event=event)
            return

        # 3. Valid -> valid state change
        hyg.unavailable_since_utc = None
        hyg.grace_expired = False
        if hyg.grace_cancel is not None:
            hyg.grace_cancel()
            hyg.grace_cancel = None
        hyg.last_valid_state = new_val
        hyg.last_valid_changed_utc = now_utc
        self._record_numeric_history(hyg, new_val, now_utc)

        # For numeric-only watched entities (e.g. wattage sensors), suppress transition-history
        # spam and 5s eval churn when wattage wobbles without crossing any watched threshold side.
        if self._is_numeric_only_globally(entity_id):
            before_sides = self._numeric_tracker.snapshot_for_subject(entity_id)
            for sid in list(self._entity_to_spaces.get(entity_id, ())):
                self._refresh_trackers_for_space(sid, now_utc)
            after_sides = self._numeric_tracker.snapshot_for_subject(entity_id)
            if set(before_sides.keys()) == set(after_sides.keys()):
                return
            hyg.transitions.append(EntityTransition(state=new_val, at_utc=now_utc))
            for sid in list(self._entity_to_spaces.get(entity_id, ())):
                self._schedule_coalesced_eval(sid, event=event)
            return

        hyg.transitions.append(EntityTransition(state=new_val, at_utc=now_utc))
        for sid in list(self._entity_to_spaces.get(entity_id, ())):
            self._schedule_coalesced_eval(sid, event=event)

    def _cancel_space_timers(self, rt: _SpaceWatchRuntime) -> None:
        if rt.timer_cancel is not None:
            rt.timer_cancel()
            rt.timer_cancel = None
        rt.timer_token += 1
        if rt.coalesce_cancel is not None:
            rt.coalesce_cancel()
            rt.coalesce_cancel = None

    @callback
    def _schedule_coalesced_eval(
        self, space_id: str, *, event: Event | None = None
    ) -> None:
        """Coalesce multi-sensor / multi-bulb bursts over 5s (fixed window, no starvation)."""
        if self._startup_deferred:
            return
        rt = self._spaces.get(space_id)
        if rt is None:
            return
        if self._next_causal_seq is not None:
            rt.last_state_change_seq = self._next_causal_seq(event)
        if rt.coalesce_cancel is not None:
            return

        @callback
        def _on_coalesced(_now: datetime, _sid: str = space_id) -> None:
            r = self._spaces.get(_sid)
            if r is not None:
                r.coalesce_cancel = None
            self.evaluate_space(_sid)

        rt.coalesce_cancel = async_call_later(
            self._hass,
            STATE_CHANGE_COALESCE_PERIOD.total_seconds(),
            _on_coalesced,
        )

    def _schedule_initial_timer(self, space_id: str, now_utc: datetime) -> None:
        """Schedule the next point-in-time evaluation without firing an immediate wake."""
        if self._startup_deferred:
            return
        rt = self._spaces.get(space_id)
        if rt is None:
            return
        if rt.timer_cancel is not None:
            rt.timer_cancel()
            rt.timer_cancel = None
        rt.timer_token += 1
        self._refresh_trackers_for_space(space_id, now_utc)
        ctx = self._build_eval_context(space_id, now_utc)
        decision = evaluate_watch(rt.watch, ctx, now_utc)
        target_utc = (
            decision.next_check_utc
            if not decision.should_wake and decision.next_check_utc is not None
            else rt.watch.recheck_at_utc
        )
        if target_utc <= now_utc:
            target_utc = now_utc + timedelta(seconds=1)
        self._arm_point_in_time(rt, target_utc)

    def _arm_point_in_time(self, rt: _SpaceWatchRuntime, target_utc: datetime) -> None:
        if rt.timer_cancel is not None:
            rt.timer_cancel()
            rt.timer_cancel = None
        rt.timer_token += 1
        token = rt.timer_token

        @callback
        def _on_timer(
            _now: datetime, _sid: str = rt.config.space_id, _tok: int = token
        ) -> None:
            r = self._spaces.get(_sid)
            if r is None or r.timer_token != _tok:
                return
            r.timer_cancel = None
            self.evaluate_space(_sid)

        rt.timer_cancel = async_track_point_in_time(self._hass, _on_timer, target_utc)

    @callback
    def sweep_due_rechecks(
        self, window_end_utc: datetime, *, now_utc: datetime | None = None
    ) -> list[WatchWakeEvent]:
        """Sweep armed explicit `recheck_at` timers due at or before `window_end_utc`."""
        now = now_utc or datetime.now(UTC)
        swept: list[WatchWakeEvent] = []
        for space_id in sorted(self._spaces):
            rt = self._spaces[space_id]
            if (
                rt.timer_cancel is None
                or rt.watch.is_safety_ceiling
                or rt.watch.recheck_at_utc > window_end_utc
            ):
                continue
            rt.timer_cancel()
            rt.timer_cancel = None
            rt.timer_token += 1
            if rt.coalesce_cancel is not None:
                rt.coalesce_cancel()
                rt.coalesce_cancel = None
            self._refresh_trackers_for_space(space_id, now)
            cert = self.get_space_certainty(space_id, now_utc=now)
            swept.append(
                WatchWakeEvent(
                    space_id=space_id,
                    reason=WatchWakeReason.RECHECK_AT,
                    matched_trigger=f"scheduled recheck_at ({rt.watch.recheck_at_utc.isoformat()})",
                    watch=rt.watch,
                    certainty=cert,
                )
            )
        return swept

    @callback
    def evaluate_space(self, space_id: str, *, now_utc: datetime | None = None) -> None:
        """Evaluate a space's active watch and either emit wake or schedule next timer."""
        rt = self._spaces.get(space_id)
        if rt is None:
            return
        if rt.timer_cancel is not None:
            rt.timer_cancel()
            rt.timer_cancel = None
        rt.timer_token += 1

        now = now_utc or datetime.now(UTC)
        self._refresh_trackers_for_space(space_id, now)
        ctx = self._build_eval_context(space_id, now)
        decision = evaluate_watch(rt.watch, ctx, now)

        if decision.should_wake and decision.reason is not None:
            assert ctx.certainty is not None
            ev_seq = (
                rt.last_state_change_seq
                if (
                    decision.reason == WatchWakeReason.TRIGGER
                    and rt.last_state_change_seq is not None
                )
                else (
                    self._next_causal_seq()
                    if self._next_causal_seq is not None
                    else None
                )
            )
            self._on_wake(
                WatchWakeEvent(
                    space_id=space_id,
                    reason=decision.reason,
                    matched_trigger=decision.matched_trigger,
                    watch=rt.watch,
                    certainty=ctx.certainty,
                    event_seq=ev_seq,
                )
            )
            return

        if decision.next_check_utc is not None:
            self._arm_point_in_time(rt, decision.next_check_utc)
