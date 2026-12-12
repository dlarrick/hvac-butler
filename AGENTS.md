# Agent Instructions & Operational Constraints — HVAC Butler

## Project Overview
Start by reading [`PROJECT_STRUCTURE.md`](PROJECT_STRUCTURE.md) for repository layout, module responsibilities, and test commands.

## Architectural Boundaries
- **Tier 3 Only:** `hvac-butler` operates strictly at the human context, weather, and occupancy intent layer. It must never implement dual-fuel physics, COP math, or hardware interlocks (those belong to Tier 1 `hvac-crossover` / Tier 2 `hvac-fusion`).
- **Native `schedule.*` Entities Only:** Never subclass Home Assistant's `Schedule` entity. Read native schedules via `schedule.get_schedule` and create/update native storage schedules via Home Assistant's `ScheduleStorageCollection`.
- **Integration-Agnostic with Progressive Enhancement:** Must work with standard HA `climate.*` entities, with automatic progressive enhancement (comfort boost, `schedule_editing` lock check, auto-discovery of spaces) when `hvac_fusion` is installed.

## Home Assistant Integration Invariants
- **Virtual Entity Polling Invariant:** All sensor/button entities must declare `_attr_should_poll = False`.
- **Translation Synchronization Invariant:** `strings.json` and `translations/en.json` must remain 100% identical at all times.
- **Standard UTC Clock:** Use Python's `datetime.now(UTC)` rather than `dt_util.utcnow()`.
- **Enums Over Bare Classifier Strings:** Bare strings used as a category or classifier must be an enum—import from Home Assistant when available (e.g., `AlarmControlPanelState`, `HVACMode`, `MediaPlayerState`, `BinarySensorDeviceClass`, weather `ATTR_CONDITION_*`, `STATE_*`), or define once in `const.py` if internal-only.

## AI-Consumed Data & Deterministic Boundaries
- **Normalize Only What Deterministic Code Executes On:** Before adding canonicalization, alias/synonym tables, synthetic wildcards, or rigid parsers for a field, verify whether deterministic Python actually branches on its semantics (e.g., timestamps for timers, configured `space_id`s for wakeup routing, temperature/mode safety guardrails). If the consumer is another AI agent (notes, playbooks, person names, event descriptions), validate only basic structure/types so storage and UI remain safe—do **not** normalize natural language in code.
- **Keep Learned Semantics in Plain English:** Prefer plain-language context for the AI over deterministic rule DSLs, ASTs, or exhaustive keyword lists.

## Prompt Engineering Philosophy
- **Goals Over Prescriptions:** Lead prompts with clear goals and priority order; let the model reason over `Context` instead of prescribing scenario trees, numeric weather thresholds, or truth tables.
- **Domain Meaning Over Enumeration:** Do not enumerate self-describing JSON inputs, subfields, or trigger types in prose. Document only non-obvious *domain meaning* (authority/priority, gotchas, blind spots, physical/system mechanics) and strict output/guardrail contracts.

## Bug Handling Workflow
When presented with a bug:
1. **Diagnose** root cause.
2. **Present** findings clearly.
3. **Propose** fix options and wait for explicit user approval before editing code.
