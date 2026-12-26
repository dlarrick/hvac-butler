"""Shared serialization, UTC/float parsing, calendar time, and HA Store utilities."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Layer B Serialization Utilities
# ---------------------------------------------------------------------------


def serialize_value(val: Any) -> Any:
    """Recursively convert enums, dataclasses, datetimes, and containers to JSON-safe values."""
    if isinstance(val, Enum):
        return val.value
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return serialize_dataclass(val)
    if isinstance(val, Mapping):
        return {
            (k.value if isinstance(k, Enum) else k): serialize_value(v)
            for k, v in val.items()
        }
    if isinstance(val, (list, tuple)):
        return [serialize_value(v) for v in val]
    if isinstance(val, (set, frozenset)):
        return [serialize_value(v) for v in sorted(val, key=str)]
    return val


def serialize_dataclass(
    obj: Any,
    *,
    fields: Sequence[str] | None = None,
    rename: Mapping[str, str] | None = None,
    exclude: Sequence[str] = (),
    transforms: Mapping[str, Callable[[Any], Any]] | None = None,
    omit_none: bool = False,
) -> dict[str, Any]:
    """Serialize a dataclass instance with optional projection, renaming, and transforms."""
    if not dataclasses.is_dataclass(obj) or isinstance(obj, type):
        raise TypeError(f"Expected a dataclass instance, got {type(obj).__name__}")
    field_names = (
        list(fields)
        if fields is not None
        else [f.name for f in dataclasses.fields(obj)]
    )
    excluded = set(exclude)
    rename_map = rename or {}
    transform_map = transforms or {}

    out: dict[str, Any] = {}
    for name in field_names:
        if name in excluded:
            continue
        raw = getattr(obj, name)
        if name in transform_map:
            val = transform_map[name](raw)
        else:
            val = serialize_value(raw)
        if omit_none and val is None:
            continue
        out[rename_map.get(name, name)] = val
    return out


def project_mapping(
    src: Mapping[str, Any],
    spec: Mapping[str, str | tuple[str, Any]],
    *,
    omit_none: bool = False,
) -> dict[str, Any]:
    """Project and rename keys from a mapping according to `{out_key: src_key | (src_key, default)}`."""
    out: dict[str, Any] = {}
    for out_key, rule in spec.items():
        if isinstance(rule, tuple):
            src_key, default = rule
            val = src.get(src_key, default)
        else:
            val = src.get(rule)
        val = serialize_value(val)
        if omit_none and val is None:
            continue
        out[out_key] = val
    return out


# ---------------------------------------------------------------------------
# Numeric & UTC Helpers
# ---------------------------------------------------------------------------


def parse_finite_float(raw: Any) -> float | None:
    """Parse a value to a finite float, rejecting booleans, NaN, and infinities."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def as_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC (assuming UTC if naive)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_utc_timestamp(raw: str, field_name: str) -> datetime:
    """Parse an ISO-8601 string to timezone-aware UTC, raising ValueError on invalid input."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"'{field_name}' must be a non-empty ISO-8601 timestamp.")
    parsed = dt_util.parse_datetime(raw.strip())
    if parsed is None:
        raise ValueError(f"'{field_name}' is not a valid ISO-8601 timestamp: {raw!r}")
    return as_utc(parsed)


# ---------------------------------------------------------------------------
# Shared Calendar Timestamp Normalization
# ---------------------------------------------------------------------------


def normalize_calendar_times(
    raw_start: Any,
    raw_end: Any,
    all_day: bool | None = None,
    *,
    default_duration_hours: int = 1,
) -> tuple[str, str, bool]:
    """Normalize ISO date/datetime strings into `(start_iso, end_iso, all_day)`.

    When `all_day` is None, infers all-day from date-only `YYYY-MM-DD` start input.
    Performs duration clamping in UTC to remain DST-safe.
    """
    tz = dt_util.DEFAULT_TIME_ZONE
    s_str = str(raw_start or "").strip()
    e_str = str(raw_end or "").strip()
    if not s_str:
        raise ValueError("Missing event start")

    is_date_only = len(s_str) == 10 and "T" not in s_str and " " not in s_str
    effective_all_day = (
        is_date_only if all_day is None else bool(all_day or is_date_only)
    )
    if effective_all_day:
        s_date = date.fromisoformat(s_str[:10])
        if e_str:
            e_date = date.fromisoformat(e_str[:10])
            if e_date <= s_date:
                e_date = s_date + timedelta(days=1)
        else:
            e_date = s_date + timedelta(days=1)
        return s_date.isoformat(), e_date.isoformat(), True

    s_dt = dt_util.parse_datetime(s_str)
    if s_dt is None:
        s_date = date.fromisoformat(s_str[:10])
        e_date = date.fromisoformat(e_str[:10]) if e_str else s_date + timedelta(days=1)
        if e_date <= s_date:
            e_date = s_date + timedelta(days=1)
        return s_date.isoformat(), e_date.isoformat(), True
    if s_dt.tzinfo is None:
        s_dt = s_dt.replace(tzinfo=tz)
    else:
        s_dt = dt_util.as_local(s_dt)

    e_dt = dt_util.parse_datetime(e_str) if e_str else None
    if e_dt is None:
        e_dt = dt_util.as_local(as_utc(s_dt) + timedelta(hours=default_duration_hours))
    elif e_dt.tzinfo is None:
        e_dt = e_dt.replace(tzinfo=tz)
    else:
        e_dt = dt_util.as_local(e_dt)

    if as_utc(e_dt) <= as_utc(s_dt):
        e_dt = dt_util.as_local(as_utc(s_dt) + timedelta(hours=1))
    return s_dt.isoformat(), e_dt.isoformat(), False


def parse_local_calendar_dt(val: str, all_day: bool) -> datetime:
    """Parse a stored calendar start/end string into a timezone-aware local datetime."""
    tz = dt_util.DEFAULT_TIME_ZONE
    if all_day:
        return datetime.combine(date.fromisoformat(val[:10]), time.min, tzinfo=tz)
    parsed = dt_util.parse_datetime(val)
    if parsed is None:
        return datetime.combine(date.fromisoformat(val[:10]), time.min, tzinfo=tz)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return dt_util.as_local(parsed)


# ---------------------------------------------------------------------------
# Shared HA JSON Store Base (with asyncio.Lock)
# ---------------------------------------------------------------------------


class JsonStoreBase:
    """Base class for HA `Store`-backed JSON stores with lazy load and `asyncio.Lock`."""

    _store_log_name: str = "HVAC Butler store"

    def __init__(self, hass: HomeAssistant, version: int, key: str) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, version, key)
        self._loaded = False
        self._lock = asyncio.Lock()

    async def _async_ensure_loaded_locked(self) -> None:
        """Load store data once; caller must hold `self._lock`."""
        if self._loaded:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to load %s: %s", self._store_log_name, err)
            data = None
        self._load_from_data(data if isinstance(data, dict) else None)
        self._loaded = True

    async def async_load(self) -> None:
        """Load persisted store contents from HA storage (idempotent, lock-protected)."""
        async with self._lock:
            await self._async_ensure_loaded_locked()

    async def _async_save(self) -> None:
        """Persist current store contents to HA storage."""
        try:
            await self._store.async_save(self._dump_to_data())
        except Exception as err:  # pragma: no cover - defensive storage guard
            _LOGGER.warning("Failed to save %s: %s", self._store_log_name, err)

    def _load_from_data(self, data: dict[str, Any] | None) -> None:
        """Populate in-memory structures from loaded JSON dict (or None)."""
        raise NotImplementedError

    def _dump_to_data(self) -> dict[str, Any]:
        """Serialize in-memory structures to a JSON-compatible dict for storage."""
        raise NotImplementedError
