# 7-Day Schedule & Efficiency Audit (Advisor Skill)

## Goal
Audit and optimize a home's 7-day native Home Assistant `schedule.*` entities across whichever integrations are installed (`hvac_fusion`, `hvac_butler`, or both), keeping **tractable plant-physics and metered-cost analysis** cleanly separated from **tentative observed-behavior inferences**.

---

## Epistemic Boundaries & Safety Rules (Read First)

1. **Maintain a hard boundary between the two analytical lenses:**
   - **Lens A — Plant Physics & Metered Cost** *(full dual-fuel/hydronic scope when `hvac_fusion` is installed; general setback/recovery principles apply standalone)*: Grounded in equipment physics, metered utility cost, and Recorder runtime/recovery data.
   - **Lens B — Observed Household Behavior & Almanac Constraints** *(when `hvac_butler` is installed)*: Inherently **nebulous and bounded by sensor blind spots** (phones left at home, uninstrumented rooms, pets, guests, holidays, or short history windows). Treat every behavior inference strictly as a **falsifiable hypothesis**—cite the exact entity, date/count, or journal observations behind it so the homeowner can confirm or refute it. Never silently rewrite schedules around assumed habits.
2. **Tag every proposed change by lens:** Label each recommendation clearly as `[Physics/Cost]`, `[Observed Behavior — confirm]`, or `[Wiring/Safety]` with its supporting data so the homeowner can accept, tweak, or refute each piece independently.
3. **Respect House Almanac & safety bounds** *(when `hvac_butler` is installed)*: Read `almanac.entries` first (especially `household`, `layout`, `equipment`, `schedule_rationale`). Never propose setbacks that violate pet/plant limits, known cold-room sensitivities, or homeowner comfort priorities. If an Almanac limit is stricter than configured global `guardrails`, call `hvac_butler__get_ui_structure` and guide the homeowner to tighten the GUI-only safety bounds in Global Settings.
4. **Never write to read-only or Butler-owned schedules:**
   - **`is_butler_owned: true` / `is_dynamic: true`:** Managed dynamically on a rolling ~2-day window (empty future weekdays `[]` are normal and intentional). Always audit and edit the underlying static baseline presets (`editable: true`).
   - **`is_yaml: true` / `is_foreign: true` / `locked_for_editing: true`:** Read-only; flag any non-HVAC (`is_foreign`) schedule accidentally bound to a space, and explain clearly if a schedule cannot be edited via MCP.
5. **Confirm before editing:** Present a concise before/after summary by space, schedule, and weekday with cited evidence and plain-English rationale, and keep a copy of the original blocks from `get_space_schedules` so changes are trivially reversible.

---

## Lens A — Plant Physics & Efficiency Principles (Tractable / Metered)

### 1. Setback Depth vs. Thermal Mass ($\tau$) *(All Systems)*
- Typical residential spaces have thermal time constants of ~30–50+ hours, so over a 6–8 hour night the average indoor temperature drops by only about **half** the setback depth—saving roughly **4–8% of daily envelope loss**.
- Avoid aggressive deep setbacks for brief 1–2 hour absences or routine nights in high-thermal-mass spaces or with heat pumps/hydronic loops, where a hard morning recovery penalty can erase the thin overnight saving.
- **Rule of thumb:** Reserve deep setbacks for multi-day absences or spaces vacant most of the day. For routine nights, **shallow setbacks (`2–3°F`)** plus an **earlier evening coast-down (30–45 min before bed)** usually win on both cost and morning comfort.

### 2. Non-Hermetic Spaces & Clean Coverage *(All Systems)*
- Open stairwells—and to a lesser degree uninsulated interior floors or passive convective floor registers—drive stack effect (lower floors carry extra load while upper floors receive rising heat), and passively flanked interior rooms rely on adjacent spaces. Check neighbor impact before aggressively setting back a lower or flanking space.
- Every edited static weekday should cover `00:00:00` to `24:00:00` cleanly without unintended gaps or overlaps (**`hvac_fusion` turns a Space `off` during any unconfigured schedule gap**). In `heat_cool` mode, preserve at least `min_deadband` (default `3.0°F`) between `heat_to` and `cool_to`, and keep all setpoints within configured bounds.

### 3. Dual-Fuel & Multi-Zone Plant Physics *(When `hvac_fusion` Is Installed)*
- **Inverter Heat Pump Part-Load vs. Full-Load COP Trap:** Inverter heat pumps achieve their highest **part-load COP** holding a steady plateau (~20–35% load), but drop **15–30%** to **full-load COP** during hard setback recoveries (~85–100% load). In the **shoulder-season band** (where part-load COP beats fossil fuel, but full-load COP loses), avoid single-step deep morning HP recoveries—prefer either letting the boiler handle a fast pull-up (then handing plateau maintenance to the heat pump), or stepping the heat-pump setpoint up gradually across a longer pre-warm window.
- **The Symmetry Rule — Batch Boilers, Stagger Multi-Head ODUs:**
  - **Modulating condensing boilers:** When only 1 light zone calls on primary-secondary piping, hot primary bypass pushes return water above condensing dew point (~130–135°F gas / ~120°F propane) and can trigger minimum-fire short-cycling. **Aligning morning recoveries of spaces that genuinely need heat within ~30–45 minutes** raises boiler efficiency—but never wake an isolated unoccupied room hours early just to piggyback (extra hours of heat loss cost far more than a few points of boiler efficiency).
  - **Multi-head inverter ODUs:** **Stagger or step** shoulder-season morning ramps sharing the same ODU so the compressor stays in high part-load COP instead of pinning at 100%. **Prevent 03:00 single-head short-cycling:** if one small unoccupied room hits its overnight setback floor at 02:00–04:00, it wakes a large multi-head ODU to short-cycle below minimum modulation during the coldest, lowest-COP hours—set unoccupied floors below the room's natural overnight free-decay trough so it sleeps until intended occupancy.
- **Shared Hydronic Zones (`PRIMARY` ⇔ `SECONDARY`):** On a shared hydronic loop controlled by a single zone valve/thermostat, a `SECONDARY` space's hydronic loop delivers heat **if and only if** its `PRIMARY` space opens the zone (outside freeze protection).
  - Keep unoccupied `SECONDARY` setback floors low enough that they do not trigger stray solo heat-pump / ODU wakeups while `PRIMARY` is satisfied.
  - During cold, fossil-favored weather (or heat-pump low-ambient lockout), align occupied comfort and morning recovery windows for `SECONDARY` spaces with `PRIMARY` so the shared loop opens together—otherwise an occupied `SECONDARY` space either runs solo on an expensive low-COP heat pump or cannot heat at all if it lacks a secondary emitter.
- **`hvac_fusion.rapid_recovery`** (all-sources heating) is a deliberate **comfort** lever, not an efficiency tool—never rely on it in routine daily schedules.

---

## Lens B — Household Occupancy & Schedule Hygiene *(When `hvac_butler` Is Installed)*

1. **Separate comfort from individual absence:**
   - `occupied_schedule` defines comfortable temperatures *when someone is occupying the space* (daytime comfort vs. sleeping setback).
   - `unoccupied_schedule` defines deeper setbacks *when the space is empty* (respecting global `min_heat_temp` / `max_cool_temp` safety bounds and recovery lead time).
   - Do **not** carve an individual's work-away hours into `occupied_schedule` if another household member or guest may be home during those hours—HVAC Butler switches between `occupied` and `unoccupied` dynamically based on who is home.
2. **Sensor-bounded hypothesis discipline:**
   - Presence trackers, motion/mmWave sensors, and Butler journal overrides show only what available sensors can observe. When `get_presence_history` or `recent_journal` suggests a shifted wake/sleep window, repeated `comfort_boost` taps, or an underused space, **present the exact observed counts, entities, and timestamps as a refutable hypothesis** (e.g., *"Motion + manual boost appeared around 06:15 on 5 of the last 7 weekdays—does that reflect your actual wake routine, or was that an exception/pet/sensor artifact?"*) before proposing any schedule edit.

---

## Workflow

### 1. Gather Evidence (Call Only Tools for Installed Integrations)
1. **If `hvac_butler` is installed:**
   - Call `hvac_butler__get_snapshot`, `hvac_butler__get_space_schedules` (optional `{"space_id": "<id>"}`), and `hvac_butler__get_presence_history` (with `include_journal_days: 7`).
   - Read `almanac.entries`, `guardrails`, and `recent_journal` first.
2. **If `hvac_fusion` is installed:**
   - Call `hvac_fusion__get_diagnostic_snapshot` and `hvac_fusion__get_space_schedules`.
   - For metered efficiency and monthly cost/savings review, combine `energy__get_preferences`, `history__get_history` (utility meters + `hvac_fusion` cost/savings baseline sensors), and `hvac_fusion__get_state_history` (actual recovery durations, overnight ODU short-cycling, boiler condensing states, `comfort_overhead_cost_per_hr` / `cumulative_comfort_overhead_cost`, `dispatch_overhead_reason`, and manual-override patterns).
   - **Important:** Measure true heating runtimes and overnight wakeups from `climate.*_space` `hvac_action == "heating"` crossed with `active_producer`—**not** producer sensor `state: "heating"`, which stays `"heating"` whenever a producer is mode-assigned even while spaces are idle.
3. **Verify schedule wiring & coverage:**
   - Confirm each Space has its intended static presets attached (not unexpectedly left in `manual` or bound to a blank/`is_foreign` schedule) and has clean 24-hour coverage on static weekdays (ignoring `[]` future weekdays on `is_butler_owned` / `is_dynamic` rolling schedules).
   - Creating a blank HA Schedule helper or binding presets in `hvac_fusion` is GUI-only; call `hvac_fusion__get_ui_structure` (**Manage Schedule Presets**) or `hvac_butler__get_ui_structure` as needed. If a Butler space is missing an `unoccupied_schedule`, have the homeowner create a blank native Schedule helper, bind it via `hvac_butler__update_space_config`, and populate it below.

### 2. Synthesize Findings Separately by Lens (Evidence Over Theory)
Do not rewrite working schedule blocks unless observed data—or an explicit homeowner comfort/cost goal—shows a real issue; if history is sparse, label suggestions clearly as tentative hypotheses. Distinguish continuous 24/7 daily presets from on-demand `Occupied`/`Unoccupied` presets before flagging edge transitions (such as a 05:00 start or midnight hold on an `Occupied` preset).

- **A. `[Physics/Cost]` & `[Wiring/Safety]` Findings *(measurable)*:**
  - Unoccupied rooms waking a multi-head ODU overnight,
  - Simultaneous shoulder-season ramps colliding on a shared ODU,
  - Deep overnight setbacks causing expensive full-load HP recoveries or missed morning comfort targets,
  - Cold-weather boiler zones waking within 45–60 min of each other that could cleanly batch,
  - Misaligned `PRIMARY`/`SECONDARY` comfort or recovery windows on a shared hydronic zone (causing cold-weather solo heat-pump runs or unheated `SECONDARY` spaces),
  - Evening blocks holding full comfort right up to bedtime instead of starting a 30–45 min coast-down,
  - Unintended time gaps, deadband violations, leftover seasonal setpoints, or persistent comfort-overhead cost drivers.
- **B. `[Observed Behavior — confirm]` Findings *(falsifiable hypotheses)*:**
  - Wake/sleep/departure/arrival block transitions misaligned with cited `get_presence_history` timestamps/counts (explicitly asking the homeowner to confirm or refute sensor blind spots/exceptions),
  - Repeated `comfort_boost` taps or manual thermostat overrides visible in `recent_journal` or state history,
  - Missing or poorly calibrated `unoccupied_schedule` on regularly empty spaces,
  - Any schedule block conflicting with House Almanac constraints (`household`, `layout`, `schedule_rationale`).

### 3. Confirm & Apply Approved Schedule Edits
1. Present a concise before/after table by space, schedule, and weekday—tagging every change (`[Physics/Cost]`, `[Observed Behavior — confirm]`, or `[Wiring/Safety]`) with its cited evidence—and ask for explicit approval (inviting the homeowner to refute any behavior hypothesis before applying it).
2. **Choose the right write tool:**
   - **Butler-bound `occupied` / `unoccupied` baseline schedules** *(Butler-only or Both installed)*: call `hvac_butler__update_space_schedule` (enforces Butler `guardrails` and `min_deadband`).
   - **Fusion-only installs or extra Fusion presets not bound to Butler**: call `hvac_fusion__update_space_schedule`.
   - Include only weekdays you are changing (untouched weekdays are preserved automatically), and match each thermostat's supported `hvac_mode` and block payload shape shown by `get_space_schedules` (e.g., omit `cool_to` on heat-only systems or `heat_to` on cool-only systems).

### 4. Record Rationale & Refuted Assumptions *(When `hvac_butler` Is Installed)*
- Update `schedule_rationale` via `hvac_butler__update_almanac` with a dated summary of what changed, which lens drove each change, and **any behavior hypotheses the homeowner confirmed or refuted** (e.g., sensor artifacts or intentional exceptions) so future audits remember design intent and do not re-propose rejected assumptions.
