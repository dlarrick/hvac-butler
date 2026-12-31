"""Pure-Python dual-axis occupancy certainty scorer and ephemeral watch engine.

Zero Home Assistant runtime dependencies (no `HomeAssistant` object, event loop,
or timers). All timestamps and elapsed durations are strictly UTC-aware so DST
transitions cannot skew `for_minutes` timers or lease expirations.

Architecture boundary:
- The AI Butler makes 100% of occupancy and HVAC policy decisions.
- This engine is strictly a wake-only tripwire + evidence scorer: it computes
  transparent 0-100 `(occupied, unoccupied)` certainty scores and evaluates
  per-space ephemeral watch delegations ("stay the course / wake me when...").
- It never edits schedules, fires `comfort_boost`, or persists rule templates.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import STATE_OFF, STATE_ON, Platform

from .const import (
    ACTIVE_PRESENCE_STATES,
    AWAY_ALARM_STATES,
    CERTAINTY_CONTRADICTION_THRESHOLD,
    DEFAULT_WATCH_TTL,
    INVALID_ENTITY_STATES,
    MAX_ALL_OF_LEAVES,
    MAX_WATCH_FOR_MINUTES,
    MAX_WATCH_TRIGGERS,
    MAX_WATCH_TTL,
    MEDIA_PLAYER_PLAYING_STATES,
    MEDIA_PLAYER_TV_ACTIVE_STATES,
    MIN_WATCH_RECHECK,
    PRESENCE_OFF_DEBOUNCE_MINUTES,
    PRESENCE_ON_DEBOUNCE_MINUTES,
    SUPPLEMENTAL_PRESENCE_DOMAINS,
    TV_LIKE_MEDIA_PLAYER_DEVICE_CLASSES,
    WATCHABLE_AREA_DOMAINS,
    AreaCondition,
    CertaintyAxis,
    CertaintySourceKind,
    SensorProfileKind,
    WatchTriggerKind,
    WatchWakeReason,
)

_LIGHT_SWITCH_DOMAINS: frozenset[str] = frozenset({Platform.LIGHT, Platform.SWITCH})
_PRESENCE_BINARY_DEVICE_CLASSES: frozenset[str] = frozenset(
    {BinarySensorDeviceClass.OCCUPANCY, BinarySensorDeviceClass.PRESENCE, ""}
)
_MAX_LIGHT_SWITCH_CERTAINTY = 70
_MAX_SUMMARY_LEN = 240


def _ensure_utc(dt: datetime) -> datetime:
    """Convert an aware datetime to UTC; reject naive datetimes."""
    if dt.tzinfo is None:
        raise ValueError("Naive datetime is not allowed in watch_engine")
    return dt.astimezone(UTC)


def _is_finite_number(val: Any) -> bool:
    """Return True if val is an int/float (excluding bool) and finite."""
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
    )


def _entity_domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0].lower() if "." in entity_id else ""


def media_player_active_states(device_class: str | None = None) -> tuple[str, ...]:
    """Return active states for a media_player entity based on its device_class.

    TVs and projectors (e.g., Android TV Remote, CEC TVs) commonly report `on`/`off`
    rather than `playing`, whereas smart speakers sit in `on`/`idle`/`paused` while quiet.
    """
    dc = (device_class or "").strip().lower()
    if dc in TV_LIKE_MEDIA_PLAYER_DEVICE_CLASSES:
        return MEDIA_PLAYER_TV_ACTIVE_STATES
    return MEDIA_PLAYER_PLAYING_STATES


def is_entity_active(
    entity_id: str, state: str, device_class: str | None = None
) -> bool:
    """Return True if an entity's lowercase state represents active presence/activity."""
    norm = state.strip().lower()
    if norm in INVALID_ENTITY_STATES:
        return False
    domain = _entity_domain(entity_id)
    if domain == Platform.MEDIA_PLAYER:
        return norm in media_player_active_states(device_class)
    if domain in (Platform.LIGHT, Platform.SWITCH, Platform.BINARY_SENSOR):
        return norm == STATE_ON
    return norm in ACTIVE_PRESENCE_STATES


def classify_entity_archetype(
    entity_id: str,
    device_class: str | None = None,
    override: SensorProfileKind | str | None = None,
) -> SensorProfileKind | None:
    """Classify an entity into a room-occupancy SensorProfileKind, or None if unrecognized."""
    if override is not None:
        try:
            return SensorProfileKind(override)
        except ValueError:
            pass

    domain = _entity_domain(entity_id)
    if domain in SUPPLEMENTAL_PRESENCE_DOMAINS:
        return SensorProfileKind.SUPPLEMENTAL

    if domain == Platform.BINARY_SENSOR:
        dc = (device_class or "").strip().lower()
        if dc == BinarySensorDeviceClass.MOTION:
            return SensorProfileKind.MOTION_PIR
        if dc in _PRESENCE_BINARY_DEVICE_CLASSES:
            return SensorProfileKind.OCCUPANCY_SLOW
        return None

    return None


def numeric_threshold_key(
    above: float | None = None, below: float | None = None
) -> str:
    """Build a canonical key for threshold side-tracking."""
    a_part = f"{float(above) + 0.0:.12g}" if above is not None else ""
    b_part = f"{float(below) + 0.0:.12g}" if below is not None else ""
    return f"above:{a_part}|below:{b_part}"


def certainty_threshold_key(
    axis: CertaintyAxis, above: float | None = None, below: float | None = None
) -> str:
    """Build a canonical key for certainty-axis threshold side-tracking."""
    return f"{axis.value}|{numeric_threshold_key(above, below)}"


# ---------------------------------------------------------------------------
# Snapshots & Threshold Side-Tracking
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EntityTransition:
    """Single historical state transition for rolling sensor context."""

    state: str
    at_utc: datetime


@dataclass(frozen=True, slots=True)
class EntitySnapshot:
    """Immutable point-in-time view of an HA entity for pure watch evaluation."""

    entity_id: str
    state: str
    last_changed_utc: datetime | None = None
    device_class: str | None = None
    friendly_name: str | None = None
    area_id: str | None = None
    numeric_value: float | None = None
    profile_override: SensorProfileKind | None = None
    recent_transitions: tuple[EntityTransition, ...] = ()
    threshold_entered_utc: Mapping[str, datetime] = field(default_factory=dict)
    is_stale_unavailable: bool = False


@dataclass(frozen=True, slots=True)
class AreaSnapshot:
    """Immutable view of an HA Area's member entity IDs grouped by domain."""

    area_id: str
    name: str
    entities_by_domain: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(slots=True)
class _ThresholdSideState:
    matching: bool = False
    entered_utc: datetime | None = None


class ThresholdSideTracker:
    """Tracks which side of watched numeric/certainty thresholds values sit on.

    Prevents normal wattage or sensor jitter from resetting `for_minutes`
    timers or causing repeated threshold-crossing chatter.
    """

    def __init__(self) -> None:
        self._state: dict[tuple[str, str], _ThresholdSideState] = {}

    def update(
        self,
        subject_id: str,
        threshold_key: str,
        value: float | None,
        *,
        above: float | None = None,
        below: float | None = None,
        now_utc: datetime,
        hysteresis: float = 0.0,
        initial_entered_utc: datetime | None = None,
    ) -> datetime | None:
        """Update side state and return UTC entry timestamp if currently matching."""
        now = _ensure_utc(now_utc)
        hyst = max(0.0, float(hysteresis))
        key = (subject_id, threshold_key)
        st = self._state.get(key)

        if value is None or not _is_finite_number(value):
            self._state.pop(key, None)
            return None

        val = float(value)
        if st is not None and st.matching:
            still_ok = (above is None or val > above - hyst) and (
                below is None or val < below + hyst
            )
            if still_ok:
                return st.entered_utc
            self._state[key] = _ThresholdSideState(matching=False, entered_utc=None)
            return None

        entered = (above is None or val > above) and (below is None or val < below)
        if entered:
            entered_at = (
                min(now, _ensure_utc(initial_entered_utc))
                if st is None and initial_entered_utc is not None
                else now
            )
            self._state[key] = _ThresholdSideState(
                matching=True, entered_utc=entered_at
            )
            return entered_at
        self._state[key] = _ThresholdSideState(matching=False, entered_utc=None)
        return None

    def get_entered_utc(self, subject_id: str, threshold_key: str) -> datetime | None:
        """Return UTC timestamp when subject entered the matching side, if active."""
        st = self._state.get((subject_id, threshold_key))
        return st.entered_utc if (st is not None and st.matching) else None

    def snapshot_for_subject(self, subject_id: str) -> dict[str, datetime]:
        """Return `{threshold_key: entered_utc}` for all active thresholds of subject_id."""
        return {
            tkey: st.entered_utc
            for (sid, tkey), st in self._state.items()
            if sid == subject_id and st.matching and st.entered_utc is not None
        }

    def prune(self, active_keys: set[tuple[str, str]]) -> None:
        """Drop tracked entries not in `active_keys`."""
        for key in list(self._state):
            if key not in active_keys:
                del self._state[key]

    def drop(self, subject_id: str, threshold_key: str) -> None:
        """Remove a single tracked threshold entry (e.g. when installing a fresh watch)."""
        self._state.pop((subject_id, threshold_key), None)

    def clear(self) -> None:
        """Clear all tracked threshold states."""
        self._state.clear()


# ---------------------------------------------------------------------------
# Dual-Axis (0-100) Occupancy Certainty Scorer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CertaintyContribution:
    """Single explainable evidence item contributing to a space's certainty score."""

    source: str
    kind: str
    occupied: int
    unoccupied: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "kind": self.kind,
            "occupied": self.occupied,
            "unoccupied": self.unoccupied,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class SpaceCertainty:
    """Dual-axis 0-100 occupancy certainty scores for a single space."""

    occupied: int
    unoccupied: int
    contradiction: bool
    contributions: tuple[CertaintyContribution, ...] = ()

    def to_dict(self, *, include_contributions: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "occupied": self.occupied,
            "unoccupied": self.unoccupied,
            "contradiction": self.contradiction,
        }
        if include_contributions:
            data["contributions"] = [c.to_dict() for c in self.contributions]
        return data


# Step thresholds (in minutes) where each sensor archetype's certainty changes.
_CERTAINTY_STEP_MINUTES: dict[tuple[SensorProfileKind, bool], tuple[int, ...]] = {
    (SensorProfileKind.OCCUPANCY_SLOW, True): (45,),
    (SensorProfileKind.OCCUPANCY_SLOW, False): (5, 15),
    (SensorProfileKind.MOTION_PIR, True): (10,),
    (SensorProfileKind.MOTION_PIR, False): (5, 15, 30, 45),
    (SensorProfileKind.PRESENCE_MMWAVE, True): (),
    (SensorProfileKind.PRESENCE_MMWAVE, False): (3, 10),
    (SensorProfileKind.SUPPLEMENTAL, True): (),
    (SensorProfileKind.SUPPLEMENTAL, False): (),
}


def _score_sensor(
    snap: EntitySnapshot,
    profile: SensorProfileKind,
    elapsed_min: float,
) -> tuple[int, int, bool, str]:
    """Return (occupied_score, unoccupied_score, can_prove_vacancy, reason)."""
    active = is_entity_active(snap.entity_id, snap.state, snap.device_class)
    mins = int(elapsed_min)
    state_label = snap.state.strip().lower()

    if profile == SensorProfileKind.OCCUPANCY_SLOW:
        if active:
            score = 90 if elapsed_min >= 45 else 80
            return score, 0, True, f"{state_label} for {mins}m"
        unocc = 90 if elapsed_min >= 15 else (75 if elapsed_min >= 5 else 60)
        return 0, unocc, True, f"{state_label} for {mins}m"

    if profile == SensorProfileKind.MOTION_PIR:
        if active:
            score = 85 if elapsed_min >= 10 else 65
            return score, 0, True, f"{state_label} for {mins}m"
        if elapsed_min >= 45:
            unocc = 90
        elif elapsed_min >= 30:
            unocc = 80
        elif elapsed_min >= 15:
            unocc = 55
        elif elapsed_min >= 5:
            unocc = 20
        else:
            unocc = 0
        return 0, unocc, True, f"{state_label} for {mins}m"

    if profile == SensorProfileKind.PRESENCE_MMWAVE:
        if active:
            return 90, 0, True, f"{state_label} for {mins}m"
        unocc = 90 if elapsed_min >= 10 else (70 if elapsed_min >= 3 else 20)
        return 0, unocc, True, f"{state_label} for {mins}m"

    # SensorProfileKind.SUPPLEMENTAL: indicates presence when active, never proves vacancy
    if active:
        domain = _entity_domain(snap.entity_id)
        score = 75 if domain == Platform.MEDIA_PLAYER else 55
        return score, 0, False, f"{state_label} for {mins}m"
    return 0, 0, False, f"{state_label} for {mins}m"


def _noisy_or(scores: Sequence[int]) -> int:
    """Combine independent 0-100 positive evidence scores via noisy-OR."""
    if not scores:
        return 0
    miss_prob = 1.0
    for s in scores:
        clamped = max(0, min(100, int(s)))
        miss_prob *= 1.0 - (clamped / 100.0)
    return max(0, min(100, round((1.0 - miss_prob) * 100.0)))


def compute_space_certainty(
    sensor_snapshots: Sequence[EntitySnapshot],
    now_utc: datetime,
    *,
    alarm_state: str | None = None,
) -> SpaceCertainty:
    """Compute dual-axis (0-100) occupied/unoccupied certainty from live evidence."""
    now = _ensure_utc(now_utc)
    seen_ids: set[str] = set()
    contributions: list[CertaintyContribution] = []
    light_switch_occ: list[int] = []
    other_occ: list[int] = []
    vacancy_unocc: list[int] = []

    for snap in sensor_snapshots:
        if snap.entity_id in seen_ids:
            continue
        seen_ids.add(snap.entity_id)

        norm_state = snap.state.strip().lower()
        if norm_state in INVALID_ENTITY_STATES:
            continue

        profile = classify_entity_archetype(
            snap.entity_id, snap.device_class, snap.profile_override
        )
        if profile is None:
            continue

        elapsed_min = (
            max(0.0, (now - _ensure_utc(snap.last_changed_utc)).total_seconds() / 60.0)
            if snap.last_changed_utc is not None
            else 0.0
        )
        occ, unocc, can_prove_vacancy, reason = _score_sensor(
            snap, profile, elapsed_min
        )
        contributions.append(
            CertaintyContribution(
                source=snap.entity_id,
                kind=profile.value,
                occupied=occ,
                unoccupied=unocc,
                reason=reason,
            )
        )
        if occ > 0:
            if (
                profile == SensorProfileKind.SUPPLEMENTAL
                and _entity_domain(snap.entity_id) in _LIGHT_SWITCH_DOMAINS
            ):
                light_switch_occ.append(occ)
            else:
                other_occ.append(occ)
        if can_prove_vacancy:
            vacancy_unocc.append(unocc)

    combined_occ_inputs = list(other_occ)
    if light_switch_occ:
        combined_occ_inputs.append(
            min(_MAX_LIGHT_SWITCH_CERTAINTY, _noisy_or(light_switch_occ))
        )
    occupied = _noisy_or(combined_occ_inputs)
    # Every available vacancy-capable sensor must agree before unoccupied certainty rises
    unoccupied = min(vacancy_unocc) if vacancy_unocc else 0

    norm_alarm = (alarm_state or "").strip().lower()
    if norm_alarm in AWAY_ALARM_STATES:
        contributions.append(
            CertaintyContribution(
                source=CertaintySourceKind.ALARM.value,
                kind=CertaintySourceKind.ALARM.value,
                occupied=0,
                unoccupied=100,
                reason=f"alarm {norm_alarm}",
            )
        )
        unoccupied = 100

    contradiction = (
        occupied >= CERTAINTY_CONTRADICTION_THRESHOLD
        and unoccupied >= CERTAINTY_CONTRADICTION_THRESHOLD
    )
    return SpaceCertainty(
        occupied=occupied,
        unoccupied=unoccupied,
        contradiction=contradiction,
        contributions=tuple(contributions),
    )


def next_certainty_change_utc(
    sensor_snapshots: Sequence[EntitySnapshot],
    now_utc: datetime,
    *,
    axis: CertaintyAxis | None = None,
    alarm_state: str | None = None,
) -> datetime | None:
    """Return the earliest future UTC time when any sensor crosses a certainty step."""
    now = _ensure_utc(now_utc)
    if (
        axis == CertaintyAxis.UNOCCUPIED
        and (alarm_state or "").strip().lower() in AWAY_ALARM_STATES
    ):
        return None

    seen_ids: set[str] = set()
    earliest: datetime | None = None

    for snap in sensor_snapshots:
        if snap.entity_id in seen_ids:
            continue
        seen_ids.add(snap.entity_id)
        if snap.last_changed_utc is None:
            continue
        if snap.state.strip().lower() in INVALID_ENTITY_STATES:
            continue
        profile = classify_entity_archetype(
            snap.entity_id, snap.device_class, snap.profile_override
        )
        if profile is None:
            continue
        active = is_entity_active(snap.entity_id, snap.state, snap.device_class)
        if axis == CertaintyAxis.OCCUPIED and not active:
            continue
        if axis == CertaintyAxis.UNOCCUPIED and active:
            continue
        changed = _ensure_utc(snap.last_changed_utc)
        for step_min in _CERTAINTY_STEP_MINUTES.get((profile, active), ()):
            step_at = changed + timedelta(minutes=step_min)
            if step_at > now and (earliest is None or step_at < earliest):
                earliest = step_at
    return earliest


def _parse_snapshot_float(snap: EntitySnapshot) -> float | None:
    if snap.numeric_value is not None and _is_finite_number(snap.numeric_value):
        return float(snap.numeric_value)
    try:
        parsed = float(snap.state.strip())
    except (ValueError, AttributeError):
        return None
    return parsed if _is_finite_number(parsed) else None


def estimate_numeric_entered_utc(
    snap: EntitySnapshot,
    now_utc: datetime,
    *,
    above: float | None = None,
    below: float | None = None,
    history: Sequence[EntityTransition] | None = None,
) -> datetime | None:
    """Estimate earliest continuous UTC time `snap` stayed within `(above, below)`.

    Walks `history` (or `snap.recent_transitions`) backward while consecutive numeric
    values stayed strictly inside the threshold band, preventing newly installed
    numeric triggers on already-active sensors from resetting `for_minutes` to `now`.
    """
    if snap.state.strip().lower() in INVALID_ENTITY_STATES:
        return None
    val = _parse_snapshot_float(snap)
    if val is None:
        return None

    def _matches(v: float) -> bool:
        return (above is None or v > above) and (below is None or v < below)

    if not _matches(val):
        return None

    now = _ensure_utc(now_utc)
    earliest = (
        min(now, _ensure_utc(snap.last_changed_utc))
        if snap.last_changed_utc is not None
        else now
    )
    seq = history if history is not None else snap.recent_transitions
    for tr in reversed(seq):
        try:
            tr_val = float(tr.state.strip())
        except (ValueError, AttributeError):
            break
        if not _is_finite_number(tr_val) or not _matches(tr_val):
            break
        tr_at = _ensure_utc(tr.at_utc)
        if tr_at <= now:
            earliest = min(earliest, tr_at)
    return earliest


def estimate_certainty_entered_utc(
    sensor_snapshots: Sequence[EntitySnapshot],
    now_utc: datetime,
    *,
    axis: CertaintyAxis,
    above: float | None = None,
    below: float | None = None,
    alarm_state: str | None = None,
    alarm_last_changed_utc: datetime | None = None,
) -> datetime | None:
    """Back-calculate earliest continuous UTC time certainty satisfied `(above, below)`.

    Walks discrete certainty step boundaries backward from `now_utc` using each
    sensor's known `last_changed_utc` and `_CERTAINTY_STEP_MINUTES`:
    - `occupied > above` (unbounded above): monotonic in positive sensors, so sensors
      whose `last_changed_utc > t` are omitted at `t` (guaranteed lower bound).
    - `unoccupied > above`: bounded by `max(last_changed_utc)` of vacancy-capable
      sensors (or `alarm_last_changed_utc` when alarm is armed away).
    - `below is not None`: bounded by `max(last_changed_utc)` across contributing
      sensors so unknown earlier states cannot produce false positives.
    """
    now = _ensure_utc(now_utc)

    def _matches(score: int) -> bool:
        return (above is None or score > above) and (below is None or score < below)

    live_cert = compute_space_certainty(sensor_snapshots, now, alarm_state=alarm_state)
    live_score = (
        live_cert.occupied if axis == CertaintyAxis.OCCUPIED else live_cert.unoccupied
    )
    if not _matches(live_score):
        return None

    norm_alarm = (alarm_state or "").strip().lower()
    alarm_away = norm_alarm in AWAY_ALARM_STATES
    alarm_changed = (
        min(now, _ensure_utc(alarm_last_changed_utc))
        if alarm_last_changed_utc is not None
        else None
    )

    seen_ids: set[str] = set()
    valid_sensors: list[tuple[EntitySnapshot, SensorProfileKind, bool]] = []
    for snap in sensor_snapshots:
        if snap.entity_id in seen_ids:
            continue
        seen_ids.add(snap.entity_id)
        if snap.state.strip().lower() in INVALID_ENTITY_STATES:
            continue
        profile = classify_entity_archetype(
            snap.entity_id, snap.device_class, snap.profile_override
        )
        if profile is None:
            continue
        active = is_entity_active(snap.entity_id, snap.state, snap.device_class)
        valid_sensors.append((snap, profile, active))

    candidates: set[datetime] = {now}
    for snap, profile, active in valid_sensors:
        if snap.last_changed_utc is None:
            continue
        t0 = _ensure_utc(snap.last_changed_utc)
        if t0 <= now:
            candidates.add(t0)
            for step_min in _CERTAINTY_STEP_MINUTES.get((profile, active), ()):
                ts = t0 + timedelta(minutes=step_min)
                if ts <= now:
                    candidates.add(ts)
    if alarm_changed is not None and (
        alarm_away or (axis == CertaintyAxis.UNOCCUPIED and below is not None)
    ):
        candidates.add(alarm_changed)

    min_allowed_utc: datetime | None = None
    if below is not None:
        if any(s.last_changed_utc is None for s, _p, _a in valid_sensors):
            min_allowed_utc = now
        elif valid_sensors:
            min_allowed_utc = max(
                _ensure_utc(s.last_changed_utc)
                for s, _p, _a in valid_sensors
                if s.last_changed_utc is not None
            )
        if (
            axis == CertaintyAxis.UNOCCUPIED
            and not alarm_away
            and alarm_changed is not None
        ):
            min_allowed_utc = (
                max(min_allowed_utc, alarm_changed)
                if min_allowed_utc is not None
                else alarm_changed
            )
    elif axis == CertaintyAxis.UNOCCUPIED:
        vacancy_snaps = [
            s for s, p, _a in valid_sensors if p != SensorProfileKind.SUPPLEMENTAL
        ]
        if not vacancy_snaps or any(s.last_changed_utc is None for s in vacancy_snaps):
            sensor_min = now
        else:
            sensor_min = max(
                _ensure_utc(s.last_changed_utc)
                for s in vacancy_snaps
                if s.last_changed_utc is not None
            )
        if alarm_away and alarm_changed is not None:
            min_allowed_utc = min(sensor_min, alarm_changed)
        else:
            min_allowed_utc = sensor_min

    earliest_matching = now
    for t in sorted(candidates, reverse=True):
        if min_allowed_utc is not None and t < min_allowed_utc:
            break
        if axis == CertaintyAxis.OCCUPIED and below is None:
            sub_snaps = [
                s
                for s, _p, _a in valid_sensors
                if s.last_changed_utc is not None
                and _ensure_utc(s.last_changed_utc) <= t
            ]
        else:
            sub_snaps = [s for s, _p, _a in valid_sensors]
        eff_alarm = (
            alarm_state
            if (
                alarm_away
                and (t == now if alarm_changed is None else alarm_changed <= t)
            )
            else None
        )
        cert_t = compute_space_certainty(sub_snaps, t, alarm_state=eff_alarm)
        score_t = (
            cert_t.occupied if axis == CertaintyAxis.OCCUPIED else cert_t.unoccupied
        )
        if _matches(score_t):
            earliest_matching = t
        else:
            break
    return earliest_matching


# ---------------------------------------------------------------------------
# Ephemeral Watch Triggers & Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EntityTrigger:
    """Wake when an entity matches `states` and/or avoids `not_states` for `for_minutes`."""

    entity_id: str
    states: tuple[str, ...] = ()
    not_states: tuple[str, ...] = ()
    for_minutes: float = 0.0
    kind: WatchTriggerKind = WatchTriggerKind.ENTITY

    def describe(self) -> str:
        parts: list[str] = []
        if self.states:
            parts.append(
                f"== {self.states[0]}"
                if len(self.states) == 1
                else f"in {list(self.states)}"
            )
        if self.not_states:
            parts.append(
                f"!= {self.not_states[0]}"
                if len(self.not_states) == 1
                else f"not in {list(self.not_states)}"
            )
        suffix = f" for {self.for_minutes:g}m" if self.for_minutes > 0 else ""
        return f"{self.entity_id} {' and '.join(parts)}{suffix}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"entity": self.entity_id}
        if self.states:
            out["state"] = (
                self.states[0] if len(self.states) == 1 else list(self.states)
            )
        if self.not_states:
            out["not_state"] = (
                self.not_states[0]
                if len(self.not_states) == 1
                else list(self.not_states)
            )
        if self.for_minutes > 0:
            out["for_minutes"] = self.for_minutes
        return out


@dataclass(frozen=True, slots=True)
class AreaTrigger:
    """Wake when entities of `domain` in an HA Area satisfy `any_on` or `all_off`."""

    area_id: str
    domain: str
    condition: AreaCondition
    exclude: tuple[str, ...] = ()
    for_minutes: float = 0.0
    kind: WatchTriggerKind = WatchTriggerKind.AREA

    def describe(self) -> str:
        suffix = f" for {self.for_minutes:g}m" if self.for_minutes > 0 else ""
        return f"area:{self.area_id} ({self.domain}) {self.condition.value}{suffix}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "area": self.area_id,
            "domain": self.domain,
            "condition": self.condition.value,
        }
        if self.exclude:
            out["exclude"] = list(self.exclude)
        if self.for_minutes > 0:
            out["for_minutes"] = self.for_minutes
        return out


@dataclass(frozen=True, slots=True)
class NumericTrigger:
    """Wake when a numeric entity stays above/below threshold(s) for `for_minutes`."""

    entity_id: str
    above: float | None = None
    below: float | None = None
    for_minutes: float = 0.0
    kind: WatchTriggerKind = WatchTriggerKind.NUMERIC

    @property
    def threshold_key(self) -> str:
        return numeric_threshold_key(self.above, self.below)

    def describe(self) -> str:
        parts: list[str] = []
        if self.above is not None:
            parts.append(f"> {self.above:g}")
        if self.below is not None:
            parts.append(f"< {self.below:g}")
        suffix = f" for {self.for_minutes:g}m" if self.for_minutes > 0 else ""
        return f"{self.entity_id} {' and '.join(parts)}{suffix}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"entity": self.entity_id}
        if self.above is not None:
            out["above"] = self.above
        if self.below is not None:
            out["below"] = self.below
        if self.for_minutes > 0:
            out["for_minutes"] = self.for_minutes
        return out


@dataclass(frozen=True, slots=True)
class CertaintyTrigger:
    """Wake when a space's occupied or unoccupied certainty crosses threshold(s)."""

    axis: CertaintyAxis
    above: float | None = None
    below: float | None = None
    for_minutes: float = 0.0
    kind: WatchTriggerKind = WatchTriggerKind.CERTAINTY

    @property
    def threshold_key(self) -> str:
        return certainty_threshold_key(self.axis, self.above, self.below)

    def describe(self) -> str:
        parts: list[str] = []
        if self.above is not None:
            parts.append(f"> {self.above:g}")
        if self.below is not None:
            parts.append(f"< {self.below:g}")
        suffix = f" for {self.for_minutes:g}m" if self.for_minutes > 0 else ""
        return f"certainty.{self.axis.value} {' and '.join(parts)}{suffix}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"certainty": self.axis.value}
        if self.above is not None:
            out["above"] = self.above
        if self.below is not None:
            out["below"] = self.below
        if self.for_minutes > 0:
            out["for_minutes"] = self.for_minutes
        return out


LeafTrigger = EntityTrigger | AreaTrigger | NumericTrigger | CertaintyTrigger


@dataclass(frozen=True, slots=True)
class AllOfTrigger:
    """Flat conjunction of 2-4 leaf triggers (no nested all_of)."""

    leaves: tuple[LeafTrigger, ...]
    kind: WatchTriggerKind = WatchTriggerKind.ALL_OF

    def describe(self) -> str:
        return " AND ".join(leaf.describe() for leaf in self.leaves)

    def to_dict(self) -> dict[str, Any]:
        return {"all_of": [leaf.to_dict() for leaf in self.leaves]}


WatchTrigger = LeafTrigger | AllOfTrigger


@dataclass(frozen=True, slots=True)
class SpaceWatch:
    """Ephemeral per-space wake delegation ("stay the course / wake me when...")."""

    space_id: str
    triggers: tuple[WatchTrigger, ...]
    recheck_at_utc: datetime
    watching_summary: str
    is_default: bool = False
    is_safety_ceiling: bool = False
    created_at_utc: datetime | None = None

    def iter_leaves(self) -> tuple[LeafTrigger, ...]:
        """Flatten all top-level and `all_of` leaf triggers."""
        leaves: list[LeafTrigger] = []
        for trig in self.triggers:
            if isinstance(trig, AllOfTrigger):
                leaves.extend(trig.leaves)
            else:
                leaves.append(trig)
        return tuple(leaves)

    def referenced_entities(self) -> set[str]:
        """Return all concrete entity_ids referenced directly by triggers."""
        entities: set[str] = set()
        for leaf in self.iter_leaves():
            if isinstance(leaf, (EntityTrigger, NumericTrigger)):
                entities.add(leaf.entity_id)
        return entities

    def referenced_areas(self) -> list[AreaTrigger]:
        """Return all AreaTrigger leaves referenced by this watch."""
        return [leaf for leaf in self.iter_leaves() if isinstance(leaf, AreaTrigger)]

    def referenced_numeric_triggers(self) -> list[NumericTrigger]:
        """Return all NumericTrigger leaves referenced by this watch."""
        return [leaf for leaf in self.iter_leaves() if isinstance(leaf, NumericTrigger)]

    def referenced_certainty_triggers(self) -> list[CertaintyTrigger]:
        """Return all CertaintyTrigger leaves referenced by this watch."""
        return [
            leaf for leaf in self.iter_leaves() if isinstance(leaf, CertaintyTrigger)
        ]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "space_id": self.space_id,
            "watching_summary": self.watching_summary,
            "recheck_at_utc": _ensure_utc(self.recheck_at_utc).isoformat(),
            "trigger_count": len(self.triggers),
            "triggers": [t.to_dict() for t in self.triggers],
            "is_default": self.is_default,
            "is_safety_ceiling": self.is_safety_ceiling,
        }
        if self.created_at_utc is not None:
            out["created_at_utc"] = _ensure_utc(self.created_at_utc).isoformat()
        return out


@dataclass(frozen=True, slots=True)
class WatchParseResult:
    """Result of fail-open parsing and validating an AI-emitted space watch."""

    watch: SpaceWatch
    warnings: tuple[str, ...] = ()
    used_fallback: bool = False


@dataclass(frozen=True, slots=True)
class WatchEvaluationContext:
    """Live UTC state snapshot passed into `evaluate_watch`."""

    entities: Mapping[str, EntitySnapshot]
    areas: Mapping[str, AreaSnapshot] = field(default_factory=dict)
    certainty: SpaceCertainty | None = None
    certainty_sensors: Sequence[EntitySnapshot] = ()
    certainty_entered_utc: Mapping[str, datetime] = field(default_factory=dict)
    alarm_state: str | None = None


@dataclass(frozen=True, slots=True)
class WatchDecision:
    """Outcome of evaluating a SpaceWatch against live snapshots."""

    should_wake: bool
    reason: WatchWakeReason | None = None
    matched_trigger: str | None = None
    next_check_utc: datetime | None = None


# ---------------------------------------------------------------------------
# Fail-Open Parser & Validator
# ---------------------------------------------------------------------------


def _parse_for_minutes(
    raw: Any, label: str, warnings: list[str], *, strict: bool = False
) -> float | None:
    if raw is None:
        return 0.0
    if not _is_finite_number(raw):
        warnings.append(
            f"{label}: invalid for_minutes {raw!r}"
            if strict
            else f"{label}: invalid for_minutes {raw!r}; dropped trigger"
        )
        return None
    val = float(raw)
    if val < 0:
        warnings.append(
            f"{label}: negative for_minutes {val:g}"
            if strict
            else f"{label}: negative for_minutes {val:g}; dropped trigger"
        )
        return None
    if val > MAX_WATCH_FOR_MINUTES:
        if strict:
            warnings.append(
                f"{label}: for_minutes {val:g} exceeds maximum {MAX_WATCH_FOR_MINUTES}m"
            )
            return None
        warnings.append(
            f"{label}: for_minutes {val:g} capped to {MAX_WATCH_FOR_MINUTES}m"
        )
        return float(MAX_WATCH_FOR_MINUTES)
    return val


def _parse_state_list(raw: Any) -> tuple[str, ...] | None:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        return (cleaned,) if cleaned else None
    if isinstance(raw, list):
        items = [
            str(x).strip().lower() for x in raw if isinstance(x, str) and x.strip()
        ]
        if len(items) == len(raw) and items:
            return tuple(dict.fromkeys(items))
    return None


MembershipCheck = Collection[str] | Callable[[str], bool]


def _to_predicate(source: MembershipCheck) -> Callable[[str], bool]:
    """Normalize a collection or O(1) callable predicate into a lookup function."""
    if callable(source):
        return source
    return lambda item: item in source


def _parse_leaf_trigger(
    raw: Any,
    label: str,
    known_entities: MembershipCheck,
    known_areas: MembershipCheck,
    warnings: list[str],
    *,
    strict: bool = False,
) -> LeafTrigger | None:
    has_entity_fn = _to_predicate(known_entities)
    has_area_fn = _to_predicate(known_areas)
    if not isinstance(raw, dict):
        warnings.append(f"{label}: trigger must be an object")
        return None

    if raw.get("all_of") is not None:
        warnings.append(f"{label}: nested all_of is not allowed")
        return None

    has_area = raw.get("area") is not None
    has_certainty = raw.get("certainty") is not None
    has_entity = raw.get("entity") is not None
    kind_count = int(has_area) + int(has_certainty) + int(has_entity)
    if kind_count != 1:
        warnings.append(
            f"{label}: trigger must specify exactly one of 'entity', 'area', or 'certainty'"
        )
        return None

    for_min = _parse_for_minutes(raw.get("for_minutes"), label, warnings, strict=strict)
    if for_min is None:
        return None

    # 1. Area trigger
    if has_area:
        area_id = str(raw.get("area") or "").strip()
        if area_id and not has_area_fn(area_id) and has_area_fn(area_id.lower()):
            area_id = area_id.lower()
        if not area_id or not has_area_fn(area_id):
            warnings.append(f"{label}: unknown area {area_id!r}")
            return None
        domain = str(raw.get("domain") or "").strip().lower()
        if domain not in WATCHABLE_AREA_DOMAINS:
            warnings.append(
                f"{label}: unsupported area domain {domain!r} (allowed: {sorted(WATCHABLE_AREA_DOMAINS)})"
            )
            return None
        raw_cond = str(raw.get("condition") or "").strip().lower()
        try:
            cond = AreaCondition(raw_cond)
        except ValueError:
            allowed_conds = ", ".join(c.value for c in AreaCondition)
            warnings.append(
                f"{label}: invalid area condition {raw_cond!r} (allowed: {allowed_conds})"
            )
            return None
        excludes: list[str] = []
        raw_excl = raw.get("exclude")
        if raw_excl is not None:
            if not isinstance(raw_excl, list):
                warnings.append(f"{label}: 'exclude' must be a list of entity_ids")
                return None
            for item in raw_excl:
                eid = str(item or "").strip().lower()
                if not eid or not has_entity_fn(eid):
                    if strict:
                        warnings.append(f"{label}: unknown excluded entity {item!r}")
                    else:
                        warnings.append(
                            f"{label}: ignored unknown excluded entity {item!r}"
                        )
                    continue
                if eid not in excludes:
                    excludes.append(eid)
        return AreaTrigger(
            area_id=area_id,
            domain=domain,
            condition=cond,
            exclude=tuple(excludes),
            for_minutes=for_min,
        )

    # 2. Certainty trigger
    if has_certainty:
        raw_axis = str(raw.get("certainty") or "").strip().lower()
        try:
            axis = CertaintyAxis(raw_axis)
        except ValueError:
            allowed_axes = ", ".join(a.value for a in CertaintyAxis)
            warnings.append(
                f"{label}: invalid certainty axis {raw_axis!r} (allowed: {allowed_axes})"
            )
            return None
        above = raw.get("above")
        below = raw.get("below")
        if above is None and below is None:
            warnings.append(
                f"{label}: certainty trigger requires 'above' and/or 'below'"
            )
            return None
        above_f: float | None = None
        below_f: float | None = None
        if above is not None:
            if not _is_finite_number(above) or not (0.0 <= float(above) < 100.0):
                warnings.append(f"{label}: certainty 'above' must be in [0, 100)")
                return None
            above_f = float(above)
        if below is not None:
            if not _is_finite_number(below) or not (0.0 < float(below) <= 100.0):
                warnings.append(f"{label}: certainty 'below' must be in (0, 100]")
                return None
            below_f = float(below)
        if (
            above_f is not None
            and below_f is not None
            and (above_f >= below_f or math.floor(above_f) + 1 >= math.ceil(below_f))
        ):
            warnings.append(
                f"{label}: certainty band ({above_f:g}, {below_f:g}) matches no integer score"
            )
            return None
        return CertaintyTrigger(
            axis=axis, above=above_f, below=below_f, for_minutes=for_min
        )

    # 3. Entity or Numeric trigger
    entity_id = str(raw.get("entity") or "").strip().lower()
    if not entity_id or not has_entity_fn(entity_id):
        warnings.append(f"{label}: unknown entity {entity_id!r}")
        return None

    has_numeric = raw.get("above") is not None or raw.get("below") is not None
    has_state = raw.get("state") is not None or raw.get("not_state") is not None
    if has_numeric and has_state:
        warnings.append(
            f"{label}: entity trigger cannot mix 'state'/'not_state' with 'above'/'below'"
        )
        return None

    if has_numeric:
        above = raw.get("above")
        below = raw.get("below")
        above_f = None
        below_f = None
        if above is not None:
            if not _is_finite_number(above):
                warnings.append(f"{label}: invalid numeric 'above' {above!r}")
                return None
            above_f = float(above)
        if below is not None:
            if not _is_finite_number(below):
                warnings.append(f"{label}: invalid numeric 'below' {below!r}")
                return None
            below_f = float(below)
        if above_f is not None and below_f is not None and above_f >= below_f:
            warnings.append(
                f"{label}: numeric 'above' ({above_f:g}) must be < 'below' ({below_f:g})"
            )
            return None
        return NumericTrigger(
            entity_id=entity_id, above=above_f, below=below_f, for_minutes=for_min
        )

    if not has_state:
        warnings.append(
            f"{label}: entity trigger requires 'state', 'not_state', 'above', or 'below'"
        )
        return None

    states: tuple[str, ...] = ()
    not_states: tuple[str, ...] = ()
    if raw.get("state") is not None:
        parsed_s = _parse_state_list(raw["state"])
        if parsed_s is None:
            warnings.append(f"{label}: invalid 'state' {raw['state']!r}")
            return None
        if any(s in INVALID_ENTITY_STATES for s in parsed_s):
            warnings.append(f"{label}: 'state' cannot match unavailable/unknown states")
            return None
        states = parsed_s
    if raw.get("not_state") is not None:
        parsed_ns = _parse_state_list(raw["not_state"])
        if parsed_ns is None:
            warnings.append(f"{label}: invalid 'not_state' {raw['not_state']!r}")
            return None
        not_states = parsed_ns
    if states and not_states and (set(states) & set(not_states)):
        warnings.append(
            f"{label}: 'state' and 'not_state' overlap ({sorted(set(states) & set(not_states))})"
        )
        return None
    return EntityTrigger(
        entity_id=entity_id,
        states=states,
        not_states=not_states,
        for_minutes=for_min,
    )


def _compute_safety_recheck(
    now_utc: datetime, next_boundary_utc: datetime | None
) -> datetime:
    """Compute default safety-net recheck timestamp clamped to DEFAULT_WATCH_TTL."""
    ceiling = now_utc + DEFAULT_WATCH_TTL
    if next_boundary_utc is not None:
        bnd = _ensure_utc(next_boundary_utc)
        if bnd >= now_utc + MIN_WATCH_RECHECK:
            return min(bnd, ceiling)
    return ceiling


def _build_fallback_watch(
    space_id: str,
    default_watch: SpaceWatch,
    now_utc: datetime,
    next_boundary_utc: datetime | None,
) -> SpaceWatch:
    """Create a fresh fail-open default watch anchored to a safety-ceiling lease."""
    return SpaceWatch(
        space_id=space_id,
        triggers=default_watch.triggers,
        recheck_at_utc=_compute_safety_recheck(now_utc, next_boundary_utc),
        watching_summary=default_watch.watching_summary,
        is_default=True,
        is_safety_ceiling=True,
        created_at_utc=now_utc,
    )


def _parse_trigger_item(
    raw_trig: Any,
    label: str,
    known_entities: MembershipCheck,
    known_areas: MembershipCheck,
    warnings: list[str],
    *,
    strict: bool = False,
) -> WatchTrigger | None:
    """Parse a single top-level trigger (either `all_of` or a leaf trigger)."""
    if isinstance(raw_trig, dict) and raw_trig.get("all_of") is not None:
        if raw_trig.get("for_minutes") is not None:
            warnings.append(
                f"{label}: 'for_minutes' must be placed on leaf triggers inside 'all_of', not on 'all_of' itself"
            )
            return None
        if any(raw_trig.get(k) is not None for k in ("entity", "area", "certainty")):
            warnings.append(
                f"{label}: 'all_of' cannot be combined with top-level 'entity', 'area', or 'certainty'"
            )
            return None
        raw_leaves = raw_trig.get("all_of")
        if not isinstance(raw_leaves, list) or not (
            2 <= len(raw_leaves) <= MAX_ALL_OF_LEAVES
        ):
            warnings.append(
                f"{label}: 'all_of' must contain 2..{MAX_ALL_OF_LEAVES} leaf triggers"
            )
            return None
        parsed_leaves: list[LeafTrigger] = []
        all_valid = True
        for leaf_idx, raw_leaf in enumerate(raw_leaves):
            leaf = _parse_leaf_trigger(
                raw_leaf,
                f"{label}.all_of[{leaf_idx}]",
                known_entities,
                known_areas,
                warnings,
                strict=strict,
            )
            if leaf is None:
                all_valid = False
            else:
                parsed_leaves.append(leaf)
        return AllOfTrigger(leaves=tuple(parsed_leaves)) if all_valid else None

    return _parse_leaf_trigger(
        raw_trig, label, known_entities, known_areas, warnings, strict=strict
    )


def parse_space_watch(
    raw_watch: Any,
    *,
    space_id: str,
    now_utc: datetime,
    known_entities: MembershipCheck,
    known_areas: MembershipCheck,
    default_watch: SpaceWatch,
    next_boundary_utc: datetime | None = None,
) -> WatchParseResult:
    """Fail-open parser/validator for an AI-emitted per-space ephemeral watch.

    Returns `(watch, warnings, used_fallback)` where `warnings` are stored for
    the next AI prompt back-channel so the model self-corrects malformed watches.
    """
    now = _ensure_utc(now_utc)
    if raw_watch is None:
        return WatchParseResult(
            watch=_build_fallback_watch(
                space_id, default_watch, now, next_boundary_utc
            ),
            warnings=(),
            used_fallback=True,
        )
    if not isinstance(raw_watch, dict):
        return WatchParseResult(
            watch=_build_fallback_watch(
                space_id, default_watch, now, next_boundary_utc
            ),
            warnings=("watch must be a JSON object; reverted to default watch",),
            used_fallback=True,
        )

    warnings: list[str] = []

    # 1. Parse and clamp optional recheck_at (omitted/null -> silent safety ceiling)
    raw_recheck = raw_watch.get("recheck_at")
    recheck_at_utc: datetime | None = None
    is_safety_ceiling = False
    explicit_recheck_valid = False

    if raw_recheck is not None:
        if not isinstance(raw_recheck, str) or not raw_recheck.strip():
            warnings.append(f"recheck_at {raw_recheck!r} must be an ISO-8601 string")
        else:
            try:
                parsed_dt = datetime.fromisoformat(raw_recheck.strip())
            except ValueError:
                warnings.append(f"recheck_at {raw_recheck!r} is not valid ISO-8601")
            else:
                if parsed_dt.tzinfo is None:
                    warnings.append(
                        f"recheck_at {raw_recheck!r} must include a timezone offset or 'Z'"
                    )
                else:
                    parsed_utc = parsed_dt.astimezone(UTC)
                    if parsed_utc < now:
                        warnings.append(
                            f"recheck_at {raw_recheck!r} is in the past; using safety ceiling"
                        )
                    elif parsed_utc < now + MIN_WATCH_RECHECK:
                        warnings.append(
                            f"recheck_at {raw_recheck!r} was <1m ahead; clamped to +1m"
                        )
                        recheck_at_utc = now + MIN_WATCH_RECHECK
                        is_safety_ceiling = False
                        explicit_recheck_valid = True
                    elif parsed_utc > now + MAX_WATCH_TTL:
                        warnings.append(
                            f"recheck_at {raw_recheck!r} exceeded max {int(MAX_WATCH_TTL.total_seconds() // 3600)}h TTL; capped"
                        )
                        recheck_at_utc = now + MAX_WATCH_TTL
                        is_safety_ceiling = True
                        explicit_recheck_valid = True
                    else:
                        recheck_at_utc = parsed_utc
                        is_safety_ceiling = False
                        explicit_recheck_valid = True

    if recheck_at_utc is None:
        recheck_at_utc = _compute_safety_recheck(now, next_boundary_utc)
        is_safety_ceiling = True

    # 2. Parse triggers
    raw_triggers = raw_watch.get("triggers")
    valid_triggers: list[WatchTrigger] = []
    submitted_non_empty = False

    if raw_triggers is None:
        warnings.append("watch omitted 'triggers'; reverted to default watch triggers")
        return WatchParseResult(
            watch=_build_fallback_watch(
                space_id, default_watch, now, next_boundary_utc
            ),
            warnings=tuple(warnings),
            used_fallback=True,
        )

    if not isinstance(raw_triggers, list):
        warnings.append("watch 'triggers' must be a list; reverted to default watch")
        return WatchParseResult(
            watch=_build_fallback_watch(
                space_id, default_watch, now, next_boundary_utc
            ),
            warnings=tuple(warnings),
            used_fallback=True,
        )

    submitted_non_empty = len(raw_triggers) > 0
    if len(raw_triggers) > MAX_WATCH_TRIGGERS:
        warnings.append(
            f"watch had {len(raw_triggers)} triggers; truncated to {MAX_WATCH_TRIGGERS}"
        )
        raw_triggers = raw_triggers[:MAX_WATCH_TRIGGERS]

    for idx, raw_trig in enumerate(raw_triggers):
        parsed_trig = _parse_trigger_item(
            raw_trig, f"triggers[{idx}]", known_entities, known_areas, warnings
        )
        if parsed_trig is not None:
            valid_triggers.append(parsed_trig)

    # Fail-open guard: if AI tried to specify triggers and ALL were invalid,
    # fall back to default watch triggers so the space is never silently deaf.
    if submitted_non_empty and not valid_triggers:
        warnings.append(
            "all watch triggers were invalid; reverted to default watch triggers"
        )
        return WatchParseResult(
            watch=_build_fallback_watch(
                space_id, default_watch, now, next_boundary_utc
            ),
            warnings=tuple(warnings),
            used_fallback=True,
        )

    # Intentional empty triggers (`triggers: []`) is valid with either an explicit
    # recheck_at or omitted/null recheck_at (silent safety-ceiling hold); only fail open
    # when an explicit non-null recheck_at failed validation alongside empty triggers.
    if (
        not submitted_non_empty
        and raw_recheck is not None
        and not explicit_recheck_valid
    ):
        warnings.append(
            "empty triggers with invalid recheck_at; reverted to default watch triggers"
        )
        return WatchParseResult(
            watch=_build_fallback_watch(
                space_id, default_watch, now, next_boundary_utc
            ),
            warnings=tuple(warnings),
            used_fallback=True,
        )

    raw_summary = raw_watch.get("watching_summary")
    summary = (
        str(raw_summary).strip()[:_MAX_SUMMARY_LEN]
        if isinstance(raw_summary, str) and raw_summary.strip()
        else (
            (
                "Quiet hold (safety ceiling)."
                if is_safety_ceiling
                else f"Quiet hold until {recheck_at_utc.strftime('%H:%M UTC')}"
            )
            if not valid_triggers
            else (
                f"Watching {len(valid_triggers)} condition(s)"
                if is_safety_ceiling
                else f"Watching {len(valid_triggers)} condition(s) until {recheck_at_utc.strftime('%H:%M UTC')}"
            )
        )
    )

    return WatchParseResult(
        watch=SpaceWatch(
            space_id=space_id,
            triggers=tuple(valid_triggers),
            recheck_at_utc=recheck_at_utc,
            watching_summary=summary,
            is_default=False,
            is_safety_ceiling=is_safety_ceiling,
            created_at_utc=now,
        ),
        warnings=tuple(warnings),
        used_fallback=False,
    )


def _is_valid_entity_id_syntax(entity_id: str) -> bool:
    if "." not in entity_id:
        return False
    domain, obj = entity_id.split(".", 1)
    return bool(domain.strip()) and bool(obj.strip())


def deserialize_persisted_watch(
    raw: Any,
    *,
    space_id: str,
    known_entities: MembershipCheck | None = None,
    known_areas: MembershipCheck | None = None,
) -> SpaceWatch | None:
    """Restore a previously persisted `SpaceWatch` verbatim (preserving past recheck_at).

    When `known_entities` / `known_areas` are omitted (e.g. during early HA boot
    before all integrations finish registering), validates canonical ID syntax only
    so watches referencing slow-booting integrations are never dropped on startup.
    """
    if not isinstance(raw, dict):
        return None
    raw_recheck = raw.get("recheck_at_utc")
    if not isinstance(raw_recheck, str) or not raw_recheck.strip():
        return None
    try:
        recheck_dt = datetime.fromisoformat(raw_recheck.strip())
    except ValueError:
        return None
    if recheck_dt.tzinfo is None:
        return None
    recheck_utc = recheck_dt.astimezone(UTC)

    created_utc: datetime | None = None
    raw_created = raw.get("created_at_utc")
    if isinstance(raw_created, str) and raw_created.strip():
        try:
            parsed_created = datetime.fromisoformat(raw_created.strip())
        except ValueError:
            parsed_created = None
        if parsed_created is not None and parsed_created.tzinfo is not None:
            created_utc = parsed_created.astimezone(UTC)

    raw_triggers = raw.get("triggers")
    if not isinstance(raw_triggers, list):
        return None

    entity_check: MembershipCheck = (
        known_entities if known_entities is not None else _is_valid_entity_id_syntax
    )
    area_check: MembershipCheck = (
        known_areas if known_areas is not None else (lambda aid: bool(str(aid).strip()))
    )
    warnings: list[str] = []
    triggers: list[WatchTrigger] = []
    for idx, raw_trig in enumerate(raw_triggers[:MAX_WATCH_TRIGGERS]):
        parsed = _parse_trigger_item(
            raw_trig, f"triggers[{idx}]", entity_check, area_check, warnings
        )
        if parsed is not None:
            triggers.append(parsed)
    if raw_triggers and not triggers:
        return None

    raw_summary = raw.get("watching_summary")
    summary = (
        str(raw_summary).strip()[:_MAX_SUMMARY_LEN]
        if isinstance(raw_summary, str) and raw_summary.strip()
        else f"Restored watch ({len(triggers)} trigger(s))."
    )
    return SpaceWatch(
        space_id=space_id,
        triggers=tuple(triggers),
        recheck_at_utc=recheck_utc,
        watching_summary=summary,
        is_default=bool(raw.get("is_default", False)),
        is_safety_ceiling=bool(raw.get("is_safety_ceiling", False)),
        created_at_utc=created_utc,
    )


# ---------------------------------------------------------------------------
# Pure Watch Evaluator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _LeafEval:
    matched: bool
    ready_at_utc: datetime | None = None
    is_certainty_step: bool = False


def _eval_for_minutes(
    since_utc: datetime | None, for_minutes: float, now_utc: datetime
) -> _LeafEval:
    """Evaluate whether a condition holding since `since_utc` met `for_minutes`."""
    if for_minutes <= 0:
        return _LeafEval(matched=True)
    if since_utc is None:
        return _LeafEval(
            matched=False, ready_at_utc=now_utc + timedelta(minutes=for_minutes)
        )
    ready_at = _ensure_utc(since_utc) + timedelta(minutes=for_minutes)
    if now_utc >= ready_at:
        return _LeafEval(matched=True)
    return _LeafEval(matched=False, ready_at_utc=ready_at)


def _eval_leaf(
    leaf: LeafTrigger, ctx: WatchEvaluationContext, now_utc: datetime
) -> _LeafEval:
    if isinstance(leaf, EntityTrigger):
        snap = ctx.entities.get(leaf.entity_id)
        if snap is None:
            return _LeafEval(matched=False)
        norm = snap.state.strip().lower()
        if norm in INVALID_ENTITY_STATES:
            return _LeafEval(matched=False)
        if leaf.states and norm not in leaf.states:
            return _LeafEval(matched=False)
        if leaf.not_states and norm in leaf.not_states:
            return _LeafEval(matched=False)
        return _eval_for_minutes(snap.last_changed_utc, leaf.for_minutes, now_utc)

    if isinstance(leaf, AreaTrigger):
        area = ctx.areas.get(leaf.area_id)
        if area is None:
            return _LeafEval(matched=False)
        excluded = set(leaf.exclude)
        member_ids = [
            eid
            for eid in area.entities_by_domain.get(leaf.domain, ())
            if eid not in excluded
        ]
        available: list[EntitySnapshot] = []
        active: list[EntitySnapshot] = []
        for eid in member_ids:
            snap = ctx.entities.get(eid)
            if snap is None or snap.state.strip().lower() in INVALID_ENTITY_STATES:
                continue
            available.append(snap)
            if is_entity_active(eid, snap.state, snap.device_class):
                active.append(snap)

        if not available:
            return _LeafEval(matched=False)

        if leaf.condition == AreaCondition.ANY_ON:
            if not active:
                return _LeafEval(matched=False)
            changed_times = [
                _ensure_utc(s.last_changed_utc)
                for s in active
                if s.last_changed_utc is not None
            ]
            since = min(changed_times) if changed_times else None
            return _eval_for_minutes(since, leaf.for_minutes, now_utc)

        # AreaCondition.ALL_OFF
        if active:
            return _LeafEval(matched=False)
        changed_times = [
            _ensure_utc(s.last_changed_utc)
            for s in available
            if s.last_changed_utc is not None
        ]
        # Every available entity must have a known off timestamp to satisfy for_minutes
        since = max(changed_times) if len(changed_times) == len(available) else None
        return _eval_for_minutes(since, leaf.for_minutes, now_utc)

    if isinstance(leaf, NumericTrigger):
        snap = ctx.entities.get(leaf.entity_id)
        if snap is None or snap.state.strip().lower() in INVALID_ENTITY_STATES:
            return _LeafEval(matched=False)
        val: float | None = snap.numeric_value
        if val is None:
            try:
                parsed_num = float(snap.state.strip())
            except ValueError:
                parsed_num = None
            if parsed_num is not None and math.isfinite(parsed_num):
                val = parsed_num
        if val is None or not _is_finite_number(val):
            return _LeafEval(matched=False)
        entered = snap.threshold_entered_utc.get(leaf.threshold_key)
        if entered is not None:
            return _eval_for_minutes(entered, leaf.for_minutes, now_utc)
        matches = (leaf.above is None or val > leaf.above) and (
            leaf.below is None or val < leaf.below
        )
        if not matches:
            return _LeafEval(matched=False)
        return _eval_for_minutes(snap.last_changed_utc, leaf.for_minutes, now_utc)

    # CertaintyTrigger (strictly gated on live `matches`; caller updates ThresholdSideTracker first)
    certainty = ctx.certainty
    if certainty is None:
        certainty = compute_space_certainty(
            ctx.certainty_sensors, now_utc, alarm_state=ctx.alarm_state
        )
    score = (
        certainty.occupied
        if leaf.axis == CertaintyAxis.OCCUPIED
        else certainty.unoccupied
    )
    matches = (leaf.above is None or score > leaf.above) and (
        leaf.below is None or score < leaf.below
    )
    if matches:
        entered = ctx.certainty_entered_utc.get(leaf.threshold_key)
        return _eval_for_minutes(entered, leaf.for_minutes, now_utc)

    next_step = next_certainty_change_utc(
        ctx.certainty_sensors,
        now_utc,
        axis=leaf.axis,
        alarm_state=ctx.alarm_state,
    )
    if next_step is not None:
        return _LeafEval(matched=False, ready_at_utc=next_step, is_certainty_step=True)
    return _LeafEval(matched=False)


def evaluate_watch(
    watch: SpaceWatch,
    ctx: WatchEvaluationContext,
    now_utc: datetime,
) -> WatchDecision:
    """Evaluate a SpaceWatch against live UTC state and compute exact next check time.

    Callers tracking `for_minutes` on `NumericTrigger` or `CertaintyTrigger` must
    refresh `ThresholdSideTracker` before calling `evaluate_watch`.
    """
    now = _ensure_utc(now_utc)
    recheck_at = _ensure_utc(watch.recheck_at_utc)
    pending_times: list[datetime] = []

    for trig in watch.triggers:
        if isinstance(trig, AllOfTrigger):
            if not trig.leaves:
                continue
            leaf_pairs = [(leaf, _eval_leaf(leaf, ctx, now)) for leaf in trig.leaves]
            if all(r.matched for _leaf, r in leaf_pairs):
                return WatchDecision(
                    should_wake=True,
                    reason=WatchWakeReason.TRIGGER,
                    matched_trigger=trig.describe(),
                )
            unmatched = [(leaf, r) for leaf, r in leaf_pairs if not r.matched]
            # Even if another leaf is state-blocked, preserve certainty step wakeups
            # for CertaintyTriggers with for_minutes > 0 so side-tracking sees the crossing.
            if any(r.ready_at_utc is None for _leaf, r in unmatched):
                for leaf, r in unmatched:
                    if (
                        isinstance(leaf, CertaintyTrigger)
                        and leaf.for_minutes > 0
                        and r.is_certainty_step
                        and r.ready_at_utc is not None
                    ):
                        pending_times.append(r.ready_at_utc)
                continue
            step_times = [
                r.ready_at_utc
                for _leaf, r in unmatched
                if r.is_certainty_step and r.ready_at_utc is not None
            ]
            if step_times:
                pending_times.append(min(step_times))
            else:
                ready_times = [
                    r.ready_at_utc
                    for _leaf, r in unmatched
                    if r.ready_at_utc is not None
                ]
                if ready_times:
                    pending_times.append(max(ready_times))
            continue

        res = _eval_leaf(trig, ctx, now)
        if res.matched:
            return WatchDecision(
                should_wake=True,
                reason=WatchWakeReason.TRIGGER,
                matched_trigger=trig.describe(),
            )
        if res.ready_at_utc is not None:
            pending_times.append(res.ready_at_utc)

    if now >= recheck_at:
        return WatchDecision(
            should_wake=True,
            reason=(
                WatchWakeReason.LEASE_EXPIRED
                if watch.is_safety_ceiling
                else WatchWakeReason.RECHECK_AT
            ),
            matched_trigger=(
                "safety lease expired"
                if watch.is_safety_ceiling
                else f"scheduled recheck_at ({recheck_at.isoformat()})"
            ),
        )

    candidates = [t for t in (*pending_times, recheck_at) if t > now]
    next_check = min(candidates) if candidates else recheck_at
    return WatchDecision(should_wake=False, next_check_utc=next_check)


# ---------------------------------------------------------------------------
# Cold-Start Default Watch Factory
# ---------------------------------------------------------------------------


def build_default_watch(
    *,
    space_id: str,
    presence_sensors: Sequence[str],
    has_unoccupied_schedule: bool,
    now_utc: datetime,
    entities: Mapping[str, EntitySnapshot] | None = None,
    next_boundary_utc: datetime | None = None,
) -> SpaceWatch:
    """Build a safe cold-start watch used before the first AI delegation arrives."""
    now = _ensure_utc(now_utc)
    recheck_at = _compute_safety_recheck(now, next_boundary_utc)
    clean_sensors = tuple(
        dict.fromkeys(s.strip() for s in presence_sensors if s.strip())
    )

    if not has_unoccupied_schedule or not clean_sensors:
        return SpaceWatch(
            space_id=space_id,
            triggers=(),
            recheck_at_utc=recheck_at,
            watching_summary="Default quiet watch (no presence wakeups configured).",
            is_default=True,
            is_safety_ceiling=True,
            created_at_utc=now,
        )

    entity_map = entities or {}
    vacancy_sensors = [
        eid
        for eid in clean_sensors
        if classify_entity_archetype(
            eid,
            entity_map[eid].device_class if eid in entity_map else None,
            entity_map[eid].profile_override if eid in entity_map else None,
        )
        in (
            SensorProfileKind.OCCUPANCY_SLOW,
            SensorProfileKind.MOTION_PIR,
            SensorProfileKind.PRESENCE_MMWAVE,
        )
    ]
    active_vacancy = [
        eid
        for eid in vacancy_sensors
        if (snap := entity_map.get(eid)) is not None
        and is_entity_active(eid, snap.state, snap.device_class)
    ]
    active_supplemental = [
        eid
        for eid in clean_sensors
        if eid not in vacancy_sensors
        and (snap := entity_map.get(eid)) is not None
        and is_entity_active(eid, snap.state, snap.device_class)
    ]

    triggers: list[WatchTrigger] = []
    if active_vacancy:
        # At least one vacancy-capable sensor is active -> wake when all vacancy sensors clear
        if len(vacancy_sensors) == 1:
            triggers.append(
                EntityTrigger(
                    entity_id=vacancy_sensors[0],
                    states=(STATE_OFF,),
                    for_minutes=float(PRESENCE_OFF_DEBOUNCE_MINUTES),
                )
            )
        elif 2 <= len(vacancy_sensors) <= MAX_ALL_OF_LEAVES:
            triggers.append(
                AllOfTrigger(
                    leaves=tuple(
                        EntityTrigger(
                            entity_id=eid,
                            states=(STATE_OFF,),
                            for_minutes=float(PRESENCE_OFF_DEBOUNCE_MINUTES),
                        )
                        for eid in vacancy_sensors
                    )
                )
            )
        else:
            # Certainty curve already embeds per-archetype vacancy debounce (avoid double debounce)
            triggers.append(
                CertaintyTrigger(
                    axis=CertaintyAxis.UNOCCUPIED,
                    above=75.0,
                    for_minutes=0.0,
                )
            )
        summary = (
            "Default startup watch: waiting for configured presence sensors to clear."
        )
    elif active_supplemental:
        # Only supplemental sensors are active while vacancy sensors are already off:
        # avoid immediate startup firing by watching vacancy sensors activate or active supplementals turn off
        for eid in vacancy_sensors:
            if len(triggers) >= MAX_WATCH_TRIGGERS:
                break
            triggers.append(
                EntityTrigger(
                    entity_id=eid,
                    states=(STATE_ON,),
                    for_minutes=float(PRESENCE_ON_DEBOUNCE_MINUTES),
                )
            )
        for eid in active_supplemental:
            if len(triggers) >= MAX_WATCH_TRIGGERS:
                break
            if _entity_domain(eid) == Platform.MEDIA_PLAYER:
                snap = entity_map.get(eid)
                triggers.append(
                    EntityTrigger(
                        entity_id=eid,
                        not_states=media_player_active_states(
                            snap.device_class if snap is not None else None
                        ),
                        for_minutes=float(PRESENCE_OFF_DEBOUNCE_MINUTES),
                    )
                )
            else:
                triggers.append(
                    EntityTrigger(
                        entity_id=eid,
                        states=(STATE_OFF,),
                        for_minutes=float(PRESENCE_OFF_DEBOUNCE_MINUTES),
                    )
                )
        summary = (
            "Default startup watch: supplemental activity active; watching for change."
        )
    else:
        # Currently clear at startup -> wake when any configured presence sensor activates
        for eid in clean_sensors[:MAX_WATCH_TRIGGERS]:
            snap = entity_map.get(eid)
            target_states = (
                media_player_active_states(
                    snap.device_class if snap is not None else None
                )
                if _entity_domain(eid) == Platform.MEDIA_PLAYER
                else (STATE_ON,)
            )
            triggers.append(
                EntityTrigger(
                    entity_id=eid,
                    states=target_states,
                    for_minutes=float(PRESENCE_ON_DEBOUNCE_MINUTES),
                )
            )
        summary = "Default startup watch: waiting for configured presence sensors to activate."

    return SpaceWatch(
        space_id=space_id,
        triggers=tuple(triggers),
        recheck_at_utc=recheck_at,
        watching_summary=summary,
        is_default=True,
        is_safety_ceiling=True,
        created_at_utc=now,
    )


# ---------------------------------------------------------------------------
# Single-Source-of-Truth Capability Export & Emission-Time Remediation
# ---------------------------------------------------------------------------


def get_watch_capabilities() -> dict[str, Any]:
    """Export watch engine capabilities directly from its canonical enums & limits."""
    min_recheck_min = int(MIN_WATCH_RECHECK.total_seconds() // 60)
    max_recheck_hr = int(MAX_WATCH_TTL.total_seconds() // 3600)
    allowed_area_domains = sorted(str(d) for d in WATCHABLE_AREA_DOMAINS)
    allowed_area_conds = [c.value for c in AreaCondition]
    allowed_axes = [a.value for a in CertaintyAxis]

    return {
        "semantics": (
            "Per-space ephemeral wake-only tripwire for exceptions that would change "
            "the active schedule. Triggers in `triggers` are OR'd (any matching trigger "
            "wakes Intraday). `recheck_at` is optional: omit or set to `null` to rely "
            "on the silent safety ceiling (zero AI wakeups if unchanged), and never set "
            "`recheck_at` for scheduled block transitions already handled by native "
            "`schedule.*` entities. Use `triggers: []` when no exception triggers apply."
        ),
        "required_fields": ["triggers"],
        "optional_fields": ["recheck_at", "watching_summary"],
        "limits": {
            "max_triggers": MAX_WATCH_TRIGGERS,
            "max_all_of_leaves": MAX_ALL_OF_LEAVES,
            "min_recheck_minutes": min_recheck_min,
            "max_recheck_hours": max_recheck_hr,
            "max_for_minutes": MAX_WATCH_FOR_MINUTES,
        },
        "triggers": {
            WatchTriggerKind.ENTITY.value: {
                "provides": (
                    "Wake when an exact HA entity (including sensors, lights, locks, "
                    "person.*, or HA group.* entities) matches `state` or `not_state`."
                ),
                "required": ["entity", "state | not_state"],
                "optional": ["for_minutes"],
                "constraints": (
                    "State values may be a string or list of strings (case-insensitive; "
                    "e.g. 'on', 'off', 'playing', 'home', 'Train Station', 'locked'). "
                    "Cannot match unavailable/unknown."
                ),
            },
            WatchTriggerKind.AREA.value: {
                "provides": (
                    "Wake on aggregate state across an HA Area (room) for a domain, "
                    "optionally excluding specific entities."
                ),
                "required": ["area", "domain", "condition"],
                "optional": ["exclude", "for_minutes"],
                "constraints": {
                    "area": "exact canonical HA area_id (never an area display name)",
                    "domain": allowed_area_domains,
                    "condition": allowed_area_conds,
                },
            },
            WatchTriggerKind.NUMERIC.value: {
                "provides": (
                    "Wake when a numeric HA entity (e.g. power wattage, humidity, "
                    "zone.home occupant count) crosses `above` and/or `below` with "
                    "automatic anti-chatter hysteresis."
                ),
                "required": ["entity", "above | below"],
                "optional": ["for_minutes"],
                "constraints": "Strict inequality (`val > above`, `val < below`).",
            },
            WatchTriggerKind.CERTAINTY.value: {
                "provides": (
                    "Wake when the space's 0-100 dual-axis occupancy certainty crosses "
                    "`above` and/or `below` (useful for multi-sensor rooms)."
                ),
                "required": ["certainty", "above | below"],
                "optional": ["for_minutes"],
                "constraints": {
                    "certainty": allowed_axes,
                    "above": "[0, 100) (strict: score > above)",
                    "below": "(0, 100] (strict: score < below)",
                },
            },
            WatchTriggerKind.ALL_OF.value: {
                "provides": (
                    "Wake only when ALL 2..4 nested leaf triggers match simultaneously "
                    "(flat AND; no nested `all_of`)."
                ),
                "required": ["all_of"],
                "optional": [],
                "constraints": (
                    f"2..{MAX_ALL_OF_LEAVES} leaf triggers; place `for_minutes` on "
                    "individual leaves, not on `all_of`."
                ),
            },
        },
    }


def format_watch_capabilities_prompt() -> str:
    """Render a compact, single-source-of-truth prompt spec of watch engine capabilities."""
    caps = get_watch_capabilities()
    limits = caps["limits"]
    trigs = caps["triggers"]
    area_constraints = trigs[WatchTriggerKind.AREA.value]["constraints"]
    cert_constraints = trigs[WatchTriggerKind.CERTAINTY.value]["constraints"]
    area_domains = "|".join(area_constraints["domain"])
    area_conds = "|".join(area_constraints["condition"])
    cert_axes = "|".join(cert_constraints["certainty"])

    return (
        "Sub-Butler Watch Capabilities (every space MUST emit a `watch` object with "
        "`triggers`, optional `recheck_at`, and `watching_summary`):\n"
        "- **Exceptions Only & Multi-Sensor Hygiene:** Emit `triggers` strictly for "
        "**future exceptions** starting now that would change the active schedule—never "
        "for states already satisfied right now or that merely confirm the current "
        "plan/assumption (e.g. don't watch `== on` or `certainty.occupied > 70` while "
        "already occupied). Prefer `certainty` thresholds or compound `all_of` + "
        "`for_minutes` over bare single-sensor or un-debounced `person.*` triggers in "
        "multi-sensor spaces / multi-person homes to prevent GPS bounces and single-sensor "
        "false wakes; avoid stacking large `for_minutes` onto `certainty.unoccupied` "
        "(its curve already embeds per-archetype sensor decay). "
        "The configured alarm (`current_alarm.entity_id`) already wakes Butler automatically "
        "on departure/arrival transitions—do not emit redundant standalone triggers on it "
        "unless you need a specific transition or a compound `all_of` condition.\n"
        f"- **Optional Expiration (`recheck_at`):** Omit or set to `null` unless a "
        "specific unscheduled or uncertain expectation expires (timezone-aware ISO-8601, "
        f"{limits['min_recheck_minutes']}m–{limits['max_recheck_hours']}h ahead). "
        "**Never** set `recheck_at` for future block transitions already programmed into "
        "the active schedule (native HA schedules execute transitions at zero cost); "
        "omitting `recheck_at` installs a silent safety ceiling that does not wake AI if nothing changed.\n"
        f"- **`triggers` (0..{limits['max_triggers']}, OR'd; `[]` = quiet hold; "
        f"optional `for_minutes` 0..{limits['max_for_minutes']} on any leaf):**\n"
        '  - `entity`: `{"entity": "<entity_id>", "state"|"not_state": "<val>"|["..."], "for_minutes": 0}` '
        "(works for any HA entity: sensors, lights, locks, `person.*` zone states, `group.*`).\n"
        f'  - `area`: `{{"area": "<canonical_area_id>", "domain": "{area_domains}", "condition": "{area_conds}", "exclude": ["..."], "for_minutes": 0}}`.\n'
        '  - `numeric`: `{"entity": "<entity_id>", "above"|"below": number, "for_minutes": 0}` '
        "(power draw, humidity, `zone.home` count; automatic hysteresis).\n"
        f'  - `certainty`: `{{"certainty": "{cert_axes}", "above": 0..99, "below": 1..100, "for_minutes": 0}}` (strict inequality: `score > above`, `score < below`).\n'
        f'  - `all_of`: `{{"all_of": [ ...2..{limits["max_all_of_leaves"]} leaf triggers above... ]}}` (flat AND; `for_minutes` on leaves only).'
    )


def validate_watch_emission(
    raw_watch: Any,
    *,
    space_id: str,
    now_utc: datetime,
    known_entities: MembershipCheck,
    known_areas: MembershipCheck,
) -> list[str]:
    """Strict emission-time validator for AI-emitted `watch` objects (triggers remediation retry).

    Unlike fail-open `parse_space_watch`, this rejects missing/invalid `watch`,
    invalid non-null `recheck_at`, and any invalid trigger so `_async_call_ai_task`
    kicks it back for immediate self-correction before falling back to a default watch.
    """
    now = _ensure_utc(now_utc)
    prefix = f"spaces[{space_id!r}].watch"
    if not isinstance(raw_watch, dict):
        return [
            f"{prefix} is required (object with 'triggers', optional 'recheck_at', and 'watching_summary')"
        ]

    errors: list[str] = []
    min_min = int(MIN_WATCH_RECHECK.total_seconds() // 60)
    max_hr = int(MAX_WATCH_TTL.total_seconds() // 3600)

    # 1. Optional expiration (`recheck_at`) — omit or null for silent safety ceiling
    raw_recheck = raw_watch.get("recheck_at")
    if raw_recheck is not None:
        if not isinstance(raw_recheck, str) or not raw_recheck.strip():
            errors.append(
                f"{prefix}.recheck_at {raw_recheck!r} must be a timezone-aware ISO-8601 string (or null/omitted)"
            )
        else:
            try:
                parsed_dt = datetime.fromisoformat(raw_recheck.strip())
            except ValueError:
                errors.append(
                    f"{prefix}.recheck_at {raw_recheck!r} is not valid ISO-8601"
                )
            else:
                if parsed_dt.tzinfo is None:
                    errors.append(
                        f"{prefix}.recheck_at {raw_recheck!r} must include a timezone offset or 'Z'"
                    )
                else:
                    parsed_utc = parsed_dt.astimezone(UTC)
                    if parsed_utc < now + MIN_WATCH_RECHECK:
                        errors.append(
                            f"{prefix}.recheck_at {raw_recheck!r} must be at least {min_min}m in the future"
                        )
                    elif parsed_utc > now + MAX_WATCH_TTL:
                        errors.append(
                            f"{prefix}.recheck_at {raw_recheck!r} exceeds maximum {max_hr}h expiration"
                        )

    # 2. Triggers list & per-trigger validation via shared parser
    raw_triggers = raw_watch.get("triggers")
    if not isinstance(raw_triggers, list):
        errors.append(f"{prefix}.triggers must be a list (use [] for a quiet hold)")
        return errors

    if len(raw_triggers) > MAX_WATCH_TRIGGERS:
        errors.append(
            f"{prefix}.triggers has {len(raw_triggers)} entries (max {MAX_WATCH_TRIGGERS})"
        )

    has_entity_fn = _to_predicate(known_entities)
    has_area_fn = _to_predicate(known_areas)
    for idx, raw_trig in enumerate(raw_triggers[:MAX_WATCH_TRIGGERS]):
        _parse_trigger_item(
            raw_trig,
            f"{prefix}.triggers[{idx}]",
            has_entity_fn,
            has_area_fn,
            errors,
            strict=True,
        )

    return errors
