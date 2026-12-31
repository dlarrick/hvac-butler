# HVAC Butler — Project Structure & Architecture

`hvac-butler` is a Home Assistant custom component (Tier 3 Context & Intent Supervisor) designed to operate independently of Tier 1 (`hvac-crossover`) and Tier 2 (`hvac-fusion`) via standard Home Assistant interfaces (`ai_task.*`, `schedule.*`, `climate.*`, `weather.*`, `alarm_control_panel.*`, `binary_sensor.*`).

## 1. Directory Structure

```text
hvac-butler/
├── .github/
│   └── workflows/
│       ├── test.yml                    # GitHub Actions CI (pre-commit ruff & pytest)
│       └── validate.yml                # GitHub Actions CI (HACS & Home Assistant Hassfest validation)
├── .gitignore
├── .pre-commit-config.yaml             # Pre-commit hooks (ruff lint/format, yaml, whitespace)
├── AGENTS.md                           # AI operational rules and architectural invariants
├── LICENSE                             # MIT License
├── PROJECT_STRUCTURE.md                # Permanent repository layout and architecture map
├── README.md                           # Project overview and planned enhancements
├── hacs.json                           # HACS integration metadata
├── pytest.ini                          # Pytest runner configuration
├── requirements-test.txt               # Test dependencies
├── custom_components/
│   └── hvac_butler/
│       ├── advisor_guides/             # Bundled offline fallback Advisor guides (House Tour, Tune-Up, Schedule Audit)
│       ├── brand/                      # Brand assets (icon.png, icon@2x.png, logo.png, logo@2x.png)
│       ├── frontend/                   # Built Lovelace card bundle (hvac-butler-cards.js)
│       ├── __init__.py                 # Integration entry setup/unload, frontend & WebSocket registration
│       ├── advisor_store.py            # ETag + SHA-256 hosted Advisor guide loader with bundled offline fallback
│       ├── ai_validation.py            # Pure-logic AI JSON extraction, emission validators & fingerprint comparison
│       ├── almanac_store.py            # Lock-protected co-managed House Almanac store (named plain-Markdown entries)
│       ├── briefing_service.py         # Call Butler conversational briefing, commit & external calendar triage
│       ├── butler_llm_api.py           # Private read-only HA lookup API (HA tools, Almanac batch read, setup help, telemetry)
│       ├── butler_mcp_io.py            # Admin MCP snapshot, presence history, guarded baseline schedules & backup/restore I/O
│       ├── button.py                   # On-demand "Run nightly plan now" & "Run intraday check now" buttons
│       ├── calendar.py                 # Standard HA CalendarEntity (calendar.hvac_butler_notes, delete-only UI)
│       ├── calendar_store.py           # HA Store-backed Butler calendar events, advisor_checkin reminders & boundary triggers
│       ├── config_flow.py              # Initial onboarding & 2-menu Options Flow (with hvac_fusion auto-discovery)
│       ├── const.py                    # Domain constants, enums, config keys, and baked-in defaults
│       ├── coordinator.py              # Core coordinator lifecycle, AI transport, WatchManager dispatch & check-in notifications
│       ├── diagnostics.py              # Standard HA Diagnostics download (config, occupancy, notebook, almanac, telemetry, journal)
│       ├── external_calendars.py       # Read-only HA calendar.* reader, diffing & clarification tracking store
│       ├── frontend_loader.py          # Content-hashed auto-registration for hvac-butler-cards.js
│       ├── guardrails.py               # Deterministic 'Trust, but Verify' validator & clamping
│       ├── health_monitor.py           # Proactive auto-clearing HA Repair Issues (entities, schedules, stuck locks)
│       ├── heuristics.py               # Pure-Python deterministic non-AI fallback planners
│       ├── journal.py                  # HA Store-backed 7-day versioned rolling activity journal
│       ├── llm.py                      # Admin-only native HA MCP tools (13 tools on LLM_API_HOME_ASSISTANT, excluded from Assist)
│       ├── manifest.json               # Home Assistant integration manifest
│       ├── notebook_store.py           # HA Store-backed standing house & space guidance (Butler's Notebook)
│       ├── planner_runner.py           # Nightly Macro-Planner & Intraday Plan-Revision execution loops
│       ├── prompts.py                  # Pure-Python prefix-cache-friendly prompt & compact context builders
│       ├── schedule_store.py           # Native HA schedule.get_schedule reader & ScheduleStorageCollection writer
│       ├── schedule_utils.py           # Schedule block parsing, slicing, merging, HA payloads
│       ├── sensor.py                   # Observability sensors (status, daily_plan_summary, intraday_explanation, notebook, almanac)
│       ├── store_utils.py              # Shared serialization helpers, UTC/float parsing, calendar times & JsonStoreBase
│       ├── strings.json                # Source UI translation strings
│       ├── telemetry.py                # 90-day rolling prompt-section, no-op wake & tool-call telemetry store (30d/90d views)
│       ├── translations/
│       │   └── en.json                 # English UI translation strings (mirrors strings.json)
│       ├── ui_structure.py             # Live Options Flow UI navigation tree generated verbatim from strings.json
│       ├── watch_engine.py             # Pure-Python dual-axis certainty scorer, ephemeral watch engine & capability export
│       ├── watch_manager.py            # HA runtime watch manager, signal hygiene & on-demand Area subscriptions
│       ├── weather_runtime.py          # HA weather adapter: ordered failover, Repair Issues & debounced recovery
│       └── websocket_api.py            # WebSocket API (hvac_butler/journal, hvac_butler/run_plan, subscribe, brief, brief_commit)
├── frontend/                           # Vite + Lit + TypeScript source for custom:hvac-butler-card
│   ├── package.json
│   ├── tsconfig.json
│   ├── vite.config.ts
│   └── src/
│       ├── assets/
│       │   └── butler-head.ts          # Extracted circular Butler head avatar data URI
│       ├── components/
│       │   ├── butler-brief-modal.ts   # "Call Butler" interactive Q&A briefing modal
│       │   ├── butler-detail-modal.ts  # Full-context modal (selected space + diffs, other spaces, raw JSON)
│       │   └── butler-timeline-view.ts # Pinned latest Plan bar + scrollable space-scoped timeline
│       ├── styles/
│       │   └── shared-styles.ts        # Shared modal shell (z-index: 9999) and journal badge CSS
│       ├── utils/
│       │   ├── ha.ts                   # Shared HA WebSocket error extraction & Butler sensor matching
│       │   └── timeline.ts             # Grouping, timestamp formatting, trigger badges & block diff helpers
│       ├── hvac-butler-card.ts         # Main card shell (compact header, Call Butler, space selector, actions)
│       ├── index.ts                    # Card registration & HA card picker metadata
│       └── types.ts                    # Versioned journal, briefing & HA TypeScript types
└── tests/
    ├── conftest.py                     # Pytest Home Assistant harness fixtures
    ├── test_advisor_checkins.py        # Calendar-backed Advisor check-in seeding, isolation & one-shot notification tests
    ├── test_almanac.py                 # Co-managed House Almanac store & sensor tests
    ├── test_butler_llm_api.py          # Private read-only native LLM tools, O(1) checks & watch remediation tests
    ├── test_calendar.py                # Calendar store, CalendarEntity, Call Butler briefing & day_notes tests
    ├── test_config_flow.py             # Onboarding, hvac_fusion pre-population, 2-menu Options Flow tests
    ├── test_coordinator.py             # End-to-end nightly plan, native schedule write, intraday & shadow-mode tests
    ├── test_diagnostics.py             # Standard HA Diagnostics export tests
    ├── test_external_calendars.py      # External calendar scan, AI triage, time/content sync, deletes & Q&A tests
    ├── test_fusion_levers.py           # Progressive-enhancement hvac_fusion room_overrides & non-cancellation tests
    ├── test_guardrails.py              # Directed deadband, hard bounds, mode coercion, delta clamp, fallback tests
    ├── test_health_monitor.py          # Proactive Repair Issues for missing/unavailable entities, schedules & stuck locks
    ├── test_heuristics.py              # Deterministic non-AI heuristic fallback & LLM outage degradation tests
    ├── test_journal.py                 # Journal persistence, pruning, schema versioning, and WebSocket API tests
    ├── test_llm_mcp.py                 # Admin MCP tools, Assist isolation, OpenAPI parity, Advisor store & backup/restore tests
    ├── test_notebook.py                # Standing Notebook store, sensor, live inventory & Call Butler note_actions tests
    ├── test_problem_space_audit.py     # Prompt/prefix contracts, guardrail fuzzing, calendar/rrule/DST matrix, coordinator seams & Butler<->Fusion contracts
    ├── test_prompts.py                 # Forecast condensation, nightly/intraday/briefing prompt & watch contract tests
    ├── test_schedule_utils.py          # Time parsing, slicing, merging, 7-day payload tests
    ├── test_telemetry_and_hygiene.py   # Prefix caching, matches_plan trimming, BriefingMode & rolling telemetry tests
    ├── test_token_economy_scenarios.py # Wake & token-economy scenarios (silent lease renewal, alarm echoes, single-call replan, entity mining, retries)
    ├── test_watch_engine.py            # Pure-Python dual-axis certainty, watch triggers, capabilities & validation tests
    ├── test_watch_manager.py           # WatchManager hygiene, on-demand Area watches, anti-spam & baseline edit tests
    └── test_weather_resilience.py      # Weather failover, anti-hallucination, recovery re-plan, degraded temp & Repair Issue tests
```

## 2. Developer Quick Reference

```bash
# Run Python test suite
PYTHONPATH=. ./venv/bin/pytest

# Typecheck and build frontend card bundle
npm --prefix frontend run typecheck && npm --prefix frontend run build
```
