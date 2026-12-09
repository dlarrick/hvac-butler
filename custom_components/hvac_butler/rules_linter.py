"""Two-Stage 'Trust, but Verify' Rule Linter & Fresh-Context Adversarial AI Reviewer."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from .guardrails import GuardrailConfig
from .rules_engine import (
    INVALID_ENTITY_STATES,
    RULE_KIND_ACTION,
    RULE_KIND_OCCUPANCY,
    VALID_COMBINATORS,
    ActionRule,
    OccupancyRule,
    RuleSchemaError,
)
from .rules_store import _find_area_entry, resolve_area_entities

_LOGGER = logging.getLogger(__name__)

_BASE_ALARM_STATES = frozenset(
    {
        AlarmControlPanelState.DISARMED.value,
        AlarmControlPanelState.PENDING.value,
        AlarmControlPanelState.ARMING.value,
        AlarmControlPanelState.TRIGGERED.value,
    }
)
_BINARY_VALID_STATES = frozenset({STATE_ON, STATE_OFF})
_DOMAIN_VALID_STATES: dict[str, frozenset[str]] = {
    "light": _BINARY_VALID_STATES,
    "switch": _BINARY_VALID_STATES,
    "binary_sensor": _BINARY_VALID_STATES,
    "input_boolean": _BINARY_VALID_STATES,
    "media_player": frozenset(
        {
            MediaPlayerState.PLAYING.value,
            MediaPlayerState.PAUSED.value,
            MediaPlayerState.IDLE.value,
            "standby",
            MediaPlayerState.OFF.value,
            MediaPlayerState.ON.value,
            MediaPlayerState.BUFFERING.value,
        }
    ),
}


@dataclass(slots=True)
class LintResult:
    """Output of Stage 1 deterministic rule validation."""

    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AdversarialReviewResult:
    """Output of Stage 2 fresh-context adversarial AI review."""

    verdict: str  # "approve" | "revise" | "skipped"
    findings: list[str] = field(default_factory=list)
    suggested_fix: dict[str, Any] | None = None


@dataclass(slots=True)
class TwoStageReviewResult:
    """Combined output of Stage 1 deterministic lint and Stage 2 adversarial review."""

    lint: LintResult
    review: AdversarialReviewResult


def get_supported_alarm_states(
    hass: HomeAssistant, alarm_entity: str | None
) -> set[str]:
    """Return the set of valid alarm states supported by the configured panel."""
    if not alarm_entity:
        return set()
    states = set(_BASE_ALARM_STATES)
    state_obj = hass.states.get(alarm_entity)
    if state_obj is None:
        states.update(
            {
                AlarmControlPanelState.ARMED_HOME.value,
                AlarmControlPanelState.ARMED_AWAY.value,
            }
        )
        return states

    raw_feat = state_obj.attributes.get("supported_features")
    if isinstance(raw_feat, int) and raw_feat > 0:
        if raw_feat & AlarmControlPanelEntityFeature.ARM_HOME:
            states.add(AlarmControlPanelState.ARMED_HOME.value)
        if raw_feat & AlarmControlPanelEntityFeature.ARM_AWAY:
            states.add(AlarmControlPanelState.ARMED_AWAY.value)
        if raw_feat & AlarmControlPanelEntityFeature.ARM_NIGHT:
            states.add(AlarmControlPanelState.ARMED_NIGHT.value)
        if raw_feat & AlarmControlPanelEntityFeature.ARM_CUSTOM_BYPASS:
            states.add(AlarmControlPanelState.ARMED_CUSTOM_BYPASS.value)
        if raw_feat & AlarmControlPanelEntityFeature.ARM_VACATION:
            states.add(AlarmControlPanelState.ARMED_VACATION.value)
    else:
        states.update(
            {
                AlarmControlPanelState.ARMED_HOME.value,
                AlarmControlPanelState.ARMED_AWAY.value,
            }
        )

    cur = str(state_obj.state or "").lower()
    if cur and cur not in INVALID_ENTITY_STATES:
        states.add(cur)
    return states


def _iter_leaves(pred: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    leaves: list[tuple[str, dict[str, Any]]] = []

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
        elif isinstance(val, dict):
            leaves.append((key, val))

    _walk(pred)
    return leaves


def _iter_conjunctive_clauses(pred: dict[str, Any]) -> list[dict[str, Any]]:
    """Return top-level conjunctive (`all`) child clauses."""
    if not isinstance(pred, dict) or len(pred) != 1:
        return []
    key, val = next(iter(pred.items()))
    if key == "all" and isinstance(val, list):
        out: list[dict[str, Any]] = []
        for child in val:
            out.extend(_iter_conjunctive_clauses(child))
        return out
    return [pred]


def _guards_away_states(pred: dict[str, Any], away_states: set[str]) -> bool:
    """Return True if top-level conjunctive clauses exclude all configured away states."""
    if not away_states:
        return True
    excluded: set[str] = set()
    for clause in _iter_conjunctive_clauses(pred):
        key, val = next(iter(clause.items()))
        if key == "alarm" and isinstance(val, dict):
            if "not_in" in val:
                raw = val["not_in"]
                items = [raw] if isinstance(raw, str) else list(raw or [])
                excluded.update(str(x).lower() for x in items)
            if "in" in val:
                raw = val["in"]
                items = [raw] if isinstance(raw, str) else list(raw or [])
                allowed = {str(x).lower() for x in items}
                if allowed.isdisjoint(away_states):
                    return True
        elif key == "not" and isinstance(val, dict) and "alarm" in val:
            a_spec = val["alarm"]
            if isinstance(a_spec, dict) and "in" in a_spec:
                raw = a_spec["in"]
                items = [raw] if isinstance(raw, str) else list(raw or [])
                excluded.update(str(x).lower() for x in items)
    return away_states.issubset(excluded)


def _iter_conjunctive_leaves(pred: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return only leaves that are guaranteed to hold conjunctively (top-level `all`)."""
    leaves: list[tuple[str, dict[str, Any]]] = []

    def _walk(node: Any) -> None:
        if not isinstance(node, dict) or len(node) != 1:
            return
        key, val = next(iter(node.items()))
        if key == "all" and isinstance(val, list):
            for child in val:
                _walk(child)
        elif key not in VALID_COMBINATORS and isinstance(val, dict):
            leaves.append((key, val))

    _walk(pred)
    return leaves


def _extract_state_values(spec: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for k in (
        "in",
        "not_in",
        "changed_to",
        "changed_from",
        "any_in",
        "all_in",
        "none_in",
    ):
        if k not in spec:
            continue
        val = spec[k]
        if isinstance(val, str):
            out.append(val.lower())
        elif isinstance(val, list):
            out.extend(str(v).lower() for v in val)
    return out


def lint_rule(
    hass: HomeAssistant,
    rule_dict: dict[str, Any],
    rule_kind: str,
    *,
    configured_space_ids: set[str],
    alarm_entity: str | None = None,
    guardrails: GuardrailConfig | None = None,
) -> LintResult:
    """Stage 1 deterministic 'Trust, but Verify' rule linter."""
    errors: list[str] = []
    warnings: list[str] = []
    gr = guardrails or GuardrailConfig()

    parsed_occ: OccupancyRule | None = None
    parsed_act: ActionRule | None = None
    try:
        if rule_kind == RULE_KIND_OCCUPANCY:
            parsed_occ = OccupancyRule.from_dict(rule_dict)
        elif rule_kind == RULE_KIND_ACTION:
            parsed_act = ActionRule.from_dict(rule_dict)
        else:
            return LintResult(False, [f"Invalid rule_kind: '{rule_kind}'"], [])
    except RuleSchemaError as err:
        return LintResult(False, [f"Schema error: {err}"], [])

    if parsed_occ is not None:
        if parsed_occ.space_id not in ("$space", "*") and (
            parsed_occ.space_id not in configured_space_ids
        ):
            errors.append(
                f"Unknown space_id '{parsed_occ.space_id}' "
                f"(configured: {sorted(configured_space_ids)})"
            )
        when_pred = parsed_occ.when
    else:
        assert parsed_act is not None
        for sid in parsed_act.then.spaces:
            if sid not in ("$space", "*") and sid not in configured_space_ids:
                errors.append(
                    f"Unknown target space '{sid}' "
                    f"(configured: {sorted(configured_space_ids)})"
                )
        if abs(parsed_act.then.offset_f) > gr.max_ai_delta_f:
            errors.append(
                f"offset_f ({parsed_act.then.offset_f}°F) exceeds guardrail "
                f"max_ai_delta_f ({gr.max_ai_delta_f}°F)"
            )
        if (
            parsed_act.then.comfort_boost_if_below_target_f is not None
            and parsed_act.then.comfort_boost_if_below_target_f < 0
        ):
            errors.append("comfort_boost_if_below_target_f must be >= 0")
        when_pred = parsed_act.when

    ent_reg = er.async_get(hass)
    area_reg = ar.async_get(hass)
    supported_alarm_states = get_supported_alarm_states(hass, alarm_entity)

    leaves = _iter_leaves(when_pred)
    conjunctive_leaves = _iter_conjunctive_leaves(when_pred)
    has_time_window = any(k == "time_window" for k, _ in conjunctive_leaves)
    has_short_edge_bound = any(
        k == "entity"
        and "within_minutes" in s
        and isinstance(s["within_minutes"], (int, float))
        and s["within_minutes"] <= 10
        for k, s in conjunctive_leaves
    )
    uses_light_signal = False
    away_states = {
        s
        for s in (
            AlarmControlPanelState.ARMED_AWAY.value,
            AlarmControlPanelState.ARMED_VACATION.value,
        )
        if s in supported_alarm_states
    }
    guards_armed_away = _guards_away_states(when_pred, away_states)

    for leaf_type, spec in leaves:
        if leaf_type == "entity":
            eid = str(spec["id"]).strip()
            if hass.states.get(eid) is None and ent_reg.async_get(eid) is None:
                errors.append(
                    f"Referenced entity '{eid}' does not exist in Home Assistant"
                )
            domain = eid.split(".", 1)[0].lower() if "." in eid else ""
            if domain == "light":
                uses_light_signal = True
            valid_states = _DOMAIN_VALID_STATES.get(domain)
            if valid_states:
                for st in _extract_state_values(spec):
                    if st not in valid_states:
                        errors.append(
                            f"Invalid state '{st}' for {domain} entity '{eid}' "
                            f"(valid: {sorted(valid_states)})"
                        )
        elif leaf_type == "area_entities":
            area_ref = str(spec["area"]).strip()
            dom = str(spec["domain"]).strip().lower()
            if dom == "light":
                uses_light_signal = True
            area_entry = _find_area_entry(area_reg, area_ref)
            if area_entry is None:
                errors.append(f"HA Area '{area_ref}' does not exist")
            else:
                resolved = resolve_area_entities(
                    hass, area_entry.id, dom, exclude=spec.get("exclude")
                )
                if not resolved:
                    warnings.append(
                        f"HA Area '{area_entry.name}' currently has no enabled "
                        f"'{dom}' entities"
                    )
            valid_states = _DOMAIN_VALID_STATES.get(dom)
            if valid_states:
                for st in _extract_state_values(spec):
                    if st not in valid_states:
                        errors.append(
                            f"Invalid state '{st}' for area_entities domain '{dom}' "
                            f"(valid: {sorted(valid_states)})"
                        )
        elif leaf_type == "alarm":
            if not alarm_entity:
                errors.append(
                    "Rule references 'alarm' but no alarm_entity is configured"
                )
            else:
                for st in _extract_state_values(spec):
                    if st not in supported_alarm_states:
                        errors.append(
                            f"Alarm state '{st}' is not supported by '{alarm_entity}' "
                            f"(supported: {sorted(supported_alarm_states)})"
                        )
        elif leaf_type in ("space_certainty", "space_thermal"):
            sid = str(spec.get("space_id") or "")
            if sid not in ("$space", "*") and sid not in configured_space_ids:
                errors.append(
                    f"Predicate '{leaf_type}' references unknown space '{sid}'"
                )
            if rule_kind == RULE_KIND_OCCUPANCY:
                errors.append(
                    f"Predicate '{leaf_type}' is only valid in Action Decision Engine rules"
                )

    if parsed_occ is not None:
        eff = parsed_occ.effect
        raises_occupied = eff.add_occupied > 0 or (
            eff.min_occupied is not None and eff.min_occupied > 0
        )
        weakens_away = (
            raises_occupied
            or eff.add_unoccupied < 0
            or (eff.max_unoccupied is not None and eff.max_unoccupied < 95)
        )
        if (
            weakens_away
            and alarm_entity
            and parsed_occ.priority >= 100
            and not guards_armed_away
            and not has_short_edge_bound
        ):
            errors.append(
                f"OccupancyRule priority {parsed_occ.priority} >= 100 would override "
                "the priority-100 armed_away safety rule; use priority < 100, guard "
                "alarm not_in ['armed_away'], or bound with a short edge (within_minutes <= 10)"
            )
        if raises_occupied and uses_light_signal and not has_time_window:
            warnings.append(
                "Light-based occupancy rule has no time_window bound; a forgotten "
                "lamp could latch occupancy indefinitely"
            )
    elif parsed_act is not None and alarm_entity and parsed_act.priority >= 90:
        # High-priority ActionRules (>=90) sit at or above starter_shift_unoccupied_high_certainty.
        # Allow unoccupied shifts, no_op holds, contradiction escalation (occupied_gte>=60 &
        # unoccupied_gte>=60), or rules that explicitly guard away states.
        is_safe_away_action = (
            parsed_act.then.action == "no_op"
            or (
                parsed_act.then.action == "conform_schedule"
                and parsed_act.then.schedule == "unoccupied"
            )
            or (
                parsed_act.then.action == "escalate_ai"
                and any(
                    k == "space_certainty"
                    and int(s.get("occupied_gte", 0)) >= 60
                    and int(s.get("unoccupied_gte", 0)) >= 60
                    for k, s in conjunctive_leaves
                )
            )
        )
        if not is_safe_away_action and not guards_armed_away:
            errors.append(
                f"ActionRule priority {parsed_act.priority} >= 90 could override "
                "armed_away vacancy handling; use priority < 90 or guard away alarm states"
            )

    return LintResult(valid=not errors, errors=errors, warnings=warnings)


def _build_adversarial_review_prompt(
    rule_dict: dict[str, Any],
    rule_kind: str,
    operation: str,
    user_intent: str,
    active_rules_summary: dict[str, Any],
    alarm_supported_states: list[str],
    lint_warnings: list[str],
) -> str:
    payload = {
        "proposed": {
            "rule_kind": rule_kind,
            "operation": operation,
            "user_intent": user_intent,
            "rule": rule_dict,
        },
        "deterministic_lint_warnings": lint_warnings,
        "alarm_supported_states": alarm_supported_states,
        "active_rules": active_rules_summary,
    }
    return (
        "You are an independent adversarial code reviewer for HVAC Butler's "
        "deterministic Occupancy Combiner Engine and Action Decision Engine. "
        "You have NO shared history with the rule author.\n\n"
        "Goal: Try to break the proposed rule before the homeowner approves it. "
        "Check for forgotten-lamp latches, away/vacation lighting conflicts, "
        "priority collisions with armed_away or existing rules, oscillation between "
        "occupancy scoring and schedule actions, overly broad HA Area matches, "
        "or mismatches with user intent.\n\n"
        "Return ONLY valid JSON with keys:\n"
        '  "verdict": "approve" | "revise",\n'
        '  "findings": ["short plain-English finding", ...],\n'
        '  "suggested_fix": null | { ...optional revised rule dict... }\n\n'
        f"Context:\n{json.dumps(payload, separators=(',', ':'))}"
    )


async def async_adversarial_review_rule(
    hass: HomeAssistant,
    ai_task_entity: str | None,
    rule_dict: dict[str, Any],
    rule_kind: str,
    *,
    operation: str = "add",
    user_intent: str = "",
    active_rules_summary: dict[str, Any] | None = None,
    alarm_entity: str | None = None,
    lint_warnings: list[str] | None = None,
) -> AdversarialReviewResult:
    """Stage 2 fresh-context adversarial AI review via ai_task.generate_data."""
    if not ai_task_entity:
        return AdversarialReviewResult(
            verdict="skipped",
            findings=[],
            suggested_fix=None,
        )

    instructions = _build_adversarial_review_prompt(
        rule_dict=rule_dict,
        rule_kind=rule_kind,
        operation=operation,
        user_intent=user_intent,
        active_rules_summary=active_rules_summary or {},
        alarm_supported_states=sorted(get_supported_alarm_states(hass, alarm_entity)),
        lint_warnings=lint_warnings or [],
    )
    structure = {
        "verdict": {"selector": {"select": {"options": ["approve", "revise"]}}},
        "findings": {"selector": {"object": {}}},
        "suggested_fix": {"selector": {"object": {}}},
    }

    try:
        response = await hass.services.async_call(
            "ai_task",
            "generate_data",
            {
                "entity_id": ai_task_entity,
                "task_name": "HVAC Butler Adversarial Rule Review",
                "instructions": instructions,
                "structure": structure,
            },
            blocking=True,
            return_response=True,
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning(
            "Adversarial AI rule review unavailable (%s); falling back to deterministic lint",
            err,
        )
        return AdversarialReviewResult(
            verdict="skipped",
            findings=["Adversarial AI review unavailable; deterministic lint only."],
            suggested_fix=None,
        )

    data = response.get("data") if isinstance(response, dict) else None
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict):
        return AdversarialReviewResult(
            verdict="skipped",
            findings=[
                "Adversarial AI review returned non-JSON; deterministic lint only."
            ],
            suggested_fix=None,
        )

    verdict = str(data.get("verdict") or "").strip().lower()
    raw_findings = data.get("findings")
    findings = (
        [str(f) for f in raw_findings if str(f).strip()]
        if isinstance(raw_findings, list)
        else []
    )
    if verdict not in ("approve", "revise"):
        findings.append(
            f"Adversarial reviewer returned unrecognized verdict '{verdict}'; "
            "defaulting safely to 'revise'."
        )
        verdict = "revise"
    suggested_fix = (
        data.get("suggested_fix")
        if isinstance(data.get("suggested_fix"), dict)
        else None
    )
    return AdversarialReviewResult(
        verdict=verdict,
        findings=findings,
        suggested_fix=suggested_fix,
    )


async def async_review_rule_proposal(
    hass: HomeAssistant,
    *,
    ai_task_entity: str | None,
    rule_dict: dict[str, Any],
    rule_kind: str,
    configured_space_ids: set[str],
    operation: str = "add",
    user_intent: str = "",
    active_rules_summary: dict[str, Any] | None = None,
    alarm_entity: str | None = None,
    guardrails: GuardrailConfig | None = None,
) -> TwoStageReviewResult:
    """Run Stage 1 deterministic lint, then Stage 2 fresh-context adversarial AI review."""
    lint = lint_rule(
        hass,
        rule_dict,
        rule_kind,
        configured_space_ids=configured_space_ids,
        alarm_entity=alarm_entity,
        guardrails=guardrails,
    )
    if not lint.valid:
        return TwoStageReviewResult(
            lint=lint,
            review=AdversarialReviewResult(verdict="skipped", findings=[]),
        )

    review = await async_adversarial_review_rule(
        hass,
        ai_task_entity,
        rule_dict,
        rule_kind,
        operation=operation,
        user_intent=user_intent,
        active_rules_summary=active_rules_summary,
        alarm_entity=alarm_entity,
        lint_warnings=lint.warnings,
    )
    if review.suggested_fix is not None:
        fix_lint = lint_rule(
            hass,
            review.suggested_fix,
            rule_kind,
            configured_space_ids=configured_space_ids,
            alarm_entity=alarm_entity,
            guardrails=guardrails,
        )
        if not fix_lint.valid:
            review.findings.append(
                "Adversarial reviewer's suggested_fix failed deterministic lint and was discarded: "
                + "; ".join(fix_lint.errors)
            )
            review.suggested_fix = None
    return TwoStageReviewResult(lint=lint, review=review)
