# HVAC Butler House Tour & Onboarding (Advisor Skill)

## Goal
Run an interactive House Tour (initial onboarding or post-hardware-change re-tour) over Home Assistant MCP to understand the home's people, rooms, sensors, weather providers, and habits—then file each detail cleanly into the right storage tier (**House Almanac**, **Butler's Notebook**, **Calendar**, or **Hard Safety Bounds**) without bloating routine prompts.

## Safety, Interview & Confirmation Rules
1. Start by calling `hvac_butler__get_snapshot` and `repairs__get_issues` (plus `hvac_fusion__get_diagnostic_snapshot` if `hvac_fusion_installed` is `true`).
2. **Check the House Almanac first:** Before asking interview questions, read `almanac.entries` and `notebook` in the snapshot. If a House Tour was already completed, briefly summarize what is already on file and ask what changed (new sensors, new routines, new season, guests, etc.) instead of re-asking answered questions.
3. **Interview, don't guess:** Home Assistant sees entities, not household dynamics, unconditioned rooms, phone-carrying habits, or why a temperature limit exists. Up front, invite the homeowner to share or point to any existing home notes they already have; otherwise interview in short, focused rounds (**2–4 brief, single-part questions per round**, avoiding nested multi-part sub-questions).
4. Before making configuration or memory writes, export a safety snapshot with `hvac_butler__export_config_backup` (restorable via `hvac_butler__restore_config_backup` on the same installed version).
5. Always confirm proposed changes with the homeowner before calling write tools.
6. **GUI-only boundaries:** Changing `ai_task_entity`, editing hard temperature safety bounds (`min_heat_temp`, `max_heat_temp`, `min_cool_temp`, `max_cool_temp`, `max_ai_delta_f`), adding/deleting spaces, and changing a space's `climate_entity` are intentionally GUI-only. Call `hvac_butler__get_ui_structure` before walking the homeowner through any UI edit so you cite verbatim menus, field labels, and the `Save & Finish` commit step.

---

## The Storage-Tier Placement Rules (Apply Strictly)

Every piece of knowledge belongs in **one** primary tier—never duplicate across tiers:

| Tier | What Belongs Here | What Does **NOT** Belong Here |
| :--- | :--- | :--- |
| **Hard Safety Bounds** *(Global Settings, GUI-only)* | Whole-house freeze, pet, or houseplant absolute temperature limits (`min_heat_temp`, `max_cool_temp`). Enforced deterministically even during AI outages. | Do **not** duplicate whole-house safety bounds in Butler's Notebook. (Put a 1-line space note in Notebook only if a single space needs a *stricter* limit than global bounds.) |
| **7-Day Baseline Schedules** (`occupied_schedule` / `unoccupied_schedule`) | Comfort temperatures *when a space is occupied* vs. setback temperatures *when a space is empty*. | Do **not** bake one person's away workweek into `occupied_schedule` when another household member or guest may be home—Butler picks `occupied` vs. `unoccupied` dynamically from who is actually home. |
| **Butler / External Calendar** (`calendar.hvac_butler_notes` or synced HA `calendar.*`) | Concrete dated exceptions (trips, guests, medical/WFH days) and scheduled Advisor review reminders. **MCP limit:** You cannot add household events to `calendar.hvac_butler_notes` via MCP (`hvac_butler__update_advisor_checkins` only manages Advisor review reminders ignored by HVAC planners)—have the homeowner add household events via **Call Butler** (dated one-offs) or a synced external HA calendar (dated or recurring). | Do **not** use `hvac_butler__update_advisor_checkins` for household events, and do **not** advise the homeowner to log weekly standing routines like *"at office Mon–Thu"* as individual Butler calendar entries (use baseline schedules, a recurring external calendar, or Notebook roster notes instead). *(Fuzzy/conditional recurring patterns not amenable to calendar recurrence can stay in Notebook.)* |
| **Butler's Notebook** *(Little Black Book — inline on routine checks)* | **Notebook Litmus Test:** Include *only* if Nightly, Intraday, or Calendar Triage will actually change a schedule, `comfort_boost`, `watch`, or calendar triage decision because of it. Keep entries crisp (1–2 lines), active-season only, with verified exact `entity_id`s / `area_id`s. Scope to `house` (for roster, calendar ownership, cross-space coordination), `<space_id>` (single-space quirks), or `playbook` (named reusable event/scenario procedures referenced by calendar events or multi-step coordination across spaces, regardless of length). | Hardware model names, architectural history, sensor calibration math, why safety bounds exist, window interlocks already handled deterministically, or off-season rules. |
| **House Almanac** *(Library ledger — never sent to Nightly/Intraday)* | Durable structural, mechanical, empirical, and strategic reference: architectural layout, unconditioned/high-solar rooms, pet/plant safety rationale, sensor placement & blind-spot notes, year-round seasonal habits (both winter and summer), equipment notes, and schedule design rationale. Soft starter slugs: `layout`, `household`, `equipment`, `sensors`, `seasonal_guidance`, `calibration_log`, `schedule_rationale`, `blind_spots`. | Tactical daily instructions that runtime planners need every day (distill those into 1 concise line in Notebook). |

---

## Workflow

### 1. Discovery (Bulk Read-Only Scan First)
Use `homeassistant__render_template` (when available—faster and richer than `search__search`, which caps at 5 results per page) or `search__search` to discover:
- `weather.*` entities (primary + independent backup providers)
- `calendar.*` entities (personal vs. shared household calendars)
- `person.*` / `device_tracker.*` and `alarm_control_panel.*` entities
- Presence/occupancy/motion `binary_sensor.*`, smart `light.*`, `media_player.*`, `switch.*`, and door/window contact sensors grouped by HA Area.

### 2. Weather Failover Hierarchy
1. Inspect `config.weather_entity`, `config.weather_fallback_entities`, and `weather_status` in the snapshot.
2. Check **failure-domain independence**: any backup weather provider must come from an independent upstream source (e.g., NWS + Met.no or PirateWeather)—two feeds from the same cloud service share the same outage domain and are useless as a fallback.
3. With homeowner confirmation, update via `hvac_butler__update_weather_hierarchy`.

### 3. Household, Routines, Safety Bounds & Calendars
Interview concisely (skip anything already in Almanac/Notebook):
1. **Household roster & typical patterns:** Who lives in the home? Typical work/WFH/school patterns (and which spaces people work/relax in)?
2. **Asymmetric tracker & calendar reliability:** Does each person reliably carry their phone (or leave it home so `not_home` is reliable while `home` is not)? Which external calendars are thorough vs. sparse, and who owns each?
3. **Pets, houseplants & comfort priorities:** Are there pets, plants, or instruments requiring tighter whole-house safety bounds (guide via `hvac_butler__get_ui_structure` if Global Settings need tightening, and record the *why* in Almanac `household`) or a space-specific bound?
4. **External calendar monitoring:** Check `config.calendars` (adding/removing calendars is in Global Settings via `hvac_butler__get_ui_structure`).

### 4. Architectural Quirks, Space Presence Sensors & Seasonal Habits
For each configured space (plus adjacent unconditioned spaces like sunrooms, basements, or garages):
1. **Layout & thermal coupling:** Open stairwells, flanked/passive rooms, unconditioned high-solar rooms, or interior doors whose state adds meaningful heating/cooling load.
2. **Presence sensor curation (`hvac_butler__update_space_config`):**
   - Review each space's `presence_sensors` and `default_mode` (`occupied` vs. `unoccupied` for guest/rarely-used rooms).
   - Note that `hvac_butler`'s `presence_sensors` govern **whole-space occupied vs. unoccupied intent** (distinct from `hvac_fusion`'s `occupancy_sensors`, which weight intra-space room temperatures).
   - Verify exact `entity_id`s and `area_id`s for any lamps, TVs, or door/motion sensors mentioned in rules.
3. **Seasonal habits & local climate transitions:** Capture heating, cooling, and shoulder-season habits—plus the home's typical local climate-transition dates (heating onset, spring shoulder, cooling onset, fall shoulder for their climate/hemisphere)—permanently in Almanac `seasonal_guidance`, and put **only the currently active season's** tactical bullets into Butler's Notebook *(during shoulder seasons, relevant facts from both heating and cooling may need to stay active)*.
4. **Hardware blind spots:** Log any space lacking reliable occupancy sensors or ambient thermometers in Almanac `blind_spots`.

### 5. Write Almanac, Lean Notebook & Schedule Next Check-In
1. **Update House Almanac (`hvac_butler__update_almanac`):** Write clean, human-readable Markdown with a 1-sentence `summary` for Call Butler's compact index (homeowners browse Almanac entries directly on `sensor.hvac_butler_house_almanac`).
2. **Update Butler's Notebook (`hvac_butler__update_notebook`):** Apply the **Notebook Litmus Test** ruthlessly—keep total `house` notes tight, scannable, and active-season only, citing verified exact `entity_id`s wherever a rule references an entity (Nightly/Intraday automatically inline live state for exact `entity_id`s mentioned in active Notebook notes or calendar events, avoiding extra tool round-trips). Whenever a note or playbook instructs Butler to emit `hvac_fusion` `room_overrides` with a named `override_id`, always use the `'butler:<slug>'` prefix (e.g., `'butler:cold_day_warmup'`; Butler rejects unprefixed IDs).
3. **Complete due initial check-in & schedule the next one (`hvac_butler__update_advisor_checkins`):**
   - Check `advisor_checkins` in the snapshot and delete any completed due check-in to dismiss its HA persistent notification.
   - With homeowner consent, schedule follow-up check-ins anchored to the home's **typical local climate transitions** recorded in `seasonal_guidance` (biased to **weekends**, e.g., Saturday, rather than drifting fixed offsets). Offer to schedule the full **4-transition annual cycle** (Spring Shoulder, Summer Cooling, Fall Shoulder, Winter Heating)—plus an initial ~30-day post-setup tune-up—up front in one batch if the homeowner prefers seeing the full annual cadence on the calendar.
4. **Cross-integration handoff:** If `hvac_fusion_installed` is `true`, mention that you can also run `fusion_commissioning_and_sensors` / `fusion_physics_calibration` (if not already completed) using the House Almanac facts just recorded.
