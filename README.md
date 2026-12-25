# HVAC Butler

[![CI](https://github.com/dlarrick/hvac-butler/actions/workflows/test.yml/badge.svg)](https://github.com/dlarrick/hvac-butler/actions/workflows/test.yml)
[![Validate](https://github.com/dlarrick/hvac-butler/actions/workflows/validate.yml/badge.svg)](https://github.com/dlarrick/hvac-butler/actions/workflows/validate.yml)
[![GitHub Release](https://img.shields.io/github/v/release/dlarrick/hvac-butler)](https://github.com/dlarrick/hvac-butler/releases)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/dlarrick/hvac-butler)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

**An attentive AI butler for Home Assistant climate control, providing smart adaptive thermostat schedules with strict non-AI guardrails.**

Static thermostat schedules don't know that a howling windstorm makes 68°F feel drafty, that tomorrow morning's deep freeze needs an earlier warm-up, that nobody is home today because the alarm is armed away, or that someone just walked into a chilly guest room. HVAC Butler brings real-world context into Home Assistant climate control without giving up deterministic safety or local reliability.

## How It Works

1. **Nightly Planning (9:00 PM):** Reviews tomorrow's weather forecast, your occupied/unoccupied baseline routines, Butler's private calendar notes, and standing house/room guidance in Butler's Notebook (*"prioritize saving energy in unused rooms"*, *"south-facing windows"*, *"TV Room motion sensor misses still viewers"*) to craft a tailored schedule for tonight and tomorrow.
2. **Attentive Intraday Adjustments & Ephemeral Sub-Butler Watches:** Stays quiet during normal operation by delegating per-space `"wake me if..."` watches (with optional `recheck_at` expirations; omitted ones fall back to a silent safety ceiling, and timer wakes within ~5 minutes are batched into one call) to a non-AI sub-butler (`WatchManager`) backed by dual-axis 0–100 occupancy certainty scoring. Wakes only when meaningful reality changes — an entity/group/HA Area/numeric/certainty watch trigger, a scheduled watch recheck, alarm armed away/disarmed, a timed Butler calendar event, a standing Notebook update, or a debounced baseline schedule edit — updating the remaining day's schedule and (when appropriate) issuing a temporary decaying comfort boost. Can inspect arbitrary HA entities, groups, areas, and zones on demand via native read-only HA 2026.11 lookup tools without bloating prompts.
3. **Call Butler, Household Calendars, Private Calendar & Standing Notebook:** Link any read-only Home Assistant `calendar.*` entities (Local, Google, CalDAV, or Remote Calendar) in Global Settings and HVAC Butler will monitor them (every 5 minutes for today/tomorrow, daily for the week ahead), auto-import clear HVAC-relevant events into `calendar.hvac_butler_notes`, sync time edits/deletions automatically, and surface concise **Calendar Questions** (with urgent-only HA notifications for events within 48 hours) when an event is ambiguous. Click **Call Butler** or **Calendar Questions** on the dashboard card to discuss upcoming/recurring plans, standing house & room guidance, or reusable situational playbooks.
4. **Native Home Assistant Schedules & Shadow Mode:** Writes directly to native Home Assistant `schedule.*` helpers (`schedule.<space>_butler`) so you can inspect the Butler's proposed plan alongside your existing schedules before ever handing over control.
5. **Trust, but Verify & Deterministic Fallback:** Every AI proposal passes through deterministic Python guardrails that enforce hard temperature bounds, deadband separation, maximum deviation limits from your baselines, and automatic fallback when anything looks off. If your AI provider is unreachable or rate-limited, HVAC Butler automatically degrades to its built-in **Deterministic Heuristic Fallback** (marked `Basic` on the card).

## Dashboard Card

HVAC Butler automatically bundles and registers the **`custom:hvac-butler-card`** Lovelace card (no separate Marketplace frontend install or manual resource entry required). Add it from the Home Assistant card picker (under **By card**, or **By entity** on any HVAC Butler sensor) or with minimal YAML:

```yaml
type: custom:hvac-butler-card
days: 2  # optional (1–7 days, default: 2)
```

<img src="docs/images/hvac_butler_card.png" alt="HVAC Butler Dashboard Card" width="370">

- **Activity Timeline (All Spaces or Per-Space):** Switch between **All spaces** and any individual space to browse Butler's decisions in a scrollable timeline (default 2 days), or click **Check Now** / **Run Plan** to trigger an on-demand intraday check or daily plan.
  - **Pinned Plan Bar & Noise Reduction:** A 1-line **Plan** call-out stays pinned at the top while each daily `Plan` also keeps its chronological spot in the timeline; consecutive unchanged checks collapse into an expandable row.
  - **Deterministic Badges:** Primary badges (`Plan`, `Watch`, `Recheck`, `Presence`, `Arm/Disarm`, `Calendar`, `Notebook`, `Schedule Edit`, `Manual Check`) show *what triggered* the run; secondary badges (`Adjusted`, `Comfort Boost`, `Basic`, `Fallback`) show actions actually taken.
  - **Detail Modal:** Click any row for the AI's verbatim commentary, the active per-space **Watching** strip (`watching_summary` + expiration), before/after schedule diffs, and collapsible technical details.
- **Call Butler & Calendar Questions:** Tap **Call Butler** in the header (or the **Calendar Questions** pill when upcoming external calendar events need clarification) to discuss upcoming events, schedule changes, or house and space preferences. Click **Done** to save Butler's notes to `calendar.hvac_butler_notes` and/or Butler's Notebook (leaving any unaddressed questions pending), or **Cancel** to discard.

To display Butler's standing house & space guidance or the durable **House Almanac** on any dashboard, add standard Home Assistant **Markdown** cards (entity IDs follow your Butler's configured name, e.g., `sensor.hvac_butler_notebook` and `sensor.hvac_butler_house_almanac`):

```yaml
type: markdown
title: Butler's Notebook
content: "{{ state_attr('sensor.hvac_butler_notebook', 'markdown') }}"
grid_options:
  columns: full
  rows: 6
```

```yaml
type: markdown
title: House Almanac
content: "{{ state_attr('sensor.hvac_butler_house_almanac', 'markdown') }}"
grid_options:
  columns: full
  rows: 6
```

<img src="docs/images/hvac_butler_call_modal.png" alt="Call Butler Briefing Dialog" width="495">

<img src="docs/images/hvac_butler_calendar.png" alt="HVAC Butler Private Calendar" width="480">

## Installation

### Via Marketplace / HACS (Recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dlarrick&repository=hvac-butler&category=integration)

Or manually add as a Custom Repository in Marketplace (formerly HACS):
1. Ensure [Marketplace (HACS)](https://hacs.xyz/) is installed in Home Assistant.
2. In Marketplace, navigate to **Integrations** > **Custom repositories** (top-right menu).
3. Add `https://github.com/dlarrick/hvac-butler` with category **Integration**.
4. Download and restart Home Assistant.

### Manual Installation

Copy the `custom_components/hvac_butler` directory into your Home Assistant `<config_dir>/custom_components/` directory and restart Home Assistant.

## Configuration

HVAC Butler is configured entirely through the Home Assistant UI (**Settings → Devices & Services → Add Integration → HVAC Butler**):

1. **Initial Setup:** Select your Home Assistant `ai_task` entity, `weather` entity, and optional `alarm_control_panel` entity. If [HVAC Fusion](https://github.com/dlarrick/hvac-fusion) is installed, existing spaces are pre-populated automatically.
2. **Global Settings & Safety Bounds (Configure):** Configure your AI task, weather, optional alarm panel, and deterministic temperature limits (`min_heat_temp`, `max_heat_temp`, `min_cool_temp`, `max_cool_temp`, and `max_ai_delta_f`).
3. **Manage Spaces (Configure):** For each space, link its `climate.*` entity, occupied baseline `schedule.*`, optional unoccupied `schedule.*`, default mode, and optional presence sensors.
4. **Standing Guidance (Call Butler):** Open **Call Butler** on the dashboard card to share house-wide or room-specific preferences, comfort-vs-economy posture, and sensor quirks—the Butler interviews you to make sure every note is grounded and actionable before saving it to its Notebook (or the House Almanac for durable structural/historical details).
5. **Recommended: External AI House Tour & Periodic Tune-Ups (Home Assistant MCP):**
   - Enable Home Assistant's built-in **Model Context Protocol Server** integration (`Settings → Devices & Services → Add Integration → Model Context Protocol Server`) and connect your preferred external AI assistant (Claude, ChatGPT, Gemini, etc.) using the Home Assistant API.
   - Start a chat and say *"Give my HVAC Butler a House Tour"* (or *"Run my HVAC Butler seasonal check-in"* / *"Audit my HVAC Butler baseline schedules"*). Your AI automatically discovers HVAC Butler's built-in Advisor guides (`hvac_butler__get_advisor_guide`), interviews you, populates your **House Almanac** and lean **Butler Notebook**, audits weather failover and presence sensors, and tunes 7-day baseline schedules safely (hard temperature safety bounds, `ai_task_entity`, and adding/removing spaces remain strictly GUI-only).
   - **Calendar-Backed Advisor Check-Ins:** On fresh install, HVAC Butler schedules a single all-day reminder on `calendar.hvac_butler_notes` 3 days after setup (*"HVAC Advisor: Initial House Tour & Setup"*). When a check-in becomes due, HVAC Butler fires a one-shot Home Assistant persistent notification and shows a gentle reminder when you open **Call Butler** (it never injects check-ins into Nightly or Intraday HVAC planners). Delete the calendar event in Home Assistant's Calendar UI (or tell Call Butler to skip/reschedule it) to dismiss it permanently; completing a session via MCP clears it and lets your Advisor schedule the next 30-day tune-up or seasonal changeover check-in with your consent.

HVAC Butler automatically creates and maintains a native `schedule.<space>_butler` helper for each space (and registers a `"Butler"` preset on HVAC Fusion spaces). You can run in **shadow mode** for as long as you like by leaving your thermostats on your existing preset while reviewing Butler's proposed schedules and activity card.

## Deterministic Heuristic Fallback (`Basic` Mode)

If your configured `ai_task` provider fails or is rate-limited after retries, HVAC Butler automatically falls back to pure-Python heuristics (flagged with a `Basic` badge on the card) while still enforcing all temperature guardrails:

- **Nightly Planning:** Starts from each space's default baseline (`occupied` vs. `unoccupied`). During severe cold or wintry/windy storms, shifts the morning warm-up boundary earlier and applies a modest operative heating offset; during extreme heatwaves, shifts daytime pre-cooling earlier. On ordinary days, leaves baselines unchanged.
- **Intraday Revisions:** Switches spaces to their unoccupied baseline when the alarm arms away, reverts to each space's default mode when disarmed/armed home, and promotes/demotes spaces on sustained debounced presence (`on`/`off`) transitions.
- **Scope:** Heuristic mode is intentionally neutral and deterministic—it does **not** interpret natural-language standing Notebook guidance or calendar `day_notes`, which resume automatically as soon as the AI provider recovers.

## Compatibility

- **Bring Your Own AI Provider:** Uses Home Assistant's native `ai_task` integration (Gemini, OpenAI, Anthropic, Ollama, etc.) — no separate API keys to manage. *(Note: some free-tier cloud API plans—such as Google Gemini's free tier—may intermittently return `503` overload/rate-limit errors instead of `429` and may log prompts/tool outputs; because HVAC Butler uses Home Assistant's read-only lookup tools (`search__search`, `homeassistant__render_template`, and `history__get_history` in Call Butler) to inspect entity states on demand, a paid no-training API tier or local Ollama model is recommended for best reliability and privacy.)*
- **AI Model Sizing & Troubleshooting (`FinishReason.MAX_TOKENS`):** Prefer a solid tool-capable model (e.g., Gemini Flash / Hydrogen, Claude, GPT-4o, or tool-capable Ollama models) over ultra-light defaults like `gemini-3.1-flash-lite`. **Google Generative AI gotcha:** when you uncheck *"Recommended model settings"* on a Google Generative AI **AI Task** subentry to pick a stronger model, Home Assistant pre-fills **Max tokens** to `3000` (its short voice-reply default instead of AI Task's `19400`). Because Gemini thinking models share `max_tokens` across both internal reasoning tokens and the JSON schedule output, `3000` will often fail multi-space Nightly Plans with `FinishReason.MAX_TOKENS`—raise **Max tokens** to **`16384`** (or `19400`), and optionally set thinking level to `low` or `medium` for faster, lower-cost intraday runs.
- **Works Standalone:** Compatible with standard Home Assistant `climate.*` entities and native `schedule.*` helpers.

### Better Together with [HVAC Fusion](https://github.com/dlarrick/hvac-fusion)

HVAC Butler works standalone with any Home Assistant climate entity, and pairs seamlessly with **[HVAC Fusion](https://github.com/dlarrick/hvac-fusion)** if you want:

- **Dual-Fuel & Multi-Source Optimization:** Automatically choose between heat pumps, mini-splits, boilers, or furnaces based on real-time COP and utility tariffs.
- **Visual Schedule Viewer & Editor:** Interactive 7-day weekly schedule editor (`custom:schedule-preset-card`) and 24-hour space timeline card (`custom:hvac-fusion-status-card`) for inspecting and editing your baseline and Butler schedules.
- **COP & AFUE-Based Cost Estimates:** Real-time hourly heating cost and baseline savings estimates modeled from your space envelope, equipment profiles, and fuel/electric rates.
- **More Automatic Butler Setup & Control:** HVAC Butler automatically discovers your HVAC Fusion spaces during setup, registers the `"Butler"` preset for you, respects schedule edit locks, and dispatches decaying temporary comfort boosts when someone enters a chilly or warm room.

## Planned Enhancements

- **Cooling-Season Comfort, Weather Humidity/Dewpoint & Proactive Passive-Cooling Advisories:** Factor in outdoor and interior humidity/dewpoint and add an optional deduped notification channel so Butler can proactively advise opening/closing windows or skylights for free passive cooling via ephemeral watches.
- **Home Assistant Assist / Voice Integration:** Expose safe household comfort, plan Q&A, and conversational briefing tools under Home Assistant's Assist LLM API.
- **Indexed Bulky Playbooks, House Digest & Paginated Journal Lookup:** Replace deterministic playbook weather-gate pre-filtering with a lightweight index + `get_playbook` tool for rare multi-step playbooks, add a requestable House Digest for deep Call Butler conversations, and allow paginated lookback into older journal pages on demand.
- **Proximity & Appointment Travel-Time Buffers:** Anticipate arrivals via `person.*` / proximity zones and pad off-site external calendar events with travel-time buffers.
- **Smart Recovery & Weather-Scaled Setbacks:** Combine modeled recovery rates with empirically calibrated space recovery rules to time pre-conditioning and scale unoccupied setbacks with weather severity.
