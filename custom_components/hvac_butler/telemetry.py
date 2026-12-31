"""Rolling 90-day prompt & tool-call telemetry store for Tier-4 meta-analysis.

Tracks compact, privacy-safe daily aggregates across runtime contexts (`nightly`,
`intraday:<trigger>`, `call_butler:<mode>`, `calendar_triage`):
- Tool calls and target identifiers (Almanac slugs, entities/areas queried, setup help)
- Per-section prompt character counts (for prefix-cache and prompt-bloat audits)
- Intraday no-op wake rates (`changed: false`) and `matches_plan` compression rates

Exposed in both `hvac_butler__get_snapshot` and standard HA Diagnostics (recent
30-day window at top level plus 90-day `season_90d` seasonal aggregate) so an
External AI Advisor can tune prompt inclusions and storage tiers from real data.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    DOMAIN,
    TELEMETRY_RECENT_WINDOW_DAYS,
    TELEMETRY_RETENTION_DAYS,
    TOOL_GET_ALMANAC_ENTRIES,
    TOOL_GET_HISTORY,
    TOOL_GET_SETUP_HELP,
    TOOL_RENDER_TEMPLATE,
    TOOL_SEARCH,
    RetryKind,
    TelemetryContext,
)
from .store_utils import JsonStoreBase

_LOGGER = logging.getLogger(__name__)

TELEMETRY_STORAGE_VERSION = 1
TELEMETRY_STORAGE_KEY = f"{DOMAIN}.telemetry"
_MAX_TARGETS_PER_TOOL_PER_DAY = 50
_ENTITY_ID_RE = re.compile(r"\b[a-z][a-z0-9_]{1,30}\.[a-z0-9_]{1,64}\b")
_AREA_CALL_RE = re.compile(r"area_(?:entities|id|name)\(\s*['\"]([^'\"]{1,64})['\"]")

ACTIVE_TELEMETRY_CONTEXT: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hvac_butler_telemetry_context", default=TelemetryContext.UNKNOWN.value
)


def extract_tool_targets(tool_name: str, tool_args: dict[str, Any]) -> list[str]:
    """Derive compact, privacy-safe target labels from a tool invocation."""
    if not isinstance(tool_args, dict):
        return []

    if tool_name == TOOL_GET_ALMANAC_ENTRIES:
        raw_slugs = tool_args.get("slugs")
        if isinstance(raw_slugs, list):
            return [str(s).strip().lower()[:64] for s in raw_slugs if str(s).strip()][
                :10
            ]
        return []

    if tool_name == TOOL_GET_SETUP_HELP:
        topic = str(tool_args.get("topic") or "overview").strip().lower()[:40]
        return [topic]

    if tool_name == TOOL_RENDER_TEMPLATE:
        tpl = str(tool_args.get("template") or "")
        targets: list[str] = []
        for eid in _ENTITY_ID_RE.findall(tpl):
            if eid not in targets:
                targets.append(eid)
        for area in _AREA_CALL_RE.findall(tpl):
            tag = f"area:{area}"
            if tag not in targets:
                targets.append(tag)
        return targets[:5] or ["template"]

    if tool_name == TOOL_SEARCH:
        parts = [
            str(tool_args.get(k) or "").strip().lower()
            for k in ("domain", "query", "area", "device_class")
            if tool_args.get(k)
        ]
        label = ":".join(parts)[:48] if parts else "search"
        return [label]

    if tool_name == TOOL_GET_HISTORY:
        raw_ids = tool_args.get("statistic_ids") or tool_args.get("entity_ids")
        if isinstance(raw_ids, list):
            return [str(x).strip()[:64] for x in raw_ids if str(x).strip()][:5]
        if isinstance(raw_ids, str) and raw_ids.strip():
            return [raw_ids.strip()[:64]]
        return ["history"]

    return [tool_name]


def measure_prompt_sections(prompt: str, payload: dict[str, Any]) -> dict[str, int]:
    """Measure character sizes of major prompt sections (matching compact prompt JSON)."""

    def _jlen(obj: Any) -> int:
        if not obj:
            return 0
        return len(json.dumps(obj, separators=(",", ":")))

    notebook_chars = _jlen(payload.get("house_notes")) + _jlen(
        payload.get("standing_notes")
    )
    schedules_chars = 0
    spaces_obj = payload.get("spaces")
    if isinstance(spaces_obj, dict):
        for sp in spaces_obj.values():
            if not isinstance(sp, dict):
                continue
            notebook_chars += _jlen(sp.get("space_notes"))
            for sched_key in (
                "occupied_schedule",
                "unoccupied_schedule",
                "occupied_schedule_remaining",
                "unoccupied_schedule_remaining",
                "planned_schedule_remaining",
                "current_butler_schedule_remaining",
            ):
                schedules_chars += _jlen(sp.get(sched_key))

    calendar_chars = (
        _jlen(payload.get("calendar_events"))
        + _jlen(payload.get("existing_calendar_events"))
        + _jlen(payload.get("pending_calendar_questions"))
        + _jlen(payload.get("due_advisor_checkins"))
    )
    recent_events_chars = _jlen(payload.get("recent_events")) + _jlen(
        payload.get("conversation")
    )
    almanac_index_chars = _jlen(payload.get("almanac_index"))
    playbooks_chars = _jlen(payload.get("reference_playbooks"))

    ctx_marker = "\nContext:\n"
    idx = prompt.find(ctx_marker)
    instructions_chars = idx if idx >= 0 else len(prompt)
    total_chars = len(prompt)
    accounted = (
        instructions_chars
        + notebook_chars
        + schedules_chars
        + calendar_chars
        + recent_events_chars
        + almanac_index_chars
        + playbooks_chars
    )
    other_chars = max(0, total_chars - accounted)

    return {
        "total": total_chars,
        "instructions": instructions_chars,
        "notebook": notebook_chars,
        "schedules": schedules_chars,
        "calendar": calendar_chars,
        "recent_events": recent_events_chars,
        "almanac_index": almanac_index_chars,
        "playbooks": playbooks_chars,
        "other": other_chars,
    }


class ButlerTelemetryStore(JsonStoreBase):
    """Persisted 90-day rolling summary of prompt sizes, outcomes, and tool pulls."""

    _store_log_name = "HVAC Butler telemetry"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass, TELEMETRY_STORAGE_VERSION, TELEMETRY_STORAGE_KEY)
        self._days: dict[str, dict[str, Any]] = {}

    def _load_from_data(self, data: dict[str, Any] | None) -> None:
        buffered = dict(self._days)
        if isinstance(data, dict) and isinstance(data.get("days"), dict):
            self._days = {
                str(k): dict(v)
                for k, v in data["days"].items()
                if isinstance(k, str) and isinstance(v, dict)
            }
        else:
            self._days = {}
        # Merge any in-memory counts recorded before initial disk load
        for day_key, buf_bucket in buffered.items():
            dst = self._days.setdefault(day_key, {"contexts": {}, "tools": {}})
            for ctx, b_stats in (buf_bucket.get("contexts") or {}).items():
                d_stats = dst["contexts"].setdefault(
                    ctx,
                    {
                        "runs": 0,
                        "changed": 0,
                        "noop": 0,
                        "tool_calls": 0,
                        "validation_retries": 0,
                        "parse_retries": 0,
                        "error_retries": 0,
                        "matches_plan_spaces": 0,
                        "total_spaces": 0,
                        "section_chars": {},
                    },
                )
                for num_k in (
                    "runs",
                    "changed",
                    "noop",
                    "tool_calls",
                    "validation_retries",
                    "parse_retries",
                    "error_retries",
                    "matches_plan_spaces",
                    "total_spaces",
                ):
                    d_stats[num_k] = int(d_stats.get(num_k, 0)) + int(
                        b_stats.get(num_k, 0)
                    )
        self._prune(datetime.now(UTC))

    def _dump_to_data(self) -> dict[str, Any]:
        return {"days": self._days}

    def _prune(self, now_utc: datetime) -> None:
        cutoff = (now_utc - timedelta(days=TELEMETRY_RETENTION_DAYS)).date().isoformat()
        stale = [d for d in self._days if d < cutoff]
        for d in stale:
            self._days.pop(d, None)

    def _day_bucket(self, now_utc: datetime) -> dict[str, Any]:
        day_key = now_utc.date().isoformat()
        bucket = self._days.get(day_key)
        if bucket is None:
            bucket = {"contexts": {}, "tools": {}}
            self._days[day_key] = bucket
        return bucket

    def record_tool_call(
        self,
        tool_name: str,
        targets: list[str],
        *,
        context: str | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        """Record a single in-process tool call in memory (persisted with the run)."""
        ts = now_utc or datetime.now(UTC)
        ctx = (
            context or ACTIVE_TELEMETRY_CONTEXT.get() or TelemetryContext.UNKNOWN.value
        )
        bucket = self._day_bucket(ts)

        ctx_stats = bucket["contexts"].setdefault(
            ctx,
            {
                "runs": 0,
                "changed": 0,
                "noop": 0,
                "tool_calls": 0,
                "validation_retries": 0,
                "parse_retries": 0,
                "error_retries": 0,
                "matches_plan_spaces": 0,
                "total_spaces": 0,
                "section_chars": {},
            },
        )
        ctx_stats["tool_calls"] = int(ctx_stats.get("tool_calls", 0)) + 1

        tool_entry = bucket["tools"].setdefault(
            tool_name, {"count": 0, "by_context": {}, "targets": {}}
        )
        tool_entry["count"] = int(tool_entry.get("count", 0)) + 1
        by_ctx = tool_entry.setdefault("by_context", {})
        by_ctx[ctx] = int(by_ctx.get(ctx, 0)) + 1

        target_counts: dict[str, int] = tool_entry.setdefault("targets", {})
        for tgt in targets or [tool_name]:
            clean = str(tgt).strip()[:64]
            if not clean:
                continue
            if (
                clean in target_counts
                or len(target_counts) < _MAX_TARGETS_PER_TOOL_PER_DAY
            ):
                target_counts[clean] = int(target_counts.get(clean, 0)) + 1

    def record_retry(
        self,
        retry_kind: RetryKind,
        *,
        context: str | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        """Record an AI retry attempt in memory (persisted with the completed run)."""
        ts = now_utc or datetime.now(UTC)
        ctx = (
            context or ACTIVE_TELEMETRY_CONTEXT.get() or TelemetryContext.UNKNOWN.value
        )
        bucket = self._day_bucket(ts)
        ctx_stats = bucket["contexts"].setdefault(
            ctx,
            {
                "runs": 0,
                "changed": 0,
                "noop": 0,
                "tool_calls": 0,
                "validation_retries": 0,
                "parse_retries": 0,
                "error_retries": 0,
                "matches_plan_spaces": 0,
                "total_spaces": 0,
                "section_chars": {},
            },
        )
        key = f"{retry_kind.value}_retries"
        ctx_stats[key] = int(ctx_stats.get(key, 0)) + 1

    async def async_record_run(
        self,
        context: str,
        *,
        section_chars: dict[str, int],
        changed: bool | None = None,
        matches_plan_spaces: int = 0,
        total_spaces: int = 0,
        now_utc: datetime | None = None,
    ) -> None:
        """Record prompt size breakdown & outcome stats for a completed AI run."""
        async with self._lock:
            await self._async_ensure_loaded_locked()
            ts = now_utc or datetime.now(UTC)
            self._prune(ts)
            bucket = self._day_bucket(ts)
            ctx_stats = bucket["contexts"].setdefault(
                context,
                {
                    "runs": 0,
                    "changed": 0,
                    "noop": 0,
                    "tool_calls": 0,
                    "validation_retries": 0,
                    "parse_retries": 0,
                    "error_retries": 0,
                    "matches_plan_spaces": 0,
                    "total_spaces": 0,
                    "section_chars": {},
                },
            )
            ctx_stats["runs"] = int(ctx_stats.get("runs", 0)) + 1
            if changed is True:
                ctx_stats["changed"] = int(ctx_stats.get("changed", 0)) + 1
            elif changed is False:
                ctx_stats["noop"] = int(ctx_stats.get("noop", 0)) + 1
            ctx_stats["matches_plan_spaces"] = int(
                ctx_stats.get("matches_plan_spaces", 0)
            ) + int(matches_plan_spaces)
            ctx_stats["total_spaces"] = int(ctx_stats.get("total_spaces", 0)) + int(
                total_spaces
            )
            sec_acc: dict[str, int] = ctx_stats.setdefault("section_chars", {})
            for k, v in section_chars.items():
                sec_acc[k] = int(sec_acc.get(k, 0)) + int(v)

            await self._async_save()

    def get_summary(
        self,
        *,
        days: int = TELEMETRY_RECENT_WINDOW_DAYS,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Aggregate rolling metrics across the last `days` UTC days."""
        ts = now_utc or datetime.now(UTC)
        cutoff = (ts - timedelta(days=max(1, days))).date().isoformat()

        contexts_agg: dict[str, dict[str, Any]] = {}
        tools_agg: dict[str, dict[str, Any]] = {}
        active_days = 0

        for day_key, bucket in sorted(self._days.items()):
            if day_key < cutoff:
                continue
            active_days += 1
            for ctx, stats in (bucket.get("contexts") or {}).items():
                if not isinstance(stats, dict):
                    continue
                acc = contexts_agg.setdefault(
                    ctx,
                    {
                        "runs": 0,
                        "changed": 0,
                        "noop": 0,
                        "tool_calls": 0,
                        "validation_retries": 0,
                        "parse_retries": 0,
                        "error_retries": 0,
                        "matches_plan_spaces": 0,
                        "total_spaces": 0,
                        "section_chars": {},
                    },
                )
                for num_k in (
                    "runs",
                    "changed",
                    "noop",
                    "tool_calls",
                    "validation_retries",
                    "parse_retries",
                    "error_retries",
                    "matches_plan_spaces",
                    "total_spaces",
                ):
                    acc[num_k] += int(stats.get(num_k, 0))
                for sec_k, sec_v in (stats.get("section_chars") or {}).items():
                    acc["section_chars"][sec_k] = int(
                        acc["section_chars"].get(sec_k, 0)
                    ) + int(sec_v)

            for tname, tstats in (bucket.get("tools") or {}).items():
                if not isinstance(tstats, dict):
                    continue
                tacc = tools_agg.setdefault(
                    tname, {"count": 0, "by_context": {}, "targets": {}}
                )
                tacc["count"] += int(tstats.get("count", 0))
                for c_k, c_v in (tstats.get("by_context") or {}).items():
                    tacc["by_context"][c_k] = int(tacc["by_context"].get(c_k, 0)) + int(
                        c_v
                    )
                for tgt_k, tgt_v in (tstats.get("targets") or {}).items():
                    tacc["targets"][tgt_k] = int(tacc["targets"].get(tgt_k, 0)) + int(
                        tgt_v
                    )

        # Compute clean averages and top targets
        formatted_contexts: dict[str, Any] = {}
        for ctx, acc in sorted(contexts_agg.items()):
            runs = acc["runs"]
            sec_totals = acc["section_chars"]
            avg_sections = (
                {k: round(v / runs) for k, v in sec_totals.items()} if runs > 0 else {}
            )
            total_retries = (
                acc["validation_retries"] + acc["parse_retries"] + acc["error_retries"]
            )
            out_ctx: dict[str, Any] = {
                "runs": runs,
                "tool_calls": acc["tool_calls"],
                "retries": total_retries,
                **(
                    {
                        "retry_breakdown": {
                            k: acc[f"{k}_retries"]
                            for k in ("validation", "parse", "error")
                            if acc[f"{k}_retries"] > 0
                        }
                    }
                    if total_retries > 0
                    else {}
                ),
                "avg_prompt_chars": avg_sections.get("total", 0),
                "approx_avg_prompt_tokens": round(avg_sections.get("total", 0) / 4)
                if runs > 0
                else 0,
                "avg_section_chars": avg_sections,
            }
            outcome_total = acc["changed"] + acc["noop"]
            if outcome_total > 0:
                out_ctx["changed_runs"] = acc["changed"]
                out_ctx["noop_runs"] = acc["noop"]
                out_ctx["noop_rate"] = round(acc["noop"] / outcome_total, 3)
            if acc["total_spaces"] > 0:
                out_ctx["matches_plan_rate"] = round(
                    acc["matches_plan_spaces"] / acc["total_spaces"], 3
                )
            formatted_contexts[ctx] = out_ctx

        formatted_tools: dict[str, Any] = {}
        for tname, tacc in sorted(tools_agg.items()):
            top_targets = dict(
                sorted(tacc["targets"].items(), key=lambda item: (-item[1], item[0]))[
                    :20
                ]
            )
            formatted_tools[tname] = {
                "count": tacc["count"],
                "by_context": dict(sorted(tacc["by_context"].items())),
                "top_targets": top_targets,
            }

        return {
            "window_days": days,
            "days_with_data": active_days,
            "by_context": formatted_contexts,
            "tool_calls": formatted_tools,
        }

    def get_dual_window_summary(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        """Return recent 30-day summary at top level plus 90-day `season_90d` summary."""
        recent = self.get_summary(days=TELEMETRY_RECENT_WINDOW_DAYS, now_utc=now_utc)
        seasonal = self.get_summary(days=TELEMETRY_RETENTION_DAYS, now_utc=now_utc)
        return {**recent, "season_90d": seasonal}
