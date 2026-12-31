# HVAC Butler Habit, Telemetry & Seasonal Tune-Up (Advisor Skill)

## Goal
Conduct a data-driven seasonal tune-up aligned to the home's local climate transitions (or an initial post-setup check-in) over Home Assistant MCP:
1. Audit live entity & sensor health (gone, renamed, stale/not producing, or newly added useful entities) alongside presence history, journal outcomes, and rolling prompt/tool telemetry.
2. Enforce **storage-tier hygiene** (fixing misfiled Calendar / Notebook / Almanac items).
3. Perform **seasonal Notebook transitions** (promoting active-season rules from the House Almanac and retiring off-season ones—keeping relevant facts from **both** heating and cooling active during shoulder seasons).
4. Tune space presence sensors, `default_mode`, or weather failover, and schedule the next climate-transition check-in.

## Safety, Evidence & Confirmation Rules
1. Start by calling `hvac_butler__get_snapshot` and `repairs__get_issues`.
2. **Rely on evidence, not theory:** Base every recommendation on actual data from `telemetry`, `recent_journal`, `recent_briefings`, `hvac_butler__get_presence_history`, and `hvac_butler__get_space_schedules`.
3. Before writing any updates, export a safety backup via `hvac_butler__export_config_backup`.
4. Always present findings and confirm changes with the homeowner before calling write tools.
5. For GUI-only edits (`ai_task_entity`, hard safety bounds, adding/deleting spaces), call `hvac_butler__get_ui_structure` so you cite verbatim UI menus and `Save & Finish`.

---

## Workflow

### 1. Gather Empirical Evidence
1. Inspect `telemetry`, `recent_journal`, `recent_briefings`, `notebook`, `almanac.entries`, `calendar_events`, and `advisor_checkins` from `hvac_butler__get_snapshot`.
2. Call `hvac_butler__get_presence_history` over representative recent windows (passing `include_journal_days: 7` on one call, and including space `climate.*` entity IDs if you want to inspect thermostat/preset overrides as well).

### 2. Entity & Sensor Health Audit (Gone, Renamed, Stale, or Newly Added)
Run a quick read-only scan via `homeassistant__render_template` (or `search__search`) across configured entities (`presence_sensors`, `weather_entity`, `weather_fallback_entities`, `alarm_control_panel`, `calendars`, `climate_entity`, baseline `schedule.*`), every `entity_id` cited in `notebook` / `almanac.entries`, and relevant HA Areas, checking for four concrete issues:
1. **Gone (deleted/missing):** Any configured entity or Notebook/Almanac-cited `entity_id` that no longer exists in Home Assistant.
2. **Renamed (replaced/re-paired):** A missing configured or Notebook-cited `entity_id` with a similarly named replacement in the same HA Area or device (e.g., `_occupancy_2` or a new integration slug after re-pairing)—propose the exact replacement so watches, `presence_sensors`, weather failover, and Notebook rules don't silently go blind.
3. **Not producing (stale/dead/stuck):** Entities that still exist but are persistently `unavailable`/`unknown`, show zero transitions across `get_presence_history` where activity is expected (dead battery, unplugged sensor, stale `person.*`/`device_tracker.*`), or weather providers failing over silently in `weather_status` / `repairs__get_issues`.
4. **New & useful (unwired additions):** Newly added presence/motion/mmWave `binary_sensor.*`, door/window contacts, smart `light.*`/`media_player.*`/`switch.*`, `weather.*`, `calendar.*`, or `person.*` entities not yet wired into `presence_sensors`, weather failover, `config.calendars`, or Almanac `sensors`—especially anything that closes a previously logged `blind_spots` gap. *(If `hvac_fusion_installed` is `true` and you spot a new room temperature or intra-space occupancy sensor, also mention `fusion_commissioning_and_sensors`.)*

*(For GUI-only bindings such as `climate_entity`, `alarm_control_panel`, or `calendars`, call `hvac_butler__get_ui_structure`.)*

### 3. Storage-Tier Hygiene Audit (Explicitly Flag Misfiled Items)
Review every entry across `notebook`, `almanac.entries`, and `calendar_events` and flag concrete violations:
- **Standing Notebook note describing a dated, redundant, or recurring event** (e.g., *"Kids at camp July 10–20"*, *"Guests every third weekend"*) → You cannot add household events to `calendar.hvac_butler_notes` via MCP (`hvac_butler__update_advisor_checkins` only creates Advisor review reminders that HVAC planners ignore). If a synced calendar **already covers** the event, flag the Notebook note as redundant and propose deleting it. For **concrete dated/one-off events** not yet on a calendar, ask the homeowner to record them via **Call Butler** or an external Home Assistant calendar and delete the Notebook note once in place (or with explicit confirmation). For **uncovered recurring, conditional, or irregular patterns**, point out that Butler or external calendar events are more token-efficient when feasible, but tolerate keeping the note in Butler's Notebook when the pattern is not amenable to strict calendar-recurrence syntax or the homeowner prefers it there.
- **Tactical actionable runtime rule buried inside the House Almanac** (something Nightly, Intraday, or Calendar Triage actually needs to act on right now, e.g., tracker reliability, active-season room quirks, or a watchable lamp) → distill into a crisp 1-line Notebook note (with exact `entity_id`s) while keeping the full rationale in the Almanac.
- **Bulky structural/hardware/historical prose or off-season rules sitting in the Notebook** (e.g., equipment model numbers, why pet safety bounds exist, winter draft rules in July) → archive/move to the House Almanac and delete from Notebook to eliminate routine prompt bloat.
- **Duplicate global safety bounds in Notebook:** Whole-house `min_heat_temp`/`max_cool_temp` are already injected in `guardrails` and enforced deterministically—keep only the *rationale* in Almanac `household` (and keep a space Notebook note only when stricter than global bounds).
- **Repeated non-recurring events cluttering `calendar.hvac_butler_notes`:** Flag repeated individual (non-recurring) events on Butler's calendar representing something that is actually recurring (e.g., repeated *"at office"* or weekly entries) so the homeowner can take it up with **Call Butler**—cleaning up the duplicates and moving the pattern to a recurring external calendar event, household Notebook rule, or baseline schedule instead.
- **Unprefixed `room_overrides` `override_id`s in Notebook notes or playbooks:** Whenever a Notebook note or playbook instructs Butler to emit `hvac_fusion` `room_overrides` with a named `override_id`, require the `'butler:<slug>'` prefix (e.g., `'butler:cold_day_warmup'`)—Butler deterministically rejects unprefixed IDs so its overrides stay isolated from human/external overrides.

### 4. Prompt & Tool Telemetry Meta-Analysis (`telemetry` in Snapshot)
Lead with `telemetry.season_90d` (the 90-day seasonal aggregate so deep-season heating/cooling patterns aren't hidden by recent shoulder weeks), using the top-level `telemetry.by_context` and `telemetry.tool_calls` (recent 30-day window) to verify recent tweaks or an initial post-setup check-in:
1. **Frequently requested tools/targets (`telemetry.tool_calls`):**
   - If runtime (`nightly` / `intraday:*`) repeatedly calls `homeassistant__render_template` or `search__search` on a specific unconfigured entity (e.g., a reading lamp or door sensor), propose promoting it into that space's `presence_sensors` (via `hvac_butler__update_space_config`) or recording its exact `entity_id` in a crisp Notebook note or calendar event so runtime agents automatically inline its live state without extra tool round-trips.
   - If `call_butler:general` repeatedly pulls a specific Almanac slug via `get_almanac_entries`, check whether a 1-line summary belongs in Notebook.
   - If an Almanac entry is never pulled and never needed by runtime, that's healthy—confirm it stays out of Notebook.
2. **High no-op wake rates & retries (`telemetry.by_context["intraday:*"].noop_rate`, `retries`):**
   - High `noop_rate` (e.g., `> 0.70` with many runs) on `intraday:watch_triggered` indicates overly twitchy presence sensors, missing duration/debounce guidance (e.g., `for_minutes`), or noisy single-sensor triggers. Cross-check `recent_journal` and `get_presence_history` to recommend sensor cleanup (`update_space_config`, preserving kept sensors) or a tighter Notebook watch hint.
   - Elevated `retries` (`retry_breakdown.validation` or `parse`) indicate the configured `ai_task` model is struggling with JSON or watch-trigger constraints (consider raising thinking level or switching to a stronger model).
3. **Prompt section sizes (`avg_section_chars`):**
   - Flag if inline `house` + `<space>` Notebook notes (excluding `playbook` entries, which are only injected when relevant) have grown bloated—aim for crisp, scannable active-season bullets (roughly `~1,500 chars` as a soft guideline, without over-pruning legitimate tactical rules)—or if `almanac_index` summaries have gotten wordy.

### 5. Presence & Habit Mining
Compare `get_presence_history` + `recent_briefings` + `recent_journal` against current space configs and baseline schedules:
- Are any `default_mode: "occupied"` spaces empty >80% of days (candidates for `default_mode: "unoccupied"`), or vice versa?
- Are manual overrides or `comfort_boost` taps repeating at the same time of day/week? If baseline 7-day schedules need tuning, follow **`schedule_efficiency_audit`**.
- Record notable durable habit findings in House Almanac (`household` or `schedule_rationale`).

### 6. Seasonal Check-In & Notebook Transition
When approaching a local seasonal transition (heating onset, spring shoulder, cooling onset, or fall shoulder—not a one-size-fits-all calendar date across climates or hemispheres):
1. Read Almanac `seasonal_guidance` and `layout`. If the home's typical local climate-transition dates aren't recorded yet, confirm them with the homeowner (informed by their location/climate) and save them in `seasonal_guidance`.
2. **Retire strictly off-season tactical notes** from Butler's Notebook (confirming their permanent copy is preserved in Almanac `seasonal_guidance`).
3. **Promote incoming-season tactical notes** from Almanac `seasonal_guidance` into crisp 1–2 line Notebook bullets. **Shoulder seasons are not binary:** during shoulder transitions, keep relevant tactical facts from **both** heating and cooling seasons active in Butler's Notebook when days can swing between morning heat and afternoon/evening cooling or passive ventilation, retiring only deep-season rules that won't apply until the next full heating or cooling season.
4. Review whether 7-day baseline schedules (`get_space_schedules`) need seasonal setpoint adjustments.
5. **Seasonal producer shutdown / return-to-service** *(when `hvac_fusion` is installed)*: Inspect `producers` via `hvac_fusion__get_diagnostic_snapshot` and check whether any producer should be marked `offline: true` for planned seasonal shutdown (e.g., a dedicated heating boiler/furnace during summer cooling) or brought back `offline: false` ahead of the incoming heating/cooling season. Apply confirmed changes via `hvac_fusion__update_calibration` (`producers.<id>.offline`)—never suggest deleting a producer or hacking tariffs for seasonal shutdowns or temporary equipment outages.

### 7. Apply Updates & Schedule Next Check-In
1. Apply confirmed updates via `hvac_butler__update_almanac`, `hvac_butler__update_notebook`, `hvac_butler__update_space_config`, and/or `hvac_butler__update_weather_hierarchy`.
2. Clear any completed due check-in via `hvac_butler__update_advisor_checkins` to dismiss its persistent notification.
3. With homeowner consent, schedule the next check-in (or top up the full **4-transition annual cycle**: Spring Shoulder, Summer Cooling, Fall Shoulder, Winter Heating) via `hvac_butler__update_advisor_checkins` (`advisor_topic: "butler_habit_and_tuneup_review"`) anchored to the **home's typical local climate transitions** (biased to **weekends**, e.g., Saturday, from Almanac `seasonal_guidance` / confirmed with the homeowner)—**never** as a fixed duration after today's run (which drifts whenever a check-in happens early or late) and not as a universal fixed date across climates.
