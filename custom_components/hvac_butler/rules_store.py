"""Persistent rule storage and Home Assistant Area resolution for HVAC Butler.

Overview
--------
The pure-Python rule engines in `rules_engine.py` do not talk to Home Assistant
directly. This module handles the Home Assistant side: storing active rules,
tracking pending proposals awaiting homeowner approval, recording trigger
telemetry, and resolving Home Assistant Areas into live entity IDs. Everything
here is deterministic and makes no AI calls.

Details
-------
- **Active Rules (`RulesStore`):** Saves and loads `OccupancyRule` and
  `ActionRule` lists in HA's JSON storage under `hvac_butler.rules`. Starter
  rules from the toolbox can be seeded once via `async_seed_starter_rules`,
  after which all rules are edited or deleted identically.
- **Approval Queue (`RuleProposal`):** Holds proposed additions, updates, and
  deletions until the homeowner approves or rejects them in "Butler Has a
  Question". Approving commits the change and clears the proposal.
- **Trigger Telemetry:** Records `last_triggered_at` and `last_outcome` per
  rule ID for the Rule Inspector UI and Diagnostics.
- **Area Resolution & Subscription Scoping:** `resolve_area_entities` expands
  an HA Area and domain into enabled entity IDs, including entities that
  inherit their area from a parent device. `build_area_entity_map_and_watched_ids`
  collects the exact set of entity IDs referenced by active rules so the
  coordinator only subscribes to relevant state changes.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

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
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .rules_engine import (
    RULE_KIND_ACTION,
    RULE_KIND_OCCUPANCY,
    VALID_COMBINATORS,
    VALID_PROPOSAL_OPERATIONS,
    VALID_REVIEW_VERDICTS,
    VALID_RULE_KINDS,
    ActionRule,
    OccupancyRule,
    RuleSchemaError,
)

_LOGGER = logging.getLogger(__name__)

RULES_STORAGE_VERSION = 1
RULES_STORAGE_KEY = f"{DOMAIN}.rules"


@dataclass(slots=True)
class RuleProposal:
    """Pending rule change awaiting explicit homeowner approval."""

    id: str
    rule_kind: str  # RULE_KIND_OCCUPANCY | RULE_KIND_ACTION
    operation: str  # "add" | "update" | "delete"
    rule: dict[str, Any]
    summary: str
    lint_warnings: list[str] = field(default_factory=list)
    review_verdict: str = "skipped"  # "approve" | "revise" | "skipped"
    review_findings: list[str] = field(default_factory=list)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rule_kind": self.rule_kind,
            "operation": self.operation,
            "rule": self.rule,
            "summary": self.summary,
            "lint_warnings": list(self.lint_warnings),
            "review_verdict": self.review_verdict,
            "review_findings": list(self.review_findings),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuleProposal:
        rule_kind = str(data.get("rule_kind") or RULE_KIND_OCCUPANCY)
        if rule_kind not in VALID_RULE_KINDS:
            rule_kind = RULE_KIND_OCCUPANCY
        operation = str(data.get("operation") or "add")
        if operation not in VALID_PROPOSAL_OPERATIONS:
            operation = "add"
        verdict = str(data.get("review_verdict") or "skipped")
        if verdict not in VALID_REVIEW_VERDICTS:
            verdict = "skipped"
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:10]),
            rule_kind=rule_kind,
            operation=operation,
            rule=dict(data.get("rule") or {}),
            summary=str(data.get("summary") or ""),
            lint_warnings=[str(w) for w in (data.get("lint_warnings") or [])],
            review_verdict=verdict,
            review_findings=[str(f) for f in (data.get("review_findings") or [])],
            created_at=str(data.get("created_at") or dt_util.utcnow().isoformat()),
        )


def _find_area_entry(area_reg: ar.AreaRegistry, area_ref: str) -> ar.AreaEntry | None:
    """Resolve an area reference by exact area_id or case-insensitive name."""
    ref = area_ref.strip()
    if not ref:
        return None
    by_id = area_reg.async_get_area(ref)
    if by_id is not None:
        return by_id
    ref_low = ref.lower()
    for entry in area_reg.async_list_areas():
        if entry.id.lower() == ref_low or entry.name.lower() == ref_low:
            return entry
    return None


def resolve_area_entities(
    hass: HomeAssistant,
    area: str,
    domain: str,
    exclude: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Dynamically resolve enabled entities in an HA Area for a given domain."""
    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    area_entry = _find_area_entry(area_reg, area)
    if area_entry is None:
        return []

    target_area_id = area_entry.id
    domain_low = domain.strip().lower()
    excluded = {str(e).strip().lower() for e in (exclude or ())}

    matched: list[str] = []
    for ent in ent_reg.entities.values():
        if ent.disabled_by is not None:
            continue
        if ent.domain.lower() != domain_low:
            continue
        if ent.entity_id.lower() in excluded:
            continue

        ent_area_id = ent.area_id
        if ent_area_id is None and ent.device_id:
            dev = dev_reg.async_get(ent.device_id)
            if dev is not None:
                ent_area_id = dev.area_id

        if ent_area_id == target_area_id:
            matched.append(ent.entity_id)

    matched.sort()
    return matched


def extract_predicate_references(
    pred: dict[str, Any],
) -> tuple[set[str], set[tuple[str, str, tuple[str, ...]]]]:
    """Extract direct entity_ids and area_entities queries from a predicate tree."""
    entity_ids: set[str] = set()
    area_queries: set[tuple[str, str, tuple[str, ...]]] = set()

    def _walk(node: Any) -> None:
        if not isinstance(node, dict) or len(node) != 1:
            return
        key, val = next(iter(node.items()))
        if key in VALID_COMBINATORS:
            if key in ("all", "any") and isinstance(val, list):
                for child in val:
                    _walk(child)
            elif key == "not":
                _walk(val)
            return
        if key == "entity" and isinstance(val, dict) and val.get("id"):
            entity_ids.add(str(val["id"]).strip().lower())
        elif key == "area_entities" and isinstance(val, dict):
            area = str(val.get("area") or "").strip()
            dom = str(val.get("domain") or "").strip().lower()
            excl = tuple(
                sorted(str(e).strip().lower() for e in (val.get("exclude") or []))
            )
            if area and dom:
                area_queries.add((area, dom, excl))

    _walk(pred)
    return entity_ids, area_queries


def extract_numeric_thresholds(
    occupancy_rules: list[OccupancyRule],
    action_rules: list[ActionRule],
) -> dict[str, set[tuple[str, float]]]:
    """Extract numeric (op, threshold) pairs per entity_id across enabled rules."""
    thresholds: dict[str, set[tuple[str, float]]] = {}

    def _walk(node: Any) -> None:
        if not isinstance(node, dict) or len(node) != 1:
            return
        key, val = next(iter(node.items()))
        if key in VALID_COMBINATORS:
            if key in ("all", "any") and isinstance(val, list):
                for child in val:
                    _walk(child)
            elif key == "not":
                _walk(val)
            return
        if key == "entity" and isinstance(val, dict) and val.get("id"):
            eid = str(val["id"]).strip().lower()
            for op in ("above", "below"):
                if op in val and val[op] is not None:
                    try:
                        thresholds.setdefault(eid, set()).add((op, float(val[op])))
                    except (TypeError, ValueError):
                        pass

    for rule in occupancy_rules:
        if rule.enabled:
            _walk(rule.when)
    for rule in action_rules:
        if rule.enabled:
            _walk(rule.when)
    return thresholds


def build_area_entity_map_and_watched_ids(
    hass: HomeAssistant,
    occupancy_rules: list[OccupancyRule],
    action_rules: list[ActionRule],
    alarm_entity: str | None = None,
) -> tuple[dict[str, dict[str, list[str]]], set[str]]:
    """Resolve all area_entities queries and compute the full watched entity_id set."""
    watched: set[str] = set()
    area_map: dict[str, dict[str, list[str]]] = {}
    if alarm_entity:
        watched.add(alarm_entity.strip().lower())

    all_preds = [r.when for r in occupancy_rules if r.enabled] + [
        r.when for r in action_rules if r.enabled
    ]
    for pred in all_preds:
        eids, queries = extract_predicate_references(pred)
        watched.update(eids)
        for area, dom, _excl in queries:
            # Resolve without exclude for area_map (rules_engine applies per-rule exclude)
            resolved = resolve_area_entities(hass, area, dom)
            area_map.setdefault(area, {})[dom] = resolved
            watched.update(resolved)

    return area_map, watched


class RulesStore:
    """HA Store-backed persistence for active rules, pending proposals & telemetry."""

    def __init__(
        self,
        hass: HomeAssistant,
        on_rules_changed: Callable[[], None] | None = None,
    ) -> None:
        self._hass = hass
        self._on_rules_changed = on_rules_changed
        self._store: Store[dict[str, Any]] = Store(
            hass, RULES_STORAGE_VERSION, RULES_STORAGE_KEY
        )
        self._seeded: bool = False
        self._occupancy_rules: list[OccupancyRule] = []
        self._action_rules: list[ActionRule] = []
        self._pending_proposals: list[RuleProposal] = []
        self._telemetry: dict[str, dict[str, str]] = {}

    def _notify_rules_changed(self) -> None:
        if self._on_rules_changed is not None:
            self._on_rules_changed()

    @property
    def seeded(self) -> bool:
        """Return True once starter rules have been seeded at least once."""
        return self._seeded

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if not isinstance(data, dict):
            return

        self._seeded = bool(data.get("seeded", False))

        occ_rules: list[OccupancyRule] = []
        for raw in data.get("occupancy_rules") or []:
            try:
                occ_rules.append(OccupancyRule.from_dict(raw))
            except RuleSchemaError as err:
                _LOGGER.warning("Skipping invalid stored OccupancyRule: %s", err)
        self._occupancy_rules = occ_rules

        act_rules: list[ActionRule] = []
        for raw in data.get("action_rules") or []:
            try:
                act_rules.append(ActionRule.from_dict(raw))
            except RuleSchemaError as err:
                _LOGGER.warning("Skipping invalid stored ActionRule: %s", err)
        self._action_rules = act_rules

        self._pending_proposals = [
            RuleProposal.from_dict(raw)
            for raw in (data.get("pending_proposals") or [])
            if isinstance(raw, dict)
        ]
        raw_tel = data.get("telemetry") or {}
        if isinstance(raw_tel, dict):
            self._telemetry = {
                str(k): {
                    "last_triggered_at": str(v.get("last_triggered_at") or ""),
                    "last_outcome": str(v.get("last_outcome") or ""),
                }
                for k, v in raw_tel.items()
                if isinstance(v, dict)
            }

    async def async_save(self) -> None:
        payload = {
            "seeded": self._seeded,
            "occupancy_rules": [r.to_dict() for r in self._occupancy_rules],
            "action_rules": [r.to_dict() for r in self._action_rules],
            "pending_proposals": [p.to_dict() for p in self._pending_proposals],
            "telemetry": self._telemetry,
        }
        await self._store.async_save(payload)

    async def async_seed_starter_rules(
        self,
        occupancy_rules: list[OccupancyRule],
        action_rules: list[ActionRule],
    ) -> bool:
        """Seed tunable starter rules once on initial setup; returns True if seeded."""
        if self._seeded:
            return False
        self._occupancy_rules = [
            OccupancyRule.from_dict(r.to_dict()) for r in occupancy_rules
        ]
        self._action_rules = [ActionRule.from_dict(r.to_dict()) for r in action_rules]
        self._seeded = True
        await self.async_save()
        self._notify_rules_changed()
        return True

    def _apply_telemetry(self, rule: OccupancyRule | ActionRule) -> None:
        tel = self._telemetry.get(rule.id)
        if tel:
            rule.last_triggered_at = tel.get("last_triggered_at") or None
            rule.last_outcome = tel.get("last_outcome") or None

    def get_occupancy_rules(self) -> list[OccupancyRule]:
        """Return all stored Occupancy Combiner Engine rules with latest telemetry."""
        out: list[OccupancyRule] = []
        for rule in self._occupancy_rules:
            copy_rule = OccupancyRule.from_dict(rule.to_dict())
            self._apply_telemetry(copy_rule)
            out.append(copy_rule)
        return out

    def get_action_rules(self) -> list[ActionRule]:
        """Return all stored Action Decision Engine rules with latest telemetry."""
        out: list[ActionRule] = []
        for rule in self._action_rules:
            copy_rule = ActionRule.from_dict(rule.to_dict())
            self._apply_telemetry(copy_rule)
            out.append(copy_rule)
        return out

    def get_pending_proposals(self) -> list[RuleProposal]:
        return list(self._pending_proposals)

    async def async_add_proposal(self, proposal: RuleProposal) -> RuleProposal:
        if not proposal.id:
            proposal.id = uuid.uuid4().hex[:10]
        if not proposal.created_at:
            proposal.created_at = dt_util.utcnow().isoformat()
        self._pending_proposals.append(proposal)
        await self.async_save()
        return proposal

    async def async_upsert_occupancy_rule(self, rule: OccupancyRule) -> None:
        self._occupancy_rules = [r for r in self._occupancy_rules if r.id != rule.id]
        self._occupancy_rules.append(rule)
        await self.async_save()
        self._notify_rules_changed()

    async def async_upsert_action_rule(self, rule: ActionRule) -> None:
        self._action_rules = [r for r in self._action_rules if r.id != rule.id]
        self._action_rules.append(rule)
        await self.async_save()
        self._notify_rules_changed()

    async def async_delete_rule(self, rule_id: str) -> bool:
        removed = False
        before_occ = len(self._occupancy_rules)
        self._occupancy_rules = [r for r in self._occupancy_rules if r.id != rule_id]
        if len(self._occupancy_rules) != before_occ:
            removed = True

        before_act = len(self._action_rules)
        self._action_rules = [r for r in self._action_rules if r.id != rule_id]
        if len(self._action_rules) != before_act:
            removed = True

        if removed:
            self._telemetry.pop(rule_id, None)
            await self.async_save()
            self._notify_rules_changed()
        return removed

    async def async_approve_proposal(
        self, proposal_id: str
    ) -> OccupancyRule | ActionRule | str | None:
        """Approve a pending proposal, commit it to active rules, and remove from queue."""
        target = next((p for p in self._pending_proposals if p.id == proposal_id), None)
        if target is None:
            return None

        result: OccupancyRule | ActionRule | str | None = None
        if target.operation == "delete":
            rule_id = str(target.rule.get("id") or "").strip()
            if rule_id:
                self._occupancy_rules = [
                    r for r in self._occupancy_rules if r.id != rule_id
                ]
                self._action_rules = [r for r in self._action_rules if r.id != rule_id]
                self._telemetry.pop(rule_id, None)
                result = rule_id
        elif target.rule_kind == RULE_KIND_OCCUPANCY:
            payload = dict(target.rule)
            payload["source"] = "user_approved"
            rule = OccupancyRule.from_dict(payload)
            self._occupancy_rules = [
                r for r in self._occupancy_rules if r.id != rule.id
            ]
            self._occupancy_rules.append(rule)
            result = rule
        elif target.rule_kind == RULE_KIND_ACTION:
            payload = dict(target.rule)
            payload["source"] = "user_approved"
            rule = ActionRule.from_dict(payload)
            self._action_rules = [r for r in self._action_rules if r.id != rule.id]
            self._action_rules.append(rule)
            result = rule
        else:
            raise RuleSchemaError(f"Unknown rule_kind: '{target.rule_kind}'")

        self._pending_proposals = [
            p for p in self._pending_proposals if p.id != proposal_id
        ]
        await self.async_save()
        self._notify_rules_changed()
        return result

    async def async_reject_proposal(self, proposal_id: str) -> bool:
        before = len(self._pending_proposals)
        self._pending_proposals = [
            p for p in self._pending_proposals if p.id != proposal_id
        ]
        if len(self._pending_proposals) != before:
            await self.async_save()
            return True
        return False

    async def async_record_triggers(
        self,
        triggers: dict[str, str],
        triggered_at: str | None = None,
    ) -> None:
        """Persist last_triggered_at and last_outcome for rules that caused an action."""
        if not triggers:
            return
        ts = triggered_at or dt_util.utcnow().isoformat()
        for rule_id, outcome in triggers.items():
            self._telemetry[rule_id] = {
                "last_triggered_at": ts,
                "last_outcome": outcome,
            }
        await self.async_save()
