"""Home Assistant weather runtime adapter for failover, outage tracking, and recovery."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from .ai_validation import parse_finite_float
from .const import (
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_FALLBACK_ENTITIES,
    DOMAIN,
    INVALID_ENTITY_STATES,
    WEATHER_OUTAGE_ISSUE_ID,
    WEATHER_OUTAGE_REPAIR_THRESHOLD,
    WEATHER_RECOVERY_DEBOUNCE,
    ForecastType,
    WeatherSource,
    WeatherStatus,
)
from .prompts import summarize_forecast

_LOGGER = logging.getLogger(__name__)


class WeatherRuntime:
    """HA adapter managing ordered weather failover, Repair Issues, and recovery re-plans."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str,
        get_config: Callable[[], dict[str, Any]],
        is_unloaded: Callable[[], bool],
        on_recovery_ready: Callable[[], None],
        call_later_fn: Callable[[HomeAssistant, float, Any], Callable[[], None]]
        | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._get_config = get_config
        self._is_unloaded = is_unloaded
        self._on_recovery_ready = on_recovery_ready
        self._call_later_fn = call_later_fn
        self._utc_now_fn = utc_now_fn

        self.source: WeatherSource = WeatherSource.PENDING
        self.active_entity: str | None = None
        self.degraded: bool = False
        self.outage_started_utc: datetime | None = None
        self.outage_issue_active: bool = False
        self.issue_verified_clear: bool = False
        self.recovery_unsub: Callable[[], None] | None = None
        self.recovery_debounce_cancel: Callable[[], None] | None = None

    @property
    def configured_entities(self) -> list[str]:
        """Return deduplicated ordered list of configured weather.* entities."""
        config = self._get_config()
        entities: list[str] = []
        primary = str(config.get(CONF_WEATHER_ENTITY) or "").strip()
        if primary:
            entities.append(primary)
        raw_fallbacks = config.get(CONF_WEATHER_FALLBACK_ENTITIES) or []
        if isinstance(raw_fallbacks, str):
            raw_fallbacks = [raw_fallbacks]
        for eid in raw_fallbacks:
            cleaned = str(eid or "").strip()
            if cleaned and cleaned not in entities:
                entities.append(cleaned)
        return entities

    def get_status(self) -> dict[str, Any]:
        """Return current weather failover & outage tracking state for diagnostics."""
        issue_active = (
            self.outage_issue_active
            or ir.async_get(self.hass).async_get_issue(DOMAIN, WEATHER_OUTAGE_ISSUE_ID)
            is not None
        )
        return {
            "configured_entities": self.configured_entities,
            "source": self.source.value,
            "active_entity": self.active_entity,
            "degraded": self.degraded,
            "recovery_listener_armed": self.recovery_unsub is not None,
            "outage_started_at_utc": (
                self.outage_started_utc.isoformat()
                if self.outage_started_utc is not None
                else None
            ),
            "repair_issue_raised": issue_active,
        }

    def record_success(self) -> None:
        """Clear any active continuous weather outage state and HA Repair Issue."""
        had_outage = self.outage_started_utc is not None
        self.outage_started_utc = None
        if had_outage or self.outage_issue_active or not self.issue_verified_clear:
            ir.async_delete_issue(self.hass, DOMAIN, WEATHER_OUTAGE_ISSUE_ID)
            self.outage_issue_active = False
            self.issue_verified_clear = True

    def record_failure(self) -> None:
        """Track continuous weather outage duration and raise an HA Repair Issue past threshold."""
        now_utc = (
            self._utc_now_fn() if self._utc_now_fn is not None else datetime.now(UTC)
        )
        if self.outage_started_utc is None:
            self.outage_started_utc = now_utc
        elapsed = now_utc - self.outage_started_utc
        if elapsed >= WEATHER_OUTAGE_REPAIR_THRESHOLD and not self._is_unloaded():
            minutes = max(1, int(elapsed.total_seconds() // 60))
            entities_str = ", ".join(self.configured_entities) or "none"
            linked_entry_id = (
                self.entry_id
                if (
                    self.entry_id
                    and self.hass.config_entries.async_get_entry(self.entry_id)
                    is not None
                )
                else None
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                WEATHER_OUTAGE_ISSUE_ID,
                config_entry_id=linked_entry_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=WEATHER_OUTAGE_ISSUE_ID,
                translation_placeholders={
                    "minutes": str(minutes),
                    "entities": entities_str,
                },
            )
            self.outage_issue_active = True
            self.issue_verified_clear = False

    def disarm_recovery_listener(self) -> None:
        """Cancel any armed one-shot weather recovery listener and debounce timer."""
        if self.recovery_unsub is not None:
            self.recovery_unsub()
            self.recovery_unsub = None
        if self.recovery_debounce_cancel is not None:
            self.recovery_debounce_cancel()
            self.recovery_debounce_cancel = None

    def arm_recovery_listener(self) -> None:
        """Arm a one-shot listener to trigger recovery re-plan when weather returns."""
        self.disarm_recovery_listener()
        weather_entities = self.configured_entities
        if self._is_unloaded() or not weather_entities:
            return

        @callback
        def _on_weather_state(event: Event) -> None:
            if self._is_unloaded():
                return
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            new_val = str(new_state.state).strip().lower()
            if new_val in INVALID_ENTITY_STATES:
                return
            # Weather entity returned to a valid state: disarm listener and debounce re-plan
            if self.recovery_unsub is not None:
                self.recovery_unsub()
                self.recovery_unsub = None
            if self.recovery_debounce_cancel is not None:
                self.recovery_debounce_cancel()

            @callback
            def _trigger_replan(_now: datetime) -> None:
                self.recovery_debounce_cancel = None
                if self._is_unloaded() or not self.degraded:
                    return
                still_valid = any(
                    (st := self.hass.states.get(eid)) is not None
                    and str(st.state).strip().lower() not in INVALID_ENTITY_STATES
                    for eid in self.configured_entities
                )
                if not still_valid:
                    self.arm_recovery_listener()
                    return
                self._on_recovery_ready()

            scheduler = self._call_later_fn or async_call_later
            self.recovery_debounce_cancel = scheduler(
                self.hass,
                WEATHER_RECOVERY_DEBOUNCE.total_seconds(),
                _trigger_replan,
            )

        self.recovery_unsub = async_track_state_change_event(
            self.hass, weather_entities, _on_weather_state
        )

    async def async_get_weather_context(
        self, tomorrow_date_str: str
    ) -> tuple[dict[str, Any], float | None]:
        """Fetch current weather and condensed forecast across ordered weather.* entities."""
        weather_entities = self.configured_entities
        if not weather_entities:
            self.source = WeatherSource.UNAVAILABLE
            self.active_entity = None
            self.degraded = False
            self.disarm_recovery_listener()
            self.record_success()
            return {"current": {}}, None

        current_temp: float | None = None
        current_condition: str | None = None
        current_wind: float | None = None
        current_eid: str | None = None
        current_idx: int | None = None

        forecast_entries: list[dict[str, Any]] = []
        forecast_eid: str | None = None
        forecast_idx: int | None = None

        for idx, weather_eid in enumerate(weather_entities):
            state = self.hass.states.get(weather_eid)
            state_valid = (
                state is not None
                and str(state.state).strip().lower() not in INVALID_ENTITY_STATES
            )
            if state_valid and state is not None:
                parsed_temp = parse_finite_float(state.attributes.get("temperature"))
                parsed_wind = parse_finite_float(state.attributes.get("wind_speed"))
                if current_eid is None:
                    current_eid = weather_eid
                    current_idx = idx
                    current_condition = state.state
                    current_temp = parsed_temp
                    current_wind = parsed_wind
                else:
                    if current_temp is None and parsed_temp is not None:
                        current_temp = parsed_temp
                    if current_wind is None and parsed_wind is not None:
                        current_wind = parsed_wind

            # Skip forecast calls on entities explicitly marked unavailable/unknown
            if not forecast_entries and (state is None or state_valid):
                for forecast_type in (ForecastType.HOURLY, ForecastType.DAILY):
                    try:
                        resp = await self.hass.services.async_call(
                            Platform.WEATHER,
                            "get_forecasts",
                            {
                                ATTR_ENTITY_ID: weather_eid,
                                "type": forecast_type.value,
                            },
                            blocking=True,
                            return_response=True,
                        )
                        if isinstance(resp, dict):
                            entity_data = resp.get(weather_eid, resp)
                            entries = (
                                entity_data.get("forecast")
                                if isinstance(entity_data, dict)
                                else None
                            )
                            if isinstance(entries, (list, tuple)) and entries:
                                forecast_entries = list(entries)
                                forecast_eid = weather_eid
                                forecast_idx = idx
                                break
                    except Exception as err:  # noqa: BLE001 - weather services vary per provider
                        _LOGGER.debug(
                            "Weather %s forecast (%s) unavailable: %s",
                            weather_eid,
                            forecast_type,
                            err,
                        )

            if (
                current_eid is not None
                and current_temp is not None
                and forecast_entries
            ):
                break

        if not forecast_entries and current_eid is None:
            self.source = WeatherSource.UNAVAILABLE
            self.active_entity = None
            self.record_failure()
            return {
                "status": WeatherStatus.UNAVAILABLE.value,
                "note": (
                    "Live weather and forecast are currently unavailable; do not assume "
                    "or invent weather conditions—stick to tuned baselines, calendar events, "
                    "and standing notes."
                ),
                "current": {},
            }, None

        active_idx = forecast_idx if forecast_idx is not None else current_idx
        active_eid = forecast_eid or current_eid
        source = WeatherSource.PRIMARY if active_idx == 0 else WeatherSource.FALLBACK
        if source == WeatherSource.FALLBACK and (
            self.source != WeatherSource.FALLBACK or self.active_entity != active_eid
        ):
            _LOGGER.warning(
                "Primary weather entity %s unavailable/incomplete; failing over to %s",
                weather_entities[0],
                active_eid,
            )
        self.source = source
        self.active_entity = active_eid
        if forecast_entries:
            self.record_success()
        else:
            self.record_failure()

        summary = summarize_forecast(
            forecast_entries,
            current_temp=current_temp,
            current_condition=current_condition,
            current_wind_speed=current_wind,
            tomorrow_date_str=tomorrow_date_str,
            local_tz=dt_util.DEFAULT_TIME_ZONE,
        )
        summary["current"]["entity_id"] = current_eid or active_eid
        summary["source"] = source.value
        if forecast_entries:
            summary["status"] = WeatherStatus.OK.value
        else:
            summary["status"] = WeatherStatus.PARTIAL.value
            summary["note"] = (
                "Weather forecast is currently unavailable; only current conditions are "
                "available—do not assume or invent tomorrow's forecast."
            )
        return summary, current_temp
