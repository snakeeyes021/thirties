# AGENTS.md: System Architecture, Design Philosophy & Operational Compass

> **Universal Directive for AI Agents**:
> This document is the **primary operational and architectural compass** across all branches, worktrees, and sessions in the Thirties repository.
> Read this document first before proposing changes, refactoring data models, or modifying inference prompts. It defines the core mission, the human friction we are eliminating, the strict division of labor between deterministic code and language models, the dual-branch strategy, and the architectural invariants that must never be broken with short-sighted bandaids.

---

## 1. The Core Mission: Offloading Executive Function

### 1.1. The Assistant Premise
The fundamental goal of Thirties is to **offload executive function from the user onto the application**, exactly as an astute personal assistant or executive secretary would do in the real world. 

Human productivity breaks down not from a lack of desire to work, but from the immense cognitive toll of *organizing the organizing*:
- Deciding what to do next among dozens of competing priorities.
- Tracking what slipped, when it slipped, and where it should move.
- Converting open-ended aspirations into concrete temporal commitments.
- Constantly recalculating schedules when reality inevitably diverges from the plan.

An executive assistant does not simply hand their boss a raw list of 200 items and ask, *"What time do you want to do each of these?"* They absorb the mess, protect the boss's attention, track incomplete commitments, suggest realistic schedules, and seamlessly adjust when things run long.

### 1.2. The Scope of the MVP
While a true personal assistant handles many operational domains, Thirties begins with the absolute bedrock: **unified task and schedule management**.

---

## 2. The Core Frictions We Actively Eliminate

### 2.1. Fragmentation Across Disparate Services ("Getting Everything Under One Roof")
- **The Problem**: A user's commitments live scattered across disparate tools: calendar events in email/caldav, tasks in note apps or checklist tools, quick reminders on mobile, and long-term roadmaps in project backlogs. The human brain is forced to act as the manual integration layer.
- **Our Architectural Solution**: Aggregation under one roof. The engine connects to external sources to ingest tasks, deadlines, and calendar events into a unified temporal budget.
  > [!IMPORTANT]
  > **Connector vs Architecture**: *Specific backends (such as Joplin or Evolution Data Server) are merely the first connected services, not the permanent or exclusive backends.* The architecture must remain backend-agnostic so that additional connectors (e.g., Todoist, CalDAV, Google Tasks, Apple Reminders) can be integrated without breaking the core engine.

### 2.2. Complex Temporal Hierarchies, Rollovers & Statistical Inference
Managing tasks across different time horizons is cognitively exhausting. An intelligent assistant must answer complex tracking questions internally without fatiguing the user:
- **Incomplete vs. Completed Tracking**: Maintaining clean visibility over what was done versus what remains across daily plans, weekly goals, and long-term backlogs.
- **Intelligent Rollovers**: If an item wasn't finished today, the system must determine how to handle it:
  - *Does it roll over to tomorrow? Next week? Next sprint? Or defer back to the general backlog? Does it even roll over at all?*
  - The user shouldn't have to manually reschedule dozens of rollover items one by one.
- **Empirical Statistical Inference**:
  - If the user reported finishing a task at 4:00 PM that was scheduled for 2:00 PM, *when did they actually start? How long did it really take?*
  - By tracking real completion timestamps and duration deltas, the system accumulates empirical data to generate more accurate, realistic scheduling proposals in the future.
- **Multi-Hierarchy Ingestion**: Users maintain to-dos with varying urgencies, horizons, and nested structures. The user simply dumps them in; the assistant organizes and triages them.

### 2.3. Diurnal Reality: The 30-Minute Solar Canvas
Standard calendars are built around arbitrary industrial clocks (midnight-to-midnight boxes, rigid 9-to-5 grids) that ignore human circadian biology and solar rhythms.

- **48 Discrete Thirties**: Thirties divides the diurnal day into 48 discrete 30-minute intervals aligned with solar astronomical geometry (NOAA solar calculations).
- **Physical vs. Prescriptive Realities**:
  - The canvas distinguishes between **Daylight** and **Dark** based on the physical position of the sun.
  - **CRITICAL DISTINCTION**: There are **no dogmatic or artificial rules** about what activities must occur in Daylight versus Dark. Deep focus, creative work, administration, or domestic chores can happen whenever the user prefers. The only constraints are natural and physical (e.g., stargazing requires darkness; sunbathing or a daylight trail run requires the sun).
  - The purpose of the solar canvas is awareness of finite usable time—treating daylight and evening as concrete visual budgets rather than an infinite scroll of to-dos.

### 2.4. Resilient Plan Mutation (Eliminating Plan Failure Guilt)
When an appointment runs long or life interrupts (*"oh shoot, it went til 4:30"*), traditional rigid calendars break, leaving the user with a broken grid, manual reshuffling fatigue, and demoralizing guilt. The assistant gracefully absorbs conversational messiness, reshuffles downstream discretionary blocks, maintains sleep boundaries, and presents an updated schedule effortlessly.

---

## 3. Strict Division of Labor: Who Does What Lifting

To ensure reliability, Thirties maintains a **strict boundary between deterministic computation and language model inference**. See [`docs/THE_LINE.md`](docs/THE_LINE.md) for the binding rule ("the assistant decides, the tools obey"), the allowed/forbidden list, worked examples, and the review checklist line. Every contributor must read `docs/THE_LINE.md` before changing `thirties_core/` or `src/`.

```
┌────────────────────────────────────────────────────────────────────────┐
│                        USER CHANNELS & CLIENTS                         │
│     Desktop GUI (GTK4)     │  Native Mobile App / CLI  │  Web / Bot    │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Natural Language / Actions
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                   INFERENCE LAYER (The Co-Pilot)                       │
│   • Fuzzy human dialogue & empathetic interaction                      │
│   • Translates messy intent into discrete tool calls / directives      │
│   • Negotiates priorities and explains trade-offs                      │
│   • NEVER DOES ARITHMETIC OR DIRECT DATABASE MANIPULATION              │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Structured Calls & Directives
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                DETERMINISTIC PYTHON CORE (thirties_core/)               │
│   • NOAA Astronomical Math (astronomy.py: solar sunrise/sunset/date)  │
│   • Discrete Block Geometry & Clock-to-Block Math (scheduler.py)       │
│   • Multi-Backend Connectors & Ingestion (Joplin, EDS, CalDAV, etc.)   │
│   • State Persistence, Delta Tracking & History (SQLite)               │
│   • Rollover Engine & Historical Completion Statistics                 │
└────────────────────────────────────────────────────────────────────────┘
```

### 3.1. Deterministic Python Core (`thirties_core/`)
Deterministic Python handles **all hard math, timing, constraints, persistence, and connector integrations**:
- **Astronomy & Circadian Geometry (`astronomy.py`)**: Exact NOAA solar equations. Determines sunrise, sunset, dawn, dusk, and diurnal rollover dates (a diurnal day rolls over at solar midnight/sunrise, not midnight clock time).
- **Scheduler & Block Mathematics (`scheduler.py`)**: Maps clock times (`08:30 AM – 04:00 PM`) to discrete block indices (1–48). Calculates available daylight vs dark chunks. Detects overlaps and handles envelope replacement.
- **State Database (`scheduler.StateDatabase`)**: Local persistence for schedule plans, block history, task assignments, and completion timestamps.
- **External Ingestion Engines**: Connectors that interface with task systems and calendars to extract items, checklists, and appointments.
- **INVARIANT: Complete UI & Client Decoupling**:
  `thirties_core` must remain 100% pure Python with zero GUI or client dependencies. Desktop GTK views, future native mobile apps, and headless daemons are simply interchangeable presentation clients that consume `thirties_core`.

### 3.2. The Inference Layer
The language model handles **dialogue, intent extraction, and fuzzy negotiation**:
- Translates messy human utterances into structured scheduling calls.
- Suggests priorities based on aggregated tasks and available time budgets.
- Explains trade-offs when time is tight.
- **CRITICAL INVARIANT: The model must NEVER do mental arithmetic.** It must never calculate block indices from minutes, compute solar angles, or perform database math. Python provides the math; the model provides the reasoning and conversation.

---

## 4. One Shared Core, Two Brains

Thirties is a private assistant that runs on the user's own computer: **the on-device brain is the product.** It isn't ready yet: the user can choose it, but Gemini is the default and it never stands in for Gemini unless chosen. Meanwhile Thirties runs on a frontier model (Gemini) as a **debug stand-in**, so the app can be used and tested today (the car is in the shop until Tuesday, and something still has to get you to work). Say so plainly when only debug mode is usable; never present the stand-in as the product, or the on-device brain as a side project. They are **two brains on one shared core**, living side by side on `main`, not two long-lived branches.

The on-device SLM (Gemma 4-E4B) is *extremely* weak. A smaller copy of the frontier prompt will not work for it. Its brain has to be a structurally different, heavily scaffolded harness. That difference lives entirely in the brain layer; everything below it is shared.

```
   Clients (GTK app, Telegram bridge, eval harnesses)
                         │
              ConversationManager  (thirties_core/conversation.py)
                         │
        ┌────────────────┴────────────────┐
  FrontierBrain                       SLM brain (Design C)
  (brains/frontier.py)                (brains/slm/pipeline.py, lenses.py)
  one rich prompt, full backlog,      READ → LENSES → DECIDE → EMIT → SAY
  direct tool calls                   lenses are prompts; code picks no outcome
        └────────────────┬────────────────┘
                         │  verb calls only
              PlanTools  (thirties_core/plan_tools.py)
                         │
        Deterministic core: astronomy, models, scheduler, state DB,
        connectors (Joplin, EDS calendar), sync
```

| Dimension | Frontier Brain (the debug stand-in) | On-device SLM Brain (the product) |
| :--- | :--- | :--- |
| **Primary Mission** | Stands in so the app can be used and tested today, and shows in real use which tools the product needs. Never the goal. | The product: a private assistant running locally on the user's own hardware (a 4B SLM). Not ready yet: it can be chosen, never the default. |
| **Model Backend** | **Gemini 3.8 Flash** (via Antigravity `agy` CLI bridge or direct API). | **Gemma 4B / 2B** (via LiteRT-LM Vulkan/GPU). |
| **Context Window** | **1M+ tokens**: Ingests complete task hierarchies and notes without artificial truncation. | **2K–4K tokens**: Highly constrained budget requiring strict token conservation. |
| **Backlog Strategy** | Full ingestion with taxonomy and checklist extraction. | READ lens selects candidates; LENSES score and filter; model sees only what fits the budget. No Python pre-scoring of candidates. |
| **Model's Job** | Reads the whole situation, converses, calls tools. | Makes one tiny, schema-constrained decision per call; Python handles selection, time resolution, conflicts and as much of the reply as possible. |
| **Validation Engine**| Real daily usage, multi-turn stress dialogues, cross-device sync. | Autonomous combinatorial matrix (`run_eval_harness.py`) and stepping judge (`interactive_eval.py`), with the Frontier Brain's result on the same scenario as a reference answer. This is the real driving force of getting the SLM running correctly; for both brains, we are leveraging MASSIVE generative intelligence; for the stand-in, we do it "because we need *something* that works *now*," and for the SLM we do it to step in where a human normally would and provide mountains of qualitative data to hone the exact workings of our SLM and the division of labor across the model and hyper efficient/effective, well curated, and smartly selected deterministic helper tools. |

**Status (2026-12-04, Design C):** the on-device brain is the lenses pipeline (`brains/slm/pipeline.py`, `lenses.py`). Design A (the scaffolded parser pipeline) lives only in the bench at tag `pre-assistant-decides`; it is not in the app. All judgement work is prompt, context, lens, and memory work — no Python pre-scoring, no regex shortcuts, no Python-decided placements. The lenses pipeline must pass the bench gate (C ≥ A on mechanical pass, correction-repeat, and graded picks at p95 ≤ 8 s) before it replaces the Frontier Brain as the default.

**Gemini first (2026-11-15, overrides the order of work above):** the app is built to work the way the user wants on the Frontier Brain (Gemini) first, and the on-device brain catches up afterwards. The on-device brain is not abandoned, but it no longer holds anything up:
- Features, fixes and releases are judged on Gemini only. No feature waits for an on-device version, and no release check runs the on-device brain.
- No on-device studies or GPU runs for Thirties until the app works the way the user described.
- Shared core and tool API rules (§4.1 rules 3 and 4) still hold, so the on-device brain can be brought up to the same tools later.
- Development runs in parallel: several implementers at once, split by area so they don't share files, with one lead integrating. Testing runs in parallel too: many simulated days with agents as judges, and quick A/B comparisons judged by agents or the user.

Both brains use the **same tool API** (`PlanTools`). The Frontier Brain shows in real use which tools are actually needed; the SLM Brain inherits exactly those. See `docs/ROADMAP.md` for sequencing and `docs/SLM_BRAIN.md` for the research design.

### 4.1. Rules for Working Across Brains
1. **Never Cripple the Frontier Brain with SLM Constraints**: Leverage Gemini's massive reasoning capacity. Do not artificially truncate notes or limit backlog ingestion unless performance demands it. SLM scaffolding stays inside the SLM brain.
2. **Never Blindly Feed Massive Contexts to the SLM Brain**: Dumping 50 notes into Gemma 4B causes catastrophic context saturation. Respect pre-scoring and concise candidate feeds.
3. **Brains Own Prompts; the Core Owns Math and State**: A brain never mutates the `DayPlan` directly. Every change goes through `PlanTools`. Shared core logic (`astronomy.py`, `calendar_engine.py`, `models.py`, `scheduler.py`, `plan_tools.py`) contains no prompts and no model-specific logic.
4. **Core Changes Land Once, on `main`**: Short-lived feature branches are fine. Long-lived per-brain branches are not; they force cherry-picking shared code between diverging copies.

---

## 5. Architectural Invariants (How to Avoid Bandaids)

Future agents frequently fall into predictable traps. **Never make these six errors**:

### 🚫 Anti-Pattern 1: Confusing Current State/Workarounds with End Goals
*The Symptom*: Treating a temporary solution (e.g. Joplin as the sole task backend, Telegram as the mobile interface) as the permanent architecture.
*The Correct View*: Joplin is connector #1; Telegram is a temporary headless bridge while mobile apps are developed. Always design clean modular abstractions so that new backends and native clients slot in cleanly.

### 🚫 Anti-Pattern 2: "Prompt Patching" Architectural Leaks
*The Symptom*: The model miscalculates block indices (e.g. mapping 4:30 PM to Block 23 instead of 20), so the agent adds 50 lines of instructions into the system prompt explaining how to count blocks.
*The Consequence*: Prompts become brittle, bloat token usage, degrade conversational empathy, and still fail.
*The Correct Fix*: Shift the arithmetic into deterministic Python. Let the model output natural clock strings (`"04:30 PM"`), and have Python compute the block index.

### 🚫 Anti-Pattern 3: Conflating Container Envelopes with Dynamic Events
*The Symptom*: Treating Work or Sleep as rigid block kinds that destroy or split adjacent blocks when changed, causing sleep to jump to the afternoon when work is adjusted.
*The Correct Fix*: Treat Daylight and Dark as the immutable solar canvas. Treat Work, Sleep, Appointments, and Tasks as uniform Event Spans placed upon that canvas.

### 🚫 Anti-Pattern 4: Coupling Core Business Logic to a GUI
*The Symptom*: Importing `Gtk`, `Adw`, or `GLib` into `thirties_core/`.
*The Consequence*: Breaks headless execution, prevents running unit tests in CI/sandboxes, and makes mobile clients or evaluation harnesses impossible to run.
*The Correct Fix*: `thirties_core` must be 100% pure Python with zero GUI dependencies. GUI views observe and call `thirties_core` through clean interfaces.

### 🚫 Anti-Pattern 5: "Vibe Testing"
*The Symptom*: Making an edit to `conversation.py`, trying a single prompt in the chat panel, saying "looks good to me", and committing.
*The Consequence*: Silent regressions in timezone handling, edge-case block calculations, or sync payloads.
*The Correct Fix*: Always run the automated unit test suite (`python3 tests/headless.py`) and relevant evaluation harnesses (`tests/interactive_eval.py`) before declaring victory.

### 🚫 Anti-Pattern 6: Real Data in Tests, Fixtures and Docs
*The Rule*: Test, demo, fixture and example data is always invented. Never copy items, notes, names or schedules from a real user's database, Joplin notes, chats or screenshots, and never quote a user's messages in code, comments, docs or commit messages; describe the behaviour or bug instead.

---

## 6. Developer & Agent Operational Cheatsheet

### 6.1. Directory Structure
```
Thirties/
├── AGENTS.md                          # This file: core operational compass (wins over every other doc)
├── README.md                          # What Thirties is and what "working" means for the user
├── docs/
│   ├── THE_LINE.md                    # Binding boundary: the assistant decides, the tools obey
│   ├── ROADMAP.md                     # The single ordered backlog
│   ├── SLM_BRAIN.md                   # Research design for the on-device SLM brain and its evals
│   └── archive/                       # Superseded plans; history only, never instructions
├── src/                               # GTK4 / Libadwaita Desktop GUI (Presentation Client)
│   ├── main.py                        # GUI entrypoint: setup on first run, background mode, notifications
│   ├── portal.py                      # The Background portal (run in background, autostart) over D-Bus
│   ├── window.py                      # Main application window (schedule and chat panes)
│   └── views/                         # DayView (Day page + Timeline), ChatPanel, setup, Preferences (shared settings rows)
├── thirties_core/                     # Pure Python core: zero GUI imports
│   ├── app_core.py                    # What a running app shares: config + settings, engines, background service
│   ├── assistant_tools.py             # Outcomes, rollover, memory, profile, history, statistics, reminders, Joplin edits
│   ├── background.py                  # Background service: check-ins, reminders, start nudges, Joplin outbox, sync
│   ├── astronomy.py                   # NOAA solar equations & diurnal dates
│   ├── backlog.py                     # One loader for every task source (Joplin, media wishlists)
│   ├── brains/                        # Model-specific layer: prompts & turn logic
│   │   ├── frontier.py                # FrontierBrain: single rich prompt for Gemini
│   │   └── slm/                       # SlmBrain: Design C lenses pipeline (pipeline.py, lenses.py, compact.py, chat_engine.py)
│   ├── calendar_engine.py             # Calendars via EDS / GNOME Online Accounts; events -> spans
│   ├── clock.py                       # Clock-time & duration parsing: the model says "4:30 PM", Python does the math
│   ├── config.py                      # TOML configuration & dataclasses
│   ├── conversation.py                # ConversationManager: client entry point, wires tools to a brain
│   ├── inference.py                   # Model transports (agy CLI, Gemini API, LiteRT, Mock) & directive parser
│   ├── joplin_engine.py               # Joplin connector (SQLite read)
│   ├── joplin_writeback.py            # Writing to Joplin through its API: check off, add, break down; outbox
│   ├── location.py                    # City search and naming (OpenStreetMap), system time zone
│   ├── legacy.py                      # Converts pre-span (block-kind) saved plans into spans
│   ├── media_sources.py               # Goodreads / Letterboxd / Serializd wishlists (public, no login)
│   ├── memory.py                      # Conversations (per day), user profile, memory notes, energy log
│   ├── moments.py                     # Orchestrates background moments (morning, check-ins, wrap-up): hands each to the assistant
│   ├── models.py                      # Solar canvas (ThirtyBlock), EventSpan, DayPlan, TaskItem
│   ├── plan_tools.py                  # PlanTools: the shared clock-time tool API & invariants
│   ├── runner.py                      # Host-side LiteRT runner (used from the Flatpak sandbox)
│   ├── scheduler.py                   # Span store (StateDatabase) & day builder (DeterministicScheduler)
│   ├── settings.py                    # App settings: per device or synced, secrets in the keyring
│   ├── stats.py                       # Statistics from what actually happened, as plain facts
│   ├── sync_engine.py                 # Cross-device state sync via a chosen folder or a Joplin note
│   └── telegram_bridge.py             # Telegram bot (run by the background service), pairing
└── tests/                             # Unit tests & evaluation harnesses
    ├── test_*.py                      # Standard unit test suite
    ├── fixtures.py                    # Shared test fixtures (a scheduler on a temp DB for a fixed day)
    ├── frontier_eval.py               # Live-model "real day" scenarios, checked deterministically on the schedule
    ├── study.py                       # Studies: one question per run, people with a running inner state, frictions and a one-page report
    ├── studies/                       # Study files: the question, the change tested, the days and the budget
    ├── sim_eval.py                    # Gemini role-plays the user (hidden goals) vs either brain, then judges
    ├── interactive_eval.py            # Turn-by-turn stepping with state deltas; an agent or human is the judge
    └── legacy_slm/                    # Pre-span SLM harnesses: source material only, they do not run
```

### 6.2. Common Execution Commands
Use `.venv/bin/python` instead of `python3` if you have a project virtualenv.
```bash
# 1. Run full unit test suite (mock-backed), GTK tests included, in a private headless session: never on the
#    user's own desktop (a GTK program sharing /run/user/<uid> can unmount their document portal). A plain
#    `python3 -m unittest discover tests` skips the GTK tests.
python3 tests/headless.py

# 2. Run Headless Mobile Bridge (Temporary Telegram daemon)
python3 -m thirties_core.telegram_bridge

# 3. Frontier Brain eval against a live model (needs GEMINI_API_KEY; ~35 requests per run)
python3 -m tests.frontier_eval

# 4. Simulated-user eval of either or both brains (needs agy; SLM needs the LiteRT venv)
~/.local/share/thirties/venv/bin/python -m tests.sim_eval --brain both

# 5. Step through an evaluation session (start / step / grade / finish, or an interactive REPL)
python3 -m tests.interactive_eval repl --no-gpu
```

The desktop app is built with meson and installs `src/` as the `thirties` package (build it with GNOME Builder or `flatpak-builder` using `tech.redfoxlabs.Thirties.json`). `python3 src/main.py` does not work directly because of the package-relative imports.

Evaluation output is written to `docs/eval_reports/`, which is gitignored. Commit only curated summaries, never raw transcripts or SQLite files.

---

### 6.3. Versions, Branches and Releases
- **`develop` is the integration branch; `main` holds released code only.** Work is built in parallel on short-lived local branches, one per area, and the lead merges them into `develop` as each is ready and tested. Agents merge into `develop` freely. `develop` is what the user runs day to day, so it always holds the newest safe work. Nothing the user described is held back as "a later version" by default; a feature waits only if it isn't built yet.
- **Every push is checked first**, because the repository is public. Area branches stay local; `develop` is pushed once its check passes.
- **The version number is bumped on `develop` when a release is being readied** (`meson.build` and a `<release>` entry in `data/tech.redfoxlabs.Thirties.metainfo.xml.in`, which serves as the release notes). Builds say what they are: version plus commit (About, logs, and each stored message).
- **Releasing:** when `develop` meets the bar below, the agent opens a PR from `develop` to `main` and the user merges it; that merge is the release. Timing and version numbers are the agents' call, not the user's. Then the merge commit on `main` is tagged `vX.Y.Z` and the tag pushed; CI publishes the GitHub pre-release with the Flatpak bundle.
- **A release is a ratchet, not "done":** safe, better than the last release, no worse anywhere. Every friction the user reports gets a tag, proposed by the agent and overruled by the user if they disagree:
  - **Blocker:** it harms the user's data (wrong Joplin writes, lost items, wrong stored times), it's worse than the last release, or it breaks the version's headline feature. Fixed before release.
  - **Polish:** in scope and small (hours). Fixed on the branch if cheap, else the next version.
  - **Next:** new capability, a design question, or out of scope. Goes into ROADMAP.md for a later version.
- **A release is ready when:** there are no open blockers, the release check (invented days, base vs candidate, the bar in code) passes against the last release (requests met, user rating, zero internal text), and the test suite is green; there is no waiting period. Time box: about a week, after which what's there ships if those hold. A blocker found after a release is fixed on `develop` and released as a patch (`0.x.1`).
- **The agent runs this process:** it tags frictions, tracks the 3-day clock, says when a version meets the bar, proposes the release, and tells the user what's theirs to do next.
- **ROADMAP.md** names what each version contains; finished items are checked off there.
- **Eval copies** (worktrees, `eval/*` branches) are local only and never pushed.
- **Every reply that changes git ends with a status line:** the branch, the commits, whether they're pushed, and whether anything is running or scheduled.

## 7. Guiding Principles from Real Use (2026-10-24)

The **heavy** ones settle design questions. The **light** ones are a direction of travel.

### Heavy
1. **Natural units, natural scales, natural orientation.**
   - Thirties works across five domains: tasks, schedule, calendar, tracking and planning.
   - Everything should be presented so the user *feels* how big things are and where they sit, rather than reading clocks. Clocks are a blight.
   - The one big concession is that blocks align to the clock rather than to sunrise. Keep it the only one.
   - **Events keep their real times; blocks are a view.** A schedule is shown in blocks. Asking about one item gives its real time plus its block.
   - Times are rounded only when Thirties picks a time itself.
2. **Thirties keeps the task backend clean and current.** If the user has to manage both Thirties and Joplin, Thirties adds friction instead of removing it.
   - Thirties adds items to the right lists, and records and files done items.
   - Every write goes through an exact link, never a fuzzy match. It is recorded, and it is scored in evals.
3. **The model brings judgement; Python brings everything else.**
   - Python works out the facts and the options: the kinds of items, what has gone moot, candidate slots, and conflicts.
   - The model chooses among them and explains its choice: where something fits, what matters today, what to drop.
   - If the model is spending effort on bookkeeping, or apologising for it, the core has a gap. Fix the core.
4. **Obvious cases get defaults; unclear cases get judgement.** Fixed or flexible, the kind of item, whether something has gone moot: Python defaults the obvious cases, the model judges the rest, and the item stores the answer.
5. **Memories never paper over bugs.** A memory note that makes the assistant behave around a bug hides the bug from tests. Fix the bug and delete the note. Evals run with no memory notes unless a scenario provides them.

### Light
- **Small models get helpers.** Don't ask the on-device model to understand a whole turn and produce every tool call at once. Break the work into small steps (separate the requests, then act on each) with Python, or smaller helpers, in between.
- **Record context for learning later.** Statistics should capture what surrounded an outcome (how full the day was, nearby events, time since waking) as well as durations, so later analysis has something to work with.
- **The bar for the Frontier brain** is a frontier model handed the raw backlog and asked to plan the day. Our harness should beat that.

## Prior notes and pre-existing code are drafts

Notes, backlog and roadmap entries, past chat logs, and pre-existing code (anything written before the current piece of work and not explicitly confirmed since) are drafts: ideas to look into, not decisions. Don't treat a library, format, name or approach as settled just because it appears there. Only explicit, current decisions by the project owner are settled. When unsure, ask.
