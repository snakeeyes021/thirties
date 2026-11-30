# Thirties Roadmap

> The single, ordered backlog for the whole project. `AGENTS.md` defines the mission and the invariants; this file defines the order of work. If the two ever disagree, `AGENTS.md` wins and this file gets fixed.
>
> Last revised: 2026-11-12. Releases: 0.0.1 (2026-10-18), 0.1.0 (2026-10-30), 0.2.0 (2026-11-08), 0.2.1 (2026-11-11). Ready: 0.3.0 on `feature/0.3` (its release notes are in the metainfo).

---

## Where We Are

**Gemini first (2026-11-15).** The app is being built to work the way the user wants on the Gemini brain now; the on-device brain (Gemma) catches up afterwards and holds nothing up. Gemma studies and GPU runs are paused. Work is done in parallel across areas. See AGENTS.md §4.

Both brains run on one shared core, and both are measured with simulated users: Gemini, through `agy`, role-plays the user with hidden goals across 13 multi-turn scenarios, then judges the outcome. Raw reports are in `docs/eval_reports/sim/` (gitignored).

| Brain | Goals met | Deterministic checks | Judge: accuracy / understanding / clarity / efficiency / tone (of 5) | Time per reply |
|---|---|---|---|---|
| Frontier (gemini-3.8-flash-low via agy) | **0.98** | 12/13 | 4.5 / 4.3 / 4.9 / 4.5 / 4.8 | ~9 s |
| SLM (Gemma 4 E4B on the laptop's iGPU), round 5 | **0.97** | 12/13 | 4.3 / 4.0 / 4.6 / 4.1 / 4.4 | ~13 s |

**Scaled up on 2026-10-15** (see `docs/SLM_BRAIN.md` §4.2): generated scenarios (`tests/sim_generator.py`) and a 546-case parse benchmark. On 90 generated conversations the SLM met 0.88 of goals (63/90 passed every check, and the simulated user gave up 12 times); on 139 the Frontier met 0.98. The hand-written 13 had overstated the SLM.

The SLM went from 0.39 to 0.89–0.94 on the hardest scenario (a long weekend-planning conversation), and from 0.33 to 1.0 on "work ran long", over five rounds. Each fix came from reading transcripts and the judge's notes. Its one remaining check failure came from a check that was too strict, since relaxed.

The first real day of use (before 2026-10-14) was about 75% usable, on the old core. Everything below has changed since.

---

## Done

### Phase 0: Restructure
- **One trunk.** The practical branch was merged in. The SLM branch held only docs, which are now archived.
- **The core split.** The shared tool API (`plan_tools.py`) is separated from the brains (`brains/`).

### Phase 1: Event spans on a solar canvas
- **The canvas** is 48 thirties from the sunrise thirty into the next morning, DST-safe. Blocks hold only physical facts.
- **Spans.** Work, sleep, calendar events, tasks and activities are all `EventSpan`s, kept in a global store (so spans can cross midnight) with tombstones. Old block-based plans migrate once on startup.
- **Routines** (default work and sleep) apply on configured **work days only**, with deterministic ids, so a day off always wins.
- **Sync** is last-write-wins per item, and covers spans, days, decisions, conversations, profile, memory and energy.

### Phase 2: Clock-time tools and a clean Frontier prompt
- **Tools:**
  - `add_event` (with `alongside`, `push_later`)
  - `update_event` (start, end, duration, shift, `push_later`, `to_day`)
  - `remove_event`, `swap_events`, `clear_time`, `find_open_time`, `list_schedule`, `resolve_calendar_event`
  - Every one takes a `day` argument.
- **One text grammar** for all models: `CALL tool {json}`.
- **The Frontier prompt** has no block numbers, no arithmetic lessons, no fixed daylight/dark rules and no "lock in" step. It is rebuilt every turn.
- **Reply style, for both brains:** answer in the user's terms, with only what the reply needs. If the user counts in chunks, answer in chunks ("three open chunks at 4:00 PM"). A plan is listed by start time ("- 4:00 PM – Feed fish"), with an end time only where it isn't implied (`clock.agenda_lines`). The sim's `fill_afternoon` and `fits_in_chunks` scenarios check this.

### Phase 3: Closing the loop (first version)
- **`log_outcome`** records done, partial or skipped:
  - Reported or estimated times are shown on the schedule; the original plan is kept for statistics.
  - Finished tasks are checked off in Joplin (this needs `[joplin] api_token`).
  - Skips count as deferrals.
  - Moving a done or skipped item to another day keeps the record and plans a fresh copy.
- **`review_day`** lists items with no outcome yet and suggests rollovers. Both brains are told about anything waiting for an outcome.
- **Telegram check-ins:** "did you get to X, or are you still on it?" after a planned item ends.
- **`log_energy`.**

### Phase 4: Learning (first version)
- **`stats.py`** computes:
  - completion rates
  - real versus planned duration per activity (reliable times only)
  - completion by part of the day and by energy level
  - chronically deferred tasks
- **The facts reach both brains** through `get_statistics`, the Frontier prompt, and the SLM's suggestion scoring.
- **Assistant memory** (`remember`/`forget`) and **a user profile** (habits, near- and long-term goals, preferences, observations):
  - Both are shown to the Frontier Brain every turn.
  - You can view and edit both in the desktop app (menu → Profile & Memory).
- **`week_overview`**, plus any-day tools, for planning beyond one day.

### Conversations
- **Stored per diurnal day.** A day reopens its latest conversation, and the desktop app and Telegram share it.
- **Starting fresh:** "New conversation" in the app, `/new` in Telegram. The app also has a picker for the day's conversations.
- **History tools** for both brains: `search_history`, `list_conversations`, `read_conversation`.

### Backlog and connectors
- **Joplin parsing:**
  - keeps headings and nesting
  - **"someday" sections** (Probation and similar) are visible but never pushed
  - stable task ids
  - completion keeps the item's indentation
- **Media wishlists** from Goodreads (RSS), Letterboxd (public pages) and Serializd (its web app's API), with no logins.
- **Google calendars through GNOME Online Accounts:**
  - recurring events expanded
  - real time zones
  - all-day events and birthdays skipped
  - your RSVP decides invites
  - other people's calendars need a decision

### SLM brain (see `docs/SLM_BRAIN.md`)
**Parked 11-12:** rounds 1–4 of the study comparing the scaffolded pipeline with the one-prompt brain failed their bar (round 4 held the model fixed: Gemini on both); see the study reports in `docs/eval_reports/studies/pipeline_vs_one_prompt/`. Its code remains in the repository, inert: Gemini on the pipeline is offered only behind a developer switch (`[assistant] offer_pipeline`, or `THIRTIES_OFFER_PIPELINE=1`) and isn't maintained; the on-device brain can be chosen (main menu or Preferences → Assistant) but is never the default. The on-device brain is still the goal: what's reconsidered after 0.3.0 is how its brain layer is built (salvage this pipeline or rewrite it), not whether Thirties has one. Until then Thirties runs in debug mode on the Frontier Brain. The shared-core fixes found on the way stay.

- **Gemma parses; Python does the rest.** One parse per message, in a long-lived session that reuses the KV cache: about 12 s for the first message and about 3.5 s after that in the benchmark. The context window is 8k tokens, with a safe budget and a fresh session if a call fails.
- **Python handles:**
  - references ("it", "the first X", "the 9 PM one")
  - loose times ("7", "later this morning", "after work")
  - relative placement and sliding, swaps, moves to other days
  - conflict options
  - a scored backlog with Gemma picking the best few
  - dialog acts (yes/no/option N)
  - repairing misfiled fields, retrying actions that depend on later ones
  - guards against invented changes or unasked sleep/work changes
  - plain-word errors
- **A verified voice:** Gemma rewrites short replies; Python keeps every time and title.

### Clients
- **Desktop app:**
  - chat beside the schedule (hideable)
  - multi-thirty items collapsed into cards, with concurrent items shown together
  - the "now" highlight and the sun position update live
  - availability counts only thirties still ahead
  - other days can be viewed and edited, each with its own conversation
- **Telegram bridge:**
  - locked to your chat, with `--check`
  - continues the desktop conversation, with `/new`
  - check-ins and "starts now" notifications

---

## MVP: released as 0.0.1, an alpha (agreed 2026-10-16; done 2026-10-17)

Done means a generic user can install Thirties fresh and use it daily, with no config files, dev tools or hand-run setup. Work happens on `restructure/one-core-two-brains`, in roughly this order:

1. **Fix Gemma in the Flatpak, the right way:** the LiteRT runtime is bundled in the Flatpak (the wheel is pure-py3 manylinux) and runs inside the sandbox. The model (not gated) is downloaded on first run, with progress. This replaces the host-process workaround.
2. **First-run setup and real Preferences.** No hand-edited TOML: brain; sync storage (a folder the user picks, or a Joplin note); Joplin connection and permission to check items off; Telegram; location (auto-detected, or a city); work days and hours; sleep; media wishlist usernames (profiles must be public). Everything is editable later in Preferences.
3. **Brains:** Gemma is the default. Gemini through agy is a developer option: selectable only when `agy` is installed and signed in, with a one-line note on how to set it up and no walkthrough. The user chooses which Gemini sources it uses and in what order: subscription through agy, API key, or both.
4. **Joplin write-back:** connect through Joplin's local API (Web Clipper service), queue anything that can't be delivered, and retry. With the user's permission, Thirties starts Joplin minimized when it needs it and Joplin isn't running.
5. **Telegram:** setup in the app (BotFather steps, token check, pairing your phone's chat, saved), and the bridge running as the app's background mode through the Background portal (autostart at login, switchable in GNOME Settings).
6. **Messages:** keep the check-in 10 minutes after an item ends; add reminders the user asks for at any time, on any day, and suppression on request.
7. **Chat panel as its own full-height pane** with its own header bar (the libadwaita split-view pattern), holding new conversation, the conversation picker and the brain.
8. **Sync to a user-chosen folder** (Drive via Insync, for example), with the Joplin note as the fallback.
9. **AM/PM only where it could be mistaken:** the first time when it isn't obvious from now, wherever a time crosses noon or midnight relative to the time before it, and on ambiguous bare hours.
10. **Rollover as a batch:** yesterday's unfinished items proposed together, confirmed in one go.
11. **Statistics in planning:** real durations in proposals; a warning when a plan exceeds the capacity you've actually shown.
12. **Conversation summaries** for history search.
13. **The release build, last:** a Flatpak manifest and GitHub Actions workflow (`.github/workflows/flatpak.yml`: tests, a `.flatpak` bundle on every push, an OCI image on GHCR from `main` and tags, and a GitHub Release from a `v*` tag, marked pre-release while the version is 0.x). Then a human PR and merge to `main`, then a fresh eval baseline (both brains, sim/judge on flash-low, within the 66% budget).

**Not yet tried by hand** (anything broken here is tech debt for the branch current when it's found): background permission and autostart, Detect location, pairing a phone by code, starting Joplin when needed, folder sync, and notifications from the installed app.

**Deferred until after the MVP:** contextual check-ins ("have you started?"), a headless Joplin CLI sync peer, calendar refinements (no calendar write-back), per-weekday routines, the connector abstraction beyond the storage transport, further SLM research (E2B only if E4B doesn't fit a device), Flathub, translations, a native mobile app, and housekeeping.

---

## 0.1: The day list (agreed 2026-10-17; released as 0.1.0 on 2026-10-30)

Real use of the MVP showed the root problem: the schedule does two jobs, the plan and the record. So every drift became a schedule edit, which brought shuffles, confirmations, nagging, and a day view full of things that never happened. 0.1 separates them.

### Principles
- **The task backend is the source of truth** (Joplin today). Every list lives there, including the day's list, and the user can edit any of it by hand. Thirties is a wrapper around the user's own notes. It stores only what has no home in them:
  - the plan (when things are scheduled)
  - the record (what actually happened, and when)
  - facts about items ("after shower", "not before 3", "needs daylight")
  - each list's role and each item's urgency
  - the link between a Today item and its home list
  - settings and conversations
- **Notes stay plain checklists.** Thirties never writes times, ids or markers into them.
- **The plan changes only when the user asks** (or agrees to a proposal). Nothing is assumed done.

### 1. Lists: a role per note, an urgency per item
Notes are organized by area of life (Home, Errands/Admin, Garden…), and urgency varies within each one, so there are two axes:
- **Role (per note, not per notebook):**

  | Role | Example | What Thirties does with it |
  |---|---|---|
  | routine | Morning Routine | feeds Today each morning, in order |
  | today | Today To-Do | the day's actual list |
  | menu | Weekend Ideas | offers items when there's free time, and expands "pick one item from Home…" into a suggestion |
  | list | Home, Errands/Admin, Garden, Shopping | items to work through |
  | project | Birthday To-Do | a one-off with an end |
  | reference | wishlists, "Do I want?" | never pushed; mentioned only when asked |
  | ignore | | not read |

- **Urgency (per item):** now, soon, whenever, someday, or a date.
  - The guess reads the note's own structure: headings (Active / Probation), blank-line groups, nesting (the leaf "Call about the boiler" is the action; its parents are context), and wording ("before the first frost").
  - The note's role and area give the default (Errands/Admin leans soon, Home leans whenever).
- **Who guesses:**
  - The chosen brain's model guesses, with Gemma as the fallback since it's always installed. Python doesn't attempt this judgment.
  - Roles: one small, constrained choice per note.
  - Urgency: guessed one note at a time, for new or changed items only.
  - Guesses are starting values; the user confirms or corrects them.
  - Each guessing task is also an SLM eval, with Gemini's answer on the same notes as the reference.
- **Setup:**
  - Thirties finds every notebook and note, preselects the relevant ones, and proposes a role for each note.
  - New notes that appear later are asked about once.
- **Profile → Your lists:** every item grouped by notebook and note, with an urgency choice (or a date) to bulk-edit. Urgency can also be corrected in conversation ("that's not urgent").
- **Restructuring is offered, never required.** A user with an empty backend gets a starter set (Today, a routine, a couple of lists). A one-time triage conversation for a monolithic list waits until after 0.1.

### 2. The Today note
- **Morning:** Thirties proposes the day. It includes the routine, asks which of yesterday's unfinished items to keep, and picks by urgency and fit. Once agreed, it writes the list to the Today note.
- **Linked to home lists:** a Today item copied from Errands stays linked to it, so ticking either one ticks both.
- **Edits by hand:**
  - Thirties re-reads the note, and a reworded item counts as a new item.
  - If a scheduled item disappears from the list, the user is told once.
- **Next morning:** declined items leave Today. Items with a home list are still on it. Items without one get a proposed home, as one list: "Rinse the tank filter → Errands/Admin".
- **Routine notes are unticked each morning** (with permission), so routines start fresh.

### 3. Plan and record
- **Done items:**
  - They grey out at the times they actually happened, like traffic behind you on a map.
  - "Done" with no time given means finished when reported, with the start estimated and marked as a guess.
- **Unreported items:**
  - They stay where they were, marked not reported, and the day view shows a quiet "behind: Shower, Journal".
  - Thirties never moves them on its own.
- **Redraw** (a button, or "replan") is one deterministic action, with undo. Python reflows what's left from now, around fixed items and item facts. The model steps in only when things don't fit, with one proposal ("drop the walk, or move the bulbs to tomorrow?").
- **Fixed commitments at risk:** the assistant speaks up once. It doesn't silently change the plan.
- **Facts about items, enforced by Python:**
  - how fixed an item is: fixed (calendar), anchored (meals, routines), or flexible
  - what must come first ("outside things after shower")
  - when it can't start ("not before she leaves")
  - daylight
- **Direct manipulation:** drag items, tap them done. This goes through `PlanTools`, like the assistant.

### 4. Messages
- **Light:** a heads-up before fixed commitments, plus reminders the user asked for.
- **Medium (default):** one message at the start of each stretch of the day ("This afternoon: X, Y, Z") and one check-in at its end ("What did you get to?").
  - Python cuts stretches at fixed commitments, work, sunset and sleep, up to about three hours each.
- **Heavy:** per item, grouped by thirty (the 0.0.1 behaviour).
- **Always:**
  - nothing during sleep or calendar events
  - nothing about items already reported
  - no check-in shortly after the user has talked to the assistant

### 5. The day view
- **Default page:**
  - "Now and next"
  - the rest of today in a compact list
  - earlier items folded into "Done today", a summary of what actually happened and when
- **Second page:** the full 48-thirty timeline.
- Try it, and change it if it doesn't feel right.

### Order of work (first versions of 0–5 landed 2026-10-18)
0. **A day-long sim** (`tests/day_sim.py`). The short sim froze the clock with two to four crisp goals, about 3/10 for realism against a real day. The day sim lives a whole day from a script: the clock runs, the real background service's messages reach the simulated user, hidden constraints come out when the plan breaks them, and a ground truth of what really happened scores the record. Scripts are written day stories (`tests/day_scripts.py`) and variations of them. Baseline it on 0.0.1 (branch `eval/0.0.1`: v0.0.1 plus the agy fix and the harness), then on 0.1.
1. **List roles and urgency.** `lists.py` stores them (synced); `brains/list_sorter.py` has the chosen model guess (Gemini a note per call, Gemma one choice per call); the background service guesses what's new every half hour; Profile → Lists and a Your Lists setup step for the user's choices; both brains use them; `set_urgency` in conversation.
2. **The Today note** (`today.py`). `add_to_today`, links to home lists (ticking either ticks both), scheduling a list item for today adds it. Mornings: routines unticked (a switch), ticked items cleared from Today, and the rollover covers what's still on Today plus pressing items. Hand edits are caught every two minutes. Routines stay in their own notes rather than being copied into Today each day.
3. **Plan and record.** `redraw` and `undo_redraw` (Python lays out the rest of today, around fixed things and `set_item_facts` facts; what doesn't fit comes off with a question); "not reported" items are never assumed done. Gemini's rules: record drift, don't reshuffle.
4. **Message levels** (off, light, medium by default, heavy), stretches of the day, quiet during sleep and calendar events and while the user is talking.
5. **The day view.** A Day page (Now, Next, Not reported with Done/Skipped, Done today at real times, Replan with Undo) and the Timeline page with drag to move.

Still to do in 0.1:
- ~~Measure the day sim's noise, then the full 106-day run~~ (done 2026-10-23, docs/SLM_BRAIN.md).
- The fixes from the first week of use (A below): done 2026-10-24, checked on 8 paired Gemini days.
- The 2026-10-24 build is used for a few days with no new blocker; then 0.1.0 is released (AGENTS.md §6.3).
- **Soak, Oct 24–27** (AGENTS.md §6.3). The first build was `0d6ecca` (clock from Sat Oct 24, 8:20 PM). Blocker 4 reset it: the build is now `eed92ae` (the fix is `747de89`), the clock restarted Sat Oct 24 at 9:44 PM, and the evaluation is Tue Oct 27 from 9:45 PM. Frictions as reported, with the proposed tag:
  1. **Polish (M):** calendar events aren't plan items you can tick off. An event is something you'd mark done, but Thirties treats it like a reminder: `log_outcome` refuses calendar events, and the Day page gives them no ✓. Make them plan items with an outcome, without changing the calendar.
  2. **Polish (S):** the chat in the app shows no times on messages. Every message now has a time stored, so show it. Related: a user message is stamped when the reply is saved, not when it's sent, so it should be stamped on arrival.
  3. **Polish (S):** ticking items done before their time leaves a confusing card in the schedule (two 9:00 PM items ticked at 8:10). The record is right: both are done, with an estimated 7:40 – 8:10 and the 9:00 plan kept. The display isn't. (a) Every expanded row shows "Planned", because the badge ignores status; this was already in 0.0.1. (b) Each row shows the joined title, "A + B". (c) The guessed 7:40 – 8:10 straddles two thirties. Thirties picked that time itself, so by §7.1 it should round to a thirty, and then it would show as one card. Also, both items got the same half hour; they could go back to back instead.
  4. **Blocker (agreed; fixed 10-24 in `747de89`):** an item that is added to a list and scheduled in the same turn is never linked, so ticking it done leaves the Joplin item open (heavy principle 2). This happened twice on 10-24. In each case the model called `add_task` (to the inbox note) and `add_event` in parallel in one reply, so `add_event` couldn't carry the task_id that `add_task` returns. Neither item went onto Today either. Prompt rule 9 ("add it first, then schedule it with the task_id") can't be followed with parallel calls, which makes this a core gap rather than a prompt gap. Fix: `add_task` takes an optional time (and `schedule_as`, a short name for the plan) and schedules the item itself, linked and put on Today; rule 9 now says to do both in that one call. (A title guard on `add_event` wouldn't have caught either case: the plan titles differed from the list wording.) Already the case in 0.0.1; it's a blocker because it breaks 0.1's headline, keeping Joplin current.
  - **Watch (check at the review):** unlinked add-and-schedule pairs, meaning `add_task` without a time plus `add_event` without a task_id in one reply. Look in the gate run's Joplin write scores and in real use. If it still happens, Python runs the add first and holds the `add_event` back with the new task_id, asking the model whether the two are the same thing.
  5. **Next:** a **drop box** list role ("grab bag"), its own type, for a place to drop things quickly without deciding where they go (e.g. an Inbox note). It can cover one notebook (it feeds that notebook's lists) or all of them. Thirties offers now and then to empty it, proposing a home for each item (one small decision each, which the user confirms), and adds new items straight to a proper list when it's obvious, using the drop box only when it isn't.
  6. **0.2, first item (blocker-level, but moved to 0.2 so its fixes ship sooner than a soak reset would allow): the Today note doesn't match the plan, and a routine is written wrong.** Not investigated yet. (a) A new item (not in Joplin) was scheduled. The assistant asked where it should go, got no answer, and said it would put it on Today To-Do, which was the right call. It isn't there: the reply claimed a write that didn't happen. (b) Today To-Do doesn't hold everything on the plan. (c) The morning routine is scheduled as its separate steps (one thirty, then the shower thirty), but Today got one item, "Morning Routine steps", with no sub-items. (d) Later that item was written back into the Morning Routine note itself, a wrong Joplin write. Wanted: a routine comes onto Today as ONE item titled with the note's name, with each of its items nested underneath. At the least, every routine item goes on Today. Never write Today items back into a routine note. Why it was proposed as a blocker: (a) and (d) are wrong or missing Joplin writes, and (b) breaks 0.1's headline.
- **Release check (2026-10-30):** unit tests green; the gate run is no worse than the milestone on the same 106 days, with no internal text (docs/SLM_BRAIN.md). The "no new blocker in 3 days" check first counted only the frictions reported directly. The full transcripts (Oct 14–30, read 10-30) show blocker-type problems during the soak too, and most of them already occurred on 0.0.1: `CALL redraw()` reached Telegram (10-27); a chat "done" and the app's ticks stored the planned times (10-25); ghost copies of a moved item, with outcomes on the wrong copy (10-27/28). 0.1 was released, and these, with friction 6, became the first fixes of 0.2.
- The SLM brain can redraw ("replan", "just figure it out") and carries the morning flow, but it has no actions yet for `add_to_today`, `set_urgency` or `set_item_facts`; add them once the day sim shows how often they're needed.
- Try the day view and the lists pages for real, and adjust.

---

## From the first week on 0.1 (2026-10-24): fixes in 0.1, then 0.2

The first week of real use on 0.1 (10-20 to 10-24) showed that most daily friction comes from a few gaps in the core, not from the model:
- Joplin and Thirties disagree.
- There is no idea of what kind of item something is.
- Stored times get rewritten.

The model spends its effort on bookkeeping and apologies, where it should be using judgement. The guiding principles behind this section are in `AGENTS.md` §7. Each item below is tagged with its size: **S** (hours), **M** (a day or so), **L** (several days, needs design).

### A. In 0.1: bugs with an obvious right answer (all done 2026-10-24 on `feature/0.1`)
1. **Every Joplin write is exactly linked** (M). An item scheduled from a list carries that item's `task_id`, and so does a Today line. A write happens only through the id; nothing is ever fuzzy-matched. "Dinner" once added *The Glass Orchard* to Today, and "Fish tank filter" ticked "Near shelf boxes". When there's no exact link, the assistant asks.
2. **What's done stays done** (S). Before offering an item (morning, rollover, pressing), check Thirties' own done record as well as Joplin. If Joplin couldn't be written, the item still isn't offered again.
3. **Fresh notes** (M). Re-read Joplin when the day changes and after every write. The window, the background service and the Telegram bridge share one copy. The window never refreshed on a day change, which is how "Dana's text" came back on 10-24.
4. **A failed Joplin change can't block the queue** (S). A permanent error parks that change, and the rest go through. One change failed about 1,500 times and held up everything queued after it while Joplin was closed. Media items are never ticked in Joplin.
5. **New lines never land under a Done heading** (S).
6. **The reply filter deletes real content** (S). Any paragraph containing "call" (for example "Call the landlord") was removed as "tool talk", which is how the 10-21 pressing list vanished.
7. **Telegram delivery** (S). Retry failed sends, keep a record of any reply that never reached Telegram and send it later, and log to a file rather than only to the console. Example: on 10-24 at 9:18 a reply reached the app but not Telegram.
8. **Each stored message carries its time, channel and build** (S), so issues can be placed by version and by channel.
9. **Times you report are recorded as you said them** (S). "Done" with no start gives the start as an estimate, marked as a guess, never the planned start. The reported end is kept.
10. **A failed tool can't be reported as done** (S). This is a deterministic check on the reply, not a prompt rule.
11. **Things at the same time don't knock each other out** (M). Adding something to a busy block never deletes the item there, and never deletes Work or Sleep. Sliding things later stops at bedtime (partly fixed 10-23).
12. **Start-of-block notices** (S). They go into the conversation history, under a lock against the Telegram thread. Repeats are blocked by item and time, not by internal id, which changes when the plan is re-made.
13. **The time model** (M), as agreed 2026-10-24:
    - Events keep their real times, and blocks are only how they're shown.
    - Times are rounded only when Thirties picks a time itself.
    - A schedule is shown in blocks. Asking about one item gives its real time plus its block ("12:15, in the 12:00 block").
    - The reply filter turns a stray time into block wording ("in the 12:00 block"), never into a different clock time. `says_minutes` goes.
    - **Fixed or flexible:**
      - Fixed by default: calendar events, appointments, flights, rides, concerts, shows, anything set by someone else's clock, and any daily item at a set time (the fish food at 5).
      - Flexible by default: everything else.
      - The model judges the unclear cases, and the item stores which it is.
    - A flexible item that starts mid-block and crosses into the next block moves to the next block, to discourage overstuffing. A fixed item never moves.

### B. 0.2: design settled enough to build (the details; the order of work is in "0.2" below)
1. **Joplin stays clean, and Thirties does the upkeep** (M). The user never has to manage two places.
   - Thirties adds items to the right list, in the right section.
   - Thirties records done items and moves them out of their lists into its Done log (decided below).
   - **Routine notes are templates**, never moved. Ongoing items stay on their lists and get a "worked on" line in the log.
   - **Every Joplin write is recorded** in Thirties' database: before and after, plus the conversation turn that caused it.
   - **Evals score those writes** as part of the grade. The day sim gets a Joplin fake whose writes are compared with the script's truth.
   - **The write log gets audited** against the conversations in real use until it's trustworthy.
2. **What kind of item** (M):
   - **once:** done means finished.
   - **ongoing:** done means "worked on it", and the item stays open until "finished".
   - **daily:** done means done today.

   Python reads the kind from the list's role, with a per-item override. The model only says "done" or "worked on it". Rollover, statistics and the Done log all follow from the kind. A skipped daily item is not "put off".
3. **Routines and daily anchors** (L):
   - **A routine is a template with a trigger:** daily, on some days (work days or days off), or on request. A packing list, for example, happens only when asked and is placed where asked.
   - **Each item in a routine has a placement:**
     - **fixed time:** the fish food at 5, every day;
     - **a usual spot with a fallback:** the morning routine belongs in the morning; if it's missed, after work on work days. Picking the fallback is the model's judgement, from the open slots Python lists;
     - **wherever asked.**
   - **Daily anchors that aren't on any list** (meals) are offered once as defaults and kept in the profile.
   - Every morning Python puts the day's routines and anchors on the plan. They never roll over, so the morning message never asks about them.
   - These facts live in Thirties' item facts, not in the notes.
4. **Things go moot** (S, after B3). Each item gets a "moot after" point:
   - a meal is moot at the next meal;
   - a daily item is moot at the end of the day;
   - a fixed item is moot once its time has passed.

   Moot items are never offered, rolled over or asked about. They're stored as "unknown", not "skipped". "You didn't mark lunch done; roll it over?" can't happen.
5. **"Remind me" schedules an item** (S). It goes on the list and the plan, and may carry a notification. A notification on its own is only for an explicit "ping me at 3", and it's called a ping or an alarm, not a reminder.
6. **Actual wake, sleep and work times** (M). Thirties asks with the morning routine ("when did you start work?") and at the end of work ("done with work?"). Sleep and wake are asked for now; a fitness tracker can supply them later. The rollover and statistics use the actual times.
7. **Context with each outcome** (S). When an outcome is logged, store:
   - how full the day was;
   - the gaps before and after;
   - the nearby events and their kinds;
   - the time since waking.

   Capture this at the moment it's logged, because the plan changes later. The analysis comes later.
8. **Placement with judgement** (L). For a new item, Python lists the candidate slots with their context: right after a stretch, in the middle of a big gap, at its end, or in a later gap. The model picks with a reason, using the item's kind and what's nearby. The current behaviour, "the next free block", piles things on.

### C. Later: design conversations (big; not before B1–B2 are designed)
1. **The views, under natural units.** Today the Day view and the Timeline overlap. Decide what each view is for across the five domains (tasks, schedule, calendar, tracking, planning), and how each shows sizes and positions you can feel rather than clock times.
2. **Planning across horizons.** Week, month and longer goals, broken down into days, with "how on track are we" at each level. Thirties currently plans no further than today.
3. **Helpers for Gemma.** Split each message into small steps with helpers (for example, count and separate the requests first), so the small model never one-shots a whole turn. This goes together with the model spike (After 0.1, item 3).
4. **The bar for the Frontier brain.** A frontier model handed the raw Joplin backlog can plan a day better than our harness does today. The harness should beat that baseline, so measure it as a reference.

5. **Bug reports from chat** (early idea). A way to flag a message in the chat as a report to the developers, so a problem can be filed with its conversation context without leaving the app. Open questions: where reports go (an issue tracker or a project inbox), and how a fix reaches a running build that was started from a development environment.

### D. Housekeeping tied to the above
- **Memory notes that paper over bugs get deleted once their bug is fixed.** Six of eleven qualify (the list is in the 10-24 review). One was never right: shower things go after work only when the morning was missed. Keep the five real preferences.
- **The profile's "Near-term goals"** are out of date (the garden app release is done), which feeds stale offers. A future fix: goals are dated, and they're checked during weekly planning (C2).
- **Contradictions found:**
  - Frontier rule 9 ("don't offer meals or routines") against B3.
  - The memory note "items don't cross block boundaries" against A13.
  - Routine items were copied into Today on 10-21, against §2 of 0.1 ("routines stay in their own notes").

  Each is resolved by the item that replaces it.

### Decided
- **Where done items live in Joplin** (2026-10-24): a single Thirties notebook with one Done note per month. Each done item is one dated line naming the list it came from. Items move out of their lists into it, and undo moves them back. There are no per-list or per-notebook Done sections, because more places means more ways to fall out of step. Routine items stay in place (they're templates). Ongoing items stay too, with a "worked on" line in the log.

---

## 0.2: Trustworthy data, and a day that sets itself up (agreed 2026-10-30; branch `feature/0.2`)

The scope is everything from the 0.1 soak and the Oct 14–30 transcripts, plus section B above. All of it is in 0.2 rather than split with 0.3. The full friction list is in `docs/eval_reports/frictions/2026-10-30_oct14-30.md` (gitignored). Codes like J1 and S3 refer to it. Each block lands on the branch as it's done, so daily builds get the fixes as they come.

**Block 0: the data is right** (blockers, first; all six done 2026-10-30)
1. **Today matches the plan, and routines are written right** (soak 6, J1, J2, S9). Everything on today's plan is on Today. A routine goes on as one item, named after its note, with its steps nested under it. Nothing is written back into a routine note.
2. **Completion times** (J8, J9). A "done" in chat with no time is stored at the time it was said, as an estimate (start = that time minus the planned length). A tick in the app is stored at the time of the tick. Notices and replies see ticks.
3. **Ghost copies and outcomes on the wrong item** (S3, S8). Moving or redrawing an item moves it; it never leaves a copy behind. An outcome is written only to the item the user named, on the day they meant.
4. **Internal text never reaches the user** (A1). Python strips `CALL …` lines and any tool syntax before a reply is sent. Retry prompts ("[System check…]") are kept out of the visible history.
5. **Check the possible recurrences** in the database: Work moved on 10-27 (S1), and done items offered again on 10-25 (J3). Fix whichever is real.
6. **Every Joplin write is recorded and scored** (B1). Every write is logged (`joplin_writes`: the operation, the lines it took out and put in, and the message that caused it), and the day sim's Joplin facts check what must hold: nothing written into a routine, everything on the plan is on Today, what's done is ticked, and no line appears twice.

**Built 2026-10-30 (items 7–29, horizons C2, Gemma C3 and After 0.1 items 2, 5–9), in parallel streams merged on `feature/0.2`:** A1 kinds, lasting facts, moot, rollover; A2 routines, anchors, the day proposal, weekly patterns; B lists, drop box, Done note, remind me, pencilled in, later days, note edits, triage; C the overlap model, placement, push back, times; D missed items, schedule replies, bursts, retries, Telegram, mirroring, chat times, contextual questions; E actual times, outcome context, calendar choices, goals, memory review, connectors, housekeeping, the Frontier bar; F Gemma parity, step-by-step parsing, model-neutral runtime; G planning horizons. Then I (loose ends: skip buttons, Your week, Gemma horizon talk, on-track lines), and a sunrise/sunset message (useful for timing lights: off by default, Preferences or "tell me at sunset"). Then J (the timeline: Agenda | Timeline, Day and Week) and K (the last gaps). Still to do: the headless Joplin sync peer (moved into 0.2 from Later), the local model spike (stream H), and the full evals.

**Block 1: the day sets itself up**
7. **What kind of item** (B2): once, ongoing or daily.
8. **Routines and daily anchors** (B3, R1, R2, R6). A typical morning's two routine thirties go on every day without being asked: feed the fish, make coffee, pack lunch and breakfast in one; make bed, shower, journal and brush teeth in the other. Fixed times are kept (fish food at 5), and known facts are applied (dinner takes an hour; outdoor plans wait until after the shower). **Routines repeat on their own schedule:** every day, every other day, every 12 days, some weekdays, or on request. The schedule is stored with the routine, and Python counts from the last time it was done, not from a fixed date. **Skipping one** asks, like a subscription would: skip for today (it comes back tomorrow), skip this time (the next one is a full cycle later), or skip until a day you pick. The same three choices appear as buttons in the app and as a short question in chat.
9. **Things go moot** (B4, R5).
10. **The morning rollover offers only what should roll over** (R4). No routine items, no generic "dev" blocks, nothing done or moot, and a plain question.
11. **The assistant proposes the day** (A6). It covers the daily items plus what keeps goals on track, so the user doesn't have to micromanage.

**Block 2: lists and items**
12. **New items go on the right list and in the right section, without asking** (B1, J5). The **drop box** list role (soak 5) is a fallback for when it isn't obvious. Done items move to the monthly Done note.
13. **"Remind me" schedules an item** (B5, C4).
14. **"Pencilled in" items** (O3): on Today, but not given a time.
15. **Planning tomorrow and later days** (O2).
16. **Editing a note's structure** (J7): sub-items, and splitting a line.

**Block 3: the schedule model**
17. **Overlapping, nested and coincident items** (S2, T4): one coherent model. Items placed alongside never move, split or hide each other; Work shows under what's placed on top of it; a group reads as one entry.
18. **Placement with judgement** (B8, S5): no cramming; "later" means a real gap.
19. **"Push everything back" includes what's past and unmarked** (S4).
20. **Times** (S6, S7). "Now" is the real time. Thirties never picks minute times or a time that crosses blocks. Calendar events can be ticked (soak 1). Ticking items before their time leaves a clean card (soak 3).

**Block 4: messages**
21. **Missed items** (C2): shown with the "you're in this block" line, one per line, without duplicates, and not for the current block. **No "did you get to the rest?" after every done** (C5). **Late notices are dropped**, not sent stale (C3).
22. **Schedule replies** (A5): from now on, with no "(until…)" when the next item follows. Grouped items read as one entry.
23. **Act, don't ask** (A3). Don't make up explanations or capabilities (A4). Reply once to a burst of quick messages (A8).
24. **Telegram** (T1, T2, T3): timeouts retried automatically; formatting escaped; the desktop chat mirrored to the phone.
25. **Times on chat messages in the app** (soak 2).

**Block 5: records and the rest**
26. **Actual wake, sleep and work times** (B6). **Context with each outcome** (B7).
27. **Calendar** (O1): "not mine" per recurring series; mine / show only / ignore, per calendar.
28. **Stale goals** (A7), and **memory notes that paper over fixed bugs get deleted** (D).
29. **The eval counts only minute times Thirties picked itself** (gate write-up, docs/SLM_BRAIN.md).

**0.2 soak** (AGENTS.md §6.3): started Fri Oct 30 (build `c52394e`); with no new blocker, the review is Mon Nov 2 evening, then the Profile audit (0.3).

## 0.3 (0.3.0 cut 2026-11-12, on `feature/0.3`; what's below is still open)
**Small things from a second look at 0.3.0** (none harms data; each is rare; for 0.3.x):
- Making a new note while moving several items checks the source note before the new note is made, not again just before the source note is written.
- Clearing ticked lines from Today matches them by wording, so a same-worded line ticked later the same day can be cleared with it; store how many of each were ticked.
- A write whose reply is lost, read back as changed by the user in the meantime, can apply an added or ticked line twice; remember what was sent in that case too.
- Ticking a duplicated item by its open-copy number shifts when the user ticks an earlier copy; tie it to the item id instead.
- A private item is shortened to its title one way only, so a rename or split from the cloud brain may drop its hidden detail; give it a restorable placeholder, or refuse those on private items.
- A labelled secret's value stops at the first space or comma ("password: correct horse battery staple"); take the rest of the line.
- The private-note list is empty until the lists are first read in a process; a cloud call before that has only the pattern filters.
- Pushing items back past bedtime leaves the one that can't move where it was, possibly overlapping one moved into its place; say so, or find it a gap.
- Meal windows are built on the day's start date, not the plan's date (matters only if a day can start before midnight).
- "Put on Today today" and the undo of a drop compare calendar dates, not the diurnal day, after midnight.
- Leftover-pool lookups fall back to a substring match; require a unique match or ask.
- A tick 15 or more minutes past a half hour can store a finish time later than now; never end after now.
- Asked for the on-device brain while it's switched off, the chat answers "Unknown brain"; name the switch instead.

**Switched off in 0.3.0** (each stays off until its study passes):
- `[assistant] turn_bookkeeping`: off. The one-prompt turn's bookkeeping (failures tracked per item, retries checked like any other round, history keeping only the final reply, a reply glued onto a call read as both). Off is the turn loop as it was before, pinned by `tests/turn_baseline.json`. The shared rollback (a refused or broken change leaves the plan as it was) is not behind the switch.
- `[assistant] offer_pipeline` (or `THIRTIES_OFFER_PIPELINE=1`): off. Gemini on the scaffolded pipeline (parked, see the SLM brain section above).

- **Rethink the Profile:** it overlaps with other stores. Its "preferences" section can hold near-copies of memory notes, and it also overlaps with lasting item facts, routines and anchors, Your week, calendar choices and list roles, which now hold the same kinds of things in structured, enforced form. Decide what the Profile is still for (probably the free-text "who you are": goals, life context, what matters), what moves into the structured stores, whether memory notes and the Profile merge, and how the assistant uses whatever remains. Audit the overlap first: list every place a fact about the user can live.
- **Sleep and wake from a tracker:** read when the user fell asleep and woke from Google Health / Fitbit (or Health Connect on the phone) instead of asking every day, which quickly becomes tedious. The Sleep span and the routine's "on waking" placement then follow the real times.
- **Scratchpad notes:** a project note used for brainstorming is not a to-do list. When an idea moves to the project's real backlog (often a file in its repo), it's deleted from the note or moved to an archived copy, so the note never holds a stale second backlog and the original idea can still be found. Thirties should support that: offer to move ripe ideas to the right backlog rather than scheduling them straight off the note, clear what's moved, and not treat a scratchpad note as a to-do list. An inbox note is a fast-capture list to sort. Test this with an invented unsorted inbox and its hand-sorted version as the answer key.
- **The Done notebook shouldn't be top-level:** Thirties makes its own top-level "Thirties" notebook for the monthly Done notes (`done_log.py`: `DONE_NOTEBOOK`, looked up only where `parent_id` is empty, so moving it by hand just makes a new one). Users who keep a tidy top level don't want that. Make the location a setting (a notebook path, found by path, not just title), default `Archive/Thirties`, and move the existing notebook and its notes there. More generally, Thirties should never create notebooks without asking.
- **Blocking, told to the assistant:** the user says it and the assistant handles it, either as a standing rule (the dishes always come before baking, unless the user says to skip them today) or as one item waiting on another (taking the bike in for repair waits until a call to the shop that last serviced it). Within a day this is mostly there: span facts `after` (facts.py) already keep outdoor items after the shower for that day's plan. What's new: standing rules that apply every day, with a per-day exception, and a backlog item that waits on another item, possibly across days, so it isn't proposed until the blocker is done and comes up again when it is.

### From the 0.2 soak (tagged Blocker / Polish / Next)
Reported 10-31 (Sat, day 1). The causes were checked against the stored data and the code.
1. **The Agenda breaks the block contract** (Next, then raised to a Blocker on 10-31; **fixed in 0.2**: Now is the whole current thirty, past is only what's whole thirties are over, and every row shows only its block's start, a fixed thing at its own time, with no "planned", no ranges and no ":00". Now's rows can be skipped too. The day Timeline's rail also marks sunrise, solar noon and sunset). One 9:00 block was spread across all three sections: Feed the fish under the past items ("planned 9:00 AM"), Make coffee under Now, and Pack lunch onward under Next. The sections cut at each item's minute (the routine steps are 6 minutes apart under the hood), but the cards show "9:00". The fix: the Agenda works in thirties. The current thirty is Now, as a whole. An item counts as past only once its thirty is over. No section may show a time that contradicts the section it's in.
2. **What the assistant is keeping track of, visibly** (Next), and **a promise that was silently lost** (Blocker). A late-night request to watch a new film at the weekend was pinned to the week (horizon_plan, week of 10-26), but the morning proposal never offered it.
   - **Cause:** the pin points to the item's id, and the id hashes the note. When the item moved from Weekend Ideas to a new Watch List note, the pin pointed nowhere, and `HorizonPlanner.candidates` skips it without a word (`tasks.get(item_id)` is None).
   - **Also:** Watch List was guessed "someday", and candidates never include someday.
   - **Fixed in 0.2:**
     - A move carries its pins and horizon to the new id (`list_tools._rekey_horizons`; the old rows go out and new ones come in, so it syncs).
     - A pin whose id is gone (moved in Joplin) finds its item by the same wording, if exactly one item has it; otherwise it's logged, not dropped silently.
     - On a week's last two days, its unplaced items are pressing ("from the plan for this week, which ends tomorrow"), like something due.
     - An existing pin like this one resolves to its new note by its wording, with no data repair.
   - **Someday is never proposed: wrong** (Next, part of horizons in 0.3). A someday item with a clear "maybe this year" should be worked into the long horizons: spread over the year for as long as it'll take, then trickled down into a month, a week and a day, so that on that day, months later, it's reliably offered. Add a horizon above year, **"beyond"** (a decade or a lifetime would be the wrong frame): everything on the backlog the user wants to get done someday.
   - **The feature (0.3):** a visible place for what the assistant is tracking but hasn't scheduled ("penciled in": pinned to the day, the week, the weekend). It shows in the Agenda, so the user can tell "tracked but not mentioned" from "never tracked". If the user turns it down on Saturday, Sunday gets it without asking again.
3. **Timeline month and year views** (Next), with the items' names on them. Week has no names; rethink that a little too. Move the Day/Week switch: it sits in an awkward place.
4. **Journal is blue (one-off) on the Timeline** (Polish). The other routine steps are green (daily). `timeline_layout.look_of` colours by wording (`kind_by_wording`), and "Journal" matches no daily word. A routine step is daily because it's in a routine, whatever its wording.
5. **A rolled-over podcast twice at 8:30 PM** (Blocker: ghost copies again). After the user accepted the rollover of "Robin's podcast", `apply_rollover` moved yesterday's copy to today, and then the model's add_event made a second one (plan_changes 42 and 46). The user deleted one from the Day page.
   - **Cause:** apply_rollover calls `update_event` with `day=yesterday`. `execute` swaps `day_plan` to yesterday's, so `plan_for("today")` in `_move_to_day` builds a fresh copy of today instead of returning the one in use. The moved span lands only in that copy, and add_event's duplicate guard checks the one in use.
   - **Fixed in 0.2:** `plan_for` returns the plan in use for its own date, even while a call works on another day.
6. **Found in the transcript, not reported:**
   - **Push back stranded Feed the fish** (Blocker). After a late wake, "push everything back" moved every routine step except Feed the fish, which stayed at 8:00 (its 6 minutes were over). A step whose time has passed but that isn't done still has to move. **Fixed in 0.2:** push back works in whole blocks (from the thirty that was `by` ago).
   - **Not a bug: "one reply stored two or three times", and the empty reply.** These are hidden drafts. The chat shows only the final reply (`_show_only`); a dump of the history that included the drafts was misread.
   - **The morning message called the waking routine "passed" at 7:34 AM, before the user was up** (gone with the next item).
7. **Triple texted at sunrise** (Blocker). Three messages arrived at once: the morning message, the day's proposal, and "when did you wake up?". The first two were too long. The wake question should wait for a tracker (0.3).
   - **Fixed in 0.2:**
     - The morning is one message. The model's proposal turn also says what's already planned, yesterday's leftovers and a holiday, with one question.
     - The routines and anchors put on by themselves are no longer listed; they're logged.
     - Waking time isn't asked any more; it's used when the user says it. The work start and end questions stay, at the "heavy" level.
8. **Double outlines at the Timeline's notches** (Polish). Where a card's dimple is drawn, the outline doubles: on both sides of free stretches, and on the right side of scheduled cards.
9. **Clock times under the hood are still too exposed** (to discuss for 0.3). They exist only to keep a block of small items from being overstuffed and to order them within it. The week Timeline's "cascading" morning routines are a granularity nobody needs, for routines especially, and maybe for every item. Revisit when planning 0.3, together with item 1.
10. **A late wake shrinks the day on the week Timeline** (Next). Reporting a wake at 8:40 recorded the night's Sleep as running until 8:40, and the waking day is drawn as the time Sleep doesn't cover (`timeline_layout._awake_range`), so Saturday's column starts at 9:00 while the other days start earlier. The day's frame should stay the same; the late wake can show inside it as sleep that ran over, or not at all.
11. **When does a day begin?** (to discuss for 0.3). So far it's sunrise. But getting the morning routine done before work (a goal) often means waking and doing things before sunrise, and a wake-up before the sunrise thirty currently falls at the end of the previous day's canvas. Proposal: the day starts at least one full block before sunrise (usually one and some change, so about two). Decide together with item 10 and the Agenda's blocks (item 1).
12. **Adding from the day Timeline needs a free block** (to discuss for 0.3). The only way to add something there is a free stretch's "plan here". To put an item where another already is, the user has to make it in a free block and then drag it over, which is clumsy. Any thirty, taken or not, should take a new item: a click or long-press on a slot or a card's edge, and items share the time as they already can.
13. **Light, dark or follow the system, in the main menu** (Next). This is standard in GNOME apps (an `Adw.StyleManager` color scheme, kept as a local setting).
14. **Are Profile, Memory & Lists and Preferences split the right way?** (to discuss with the Profile audit). The rule so far: *Profile, Memory & Lists* is what Thirties knows about the user and their things, which the assistant also changes in conversation. Its tabs are Profile (free text), Memory (notes), Lists (each note's role) and Routines (routines and anchors). *Preferences* is how the app is set up and connected: General (location, usual week, your week, Timeline units, calendars), Assistant (which brain), Tasks (Joplin, the sync peer, notebooks, wishlists), Sync, and Phone & Messages. Where it blurs: "Your usual week", "Your week" and the calendar choices are facts about the user, set in conversation too, but they live in Preferences.
15. **Routines in the Agenda use the time gutter too** (Polish). They're the one section still in the old rows.
16. **Message level order** (Polish). Preferences lists Light, Medium, High, Off; it should be High, Medium, Light, Off.
17. **The "sunrise message" with the sunrise switches off.** It wasn't the sunrise notice: nothing with its text ("🌅 Sunrise.") was sent, and the switches are off. It was the morning message ("☀️ Good morning!"). That comes when the day starts and waking plus half an hour has passed. The day starts at sunrise, so with a planned wake before sunrise it lands right at sunrise and reads like a sunrise notice. **Decided:**
   - The morning message comes at the planned wake time, not at sunrise. If the planned wake is before sunrise, the day has to be current by then (item 11).
   - The sunrise notice comes at sunrise, as its switch says.
   - The user can set the planned wake to sunrise, or relative to it ("half an hour before sunrise"), as a standing choice in Your usual week and Your week, and by saying so. Today it's only a clock time.
   - When the planned wake is sunrise itself and the sunrise notice is on, the two are one message: the morning message, opening with the sunrise.
18. **A day's conversation is titled with the hidden morning instruction** (Polish). `ConversationStore.save` (memory.py) titles a conversation with its first user message once, and the first one is now the hidden instruction for the morning proposal turn. The title should come from the first message the user actually wrote (skip hidden ones; leave it untitled until there is one).
19. **Spell check in the message box** (Next). Misspelled words get the usual red underline, and right-clicking one offers suggestions (plus add to dictionary and ignore). The composer is a plain `Gtk.TextView` (chat_panel.py). The GNOME way is libspelling, which works on a GtkSourceView buffer, so the composer becomes a `GtkSource.View` styled like the current one. Use the system language by default. **Checked (11-01):** the GNOME 50 runtime has GtkSourceView 5 (with its typelib), enchant-2 (hunspell and nuspell providers) and the dictionaries, but not libspelling (not in the Platform or the Sdk). So the manifest bundles libspelling as one small meson module (gtk4, gtksourceview-5, enchant-2 and ICU are all in the Sdk; build it with introspection for the Python bindings). Dictionaries come from the runtime's Locale extension, which installs the languages the system uses (en_US is there here, de_DE isn't), so nothing to bundle for them.
20. **The weekly plan pulled single tickets from a backlog, and marked decisions and a dependent step "can't wait"** (11-02; Blocker for planning). A note of decisions that other people wait on was set to `backlog`, and a project index note to `menu`. The week plan then (a) pulled single tickets out of the backlog note (a numbered "Which font for the logo?" question), (b) marked a dependent step ("After the draft is reviewed: send it…") and plain decisions "can't wait", and (c) copied each item's whole long text into the plan. The right roles were `reference` for the index and `list` (or item 21's `requests`) for the waiting note, but (a) to (c) are bugs whatever the roles.
   - **(a) Likely cause, from the code:** the week planner's own candidates leave backlog items out (`horizons.CANDIDATE_ROLES`), but `pin` and `pin_to_period` have no role check, so the model can pin a backlog ticket directly. The frontier prompt only asks it not to. Fix: Python refuses, or redirects, a pin of a backlog item to the project's one block ("<project> dev"), and the same goes for every way into a plan (propose, apply, the tools).
   - **(b)** `list_sorter.NOW_CUE` lets a "day" guess stand on words like "before", "back", "now" and "due", which decisions and dependent steps often contain. Two rules: an item that waits on something ("after X", "once X", "when X", or under a "Waiting" or "Blocked" heading) is never "day" until X is done, and a question or decision ("Which…?", "Decide…") isn't "day" without a date.
   - **(c)** A plan entry shows the item's head (its first clause, or up to about 60 characters); the full text stays on the item and shows on open.
   - **The note shape to support.** Checked against the code:
     - *One top-level checkbox per sitting, with a rough time ("Garden app: review the mockups and pick one (~30 min)").* Not handled yet. Nested checkboxes are parsed with `parent_task_id`, but the week planner offers them one by one like any other item, and nothing reads "(~N min)": durations come from history or the model. Wanted: a parent with children is planned as one block, and "(~N min)" (also "~1 h", "(20m)") sets that block's length.
     - *Nested checkboxes are the micro-tasks, ticked along the way.* Partly handled: they're parsed as children. Wanted: they show as the block's steps (as a routine's do on Today) and are never planned on their own.
     - *Plain nested bullets are context.* Handled: only checkboxes become items, so plain bullets are never scheduled. They should show as the block's notes.
     - *Anything waiting on something else is a plain bullet, not a box.* Handled, for the same reason. The "after X" rule in (b) covers items that stay boxes.
     - *The parent is done once all its children are ticked.* Not handled. Wanted: when the last child is ticked, Thirties ticks the parent (one Joplin write, logged like any other) and tells the user.
21. **A `requests` role: items other people are waiting on** (Next; design agreed 11-02). Until it exists, such a note is a `list` whose items belong to This week. It covers a note of open requests, emails awaiting a reply, people waiting on the user, and the like.
   - **Its own role, not a refinement of `list`.** It differs in what drives planning. A `list` item's horizon is a guess about the item itself. A request's urgency comes from facts Python can count: how long it has waited, and whether it blocks someone. The assistant should also talk about it as someone else's wait ("Riley has been waiting four days on the font question"). The sitting shape (a parent as one block, children as steps, "(~N min)", the parent done when its children are) belongs to every list (item 20), so `requests` inherits it rather than owning it. Later a connector (email) can feed requests that live in no note.
   - **Items are sittings:** each top-level checkbox is one block, its length from "(~N min)" (default one thirty), its children shown as steps.
   - **Urgency from waiting and blocking, in Python.** Thirties records when it first saw each item (the note doesn't say). An item that blocks someone (under a "Blocking" heading, or marked "(blocks …)") is "this week" from the day it appears and "can't wait" after 3 days. Any other request is "this month", becoming "this week" after 7 days. A date in the item wins, as everywhere. The user can still set a horizon, which sticks. The thresholds are a starting point, to tune in the soak.
   - **Gated items:** an item worded "after X", "once X" or "when X" isn't planned until X is done. X is matched to an item in the same note (ticked means done), or else the assistant asks once and remembers the answer.
   - **Planning:** requests come into the week and the day plans as candidates like `list` items, ranked by the urgency above, with the wait in the reason ("waiting 5 days; blocks Riley"). Several short ones (under about 15 minutes each) can share one block ("Requests: 3 quick ones").
   - **Done:** done items move to the Done note as usual. A request that came from a person (or later an email) can offer a reply ("Tell Riley it's decided?"); a shared note needs nothing more, because the other person reads it.
22. **The Agenda's lower sections are cluttered and confusing** (11-02). Not marked yet, Now and Next work well; the sections below them don't, and one row showed only a hex id. Four problems:
   - **(a) A "Done today" row titled `5c03e7a1b2f4`, in the evening, later than now. Fixed in 0.2 (11-02).**
     - The cause, from the data: on Telegram the user reported watching a film the previous evening, with its start and end times (8:15 PM to 10:45 PM). The model called `log_outcome` with yesterday's item id and no day. The id wasn't on today's plan, so `log_outcome` treated it as something done that wasn't planned: a new activity on today, titled with the id, 8:15 PM–10:45 PM tonight. Yesterday's film stayed unmarked, so it still shows under the no-time-yet section.
     - Not caused by note rewrites: `5c03e7a1b2f4` is a plan item's id, not a list item's. The log shows no plan items orphaned today, apart from last week's film pin.
     - The fix: an item id on another day's plan is recorded on that day (`_find_span` says which day, and `log_outcome` follows it; other tools ask for the day). An id is never used as a title. Done (or partly done) can't start or end more than 10 minutes after now; the tool says to give the day instead.
     - Repairing existing data: delete the bad row from the Day page, and tell Thirties the film was watched yesterday at those times.
     - **Not a daylight-saving or day-bucketing bug** (checked 11-02, as DST ended on 11-01). The row is stored at 8:15 PM EST on 11-02: tonight, so it's in today's window and shows under "Done today" correctly for where it was put. The mistake was the date it was written to. The correct entry (11-01, 8:15 PM EST) belongs in yesterday's window. Every stored time from 10-30 to 11-03 has the right offset (-04:00 before 2 AM on 11-01, -05:00 after). Day windows across the change are right (10-31 runs 7:00 AM EDT to 6:00 AM EST, 24 hours). Clock times parse with the right offset ("yesterday 8:15 PM" to 11-01 20:15 -05:00, "1 AM" to 11-02 01:00). Time zones are `ZoneInfo` throughout, with no cached fixed offsets.
   - **(b) "On the list, no time yet" / "Pencilled in: give one a time, or leave it."** Two names for one thing (0.2 item 14), and the rows can't do anything: no way to give a time, leave it, or tick it.
   - **(c) "Routines: Skipping one isn't putting it off."** The subtitle is cryptic. "Morning Routine, on the plan at 7:00 AM" still offers Skip after 7:00 has passed. The state is the earliest step still unmarked (`routines.day_routines`), so it goes stale as soon as the morning's first step is behind. Meanwhile one of its steps (Feed the fish) is already under "Done today", so the routine reads as duplicated. Soak item 15 (the gutter) is part of this.
   - **(d) Overall:** three more sections, each with an explanatory subtitle, under a clean Not marked yet / Now / Next.
   - **Design (agreed 11-02). Requirement: a routine may be planned in parts across separate blocks (some steps early, the rest later in the morning).**
     - Not marked yet, Now and Next stay as they are.
     - **No Routines section.** A routine is a card in the flow (Not marked yet, Now or Next), titled with the routine's name, with its open steps as rows that can be ticked. **A split routine is one card per block:** each card holds the steps planned in that block and shows the routine's shared count ("Morning Routine · 3 of 8 done", with "part 2" on the later card). Ticking a step on either card updates both counts. Skip on any of the cards skips the whole routine for the day (its menu says so), and "Skip this part" marks only that card's steps skipped. Skip (today, this time, until…) moves into that card's menu. Done steps go to Done. A routine that's due but not on the plan shows under No time yet with an "Add" button. This replaces soak item 15.
     - **"No time yet"**: one name, no subtitle, after Next. Each row has ✓ (done), "Plan" (a popover with two or three open times from `slot_options`, and "Ask Thirties") and "Not today" (back to its list only). More than five items show five and "N more".
     - **"Done today"**: collapsed by default, its count in the header ("Done today · 2"), in time order, dimmed, and only what has happened.
     - No subtitles anywhere to explain a section: if a section needs one, its name is wrong.
   - **Editing notes Thirties tracks, safely.** A list item's id hashes its note, its exact text and which copy of that text it is, not its line. So these are safe through the Joplin API: adding lines, removing lines, reordering, ticking, editing plain bullets and headings (except into or out of a Someday heading). Changing an item's text, or moving it to another note, gives it a new id. Its pin, horizon, urgency, facts and Today link then stay with the old id. A pin is recovered only when exactly one item has the old wording. Two things to watch: removing an earlier identical line shifts a later copy's id, and rewording an item through Thirties (edit_list_item, move) carries its records over. So reword items Thirties has planned or pinned through Thirties, or reword only items it hasn't planned yet.

23. **The best model for each device** (Next; not built). Thirties should recommend the strongest local model that runs well on the user's hardware. The ladder itself, by device class, with the numbers, is measured in `docs/MODEL_LADDER.md`. The app side:
   - **Detect the hardware**, at setup and when it changes (a new GPU, more RAM). Read the GPUs from Vulkan (llama.cpp's device list gives each one's name, memory, and whether it's integrated). Read system RAM from `/proc/meminfo`, and the CPU's cores. On the phone app (later), read RAM and whether there's a usable GPU or NPU from the platform. All of this works inside the Flatpak; nothing needs root.
   - **Pick a class:** phone; laptop with integrated graphics (no discrete GPU, 16 GB RAM or more); 8 GB GPU (6–10 GB of VRAM); 12–16 GB GPU; above that, later. When the GPU and RAM disagree (8 GB of VRAM but 8 GB of RAM), the smaller class wins.
   - **Confirm it on the device:** run the existing speed probe (`thirties_core/brains/slm/speed_probe.py`, seconds per message in the brain's real call pattern) on the class's pick. If it's slower than about 10 s a message, step down a rung and say so.
   - **Offer it:** in setup and in Preferences → Assistant: "Recommended for this computer: <model>, about N s a reply, an X GB download", with the runner-up under it. The download is resumable and checksummed, with a free-space check. The old model stays until the new one has passed the probe.
   - **Manual override:** the whole ladder, each model with its size and its expected speed here (measured if probed, else estimated from the class), plus "Use a model file I have". The choice sticks until the user changes it.
   - **The ladder ships with the app** as a small data file (model, file, checksum, size, class, measured accuracy), so updates can move a model up or add one. It's never fetched live.
   - **Depends on the runtime decision** (separate, later): with LiteRT only, the ladder is Gemma E2B, E4B and 12B. llama.cpp opens the rest.

## Soon, not today
- **Benchmark local models on other devices:** a desktop with an 8 GB GPU and a phone (needs the mobile app). The probe is `tests/model_spike.py` (0.2 stream H). Models that don't fit in VRAM or RAM are still candidates: some users will take spilling to RAM or disk, and the wait, in exchange for a smarter model.
- **People to keep in touch with:** a list of friends and family with when each was last seen in person, texted, called, or spent quality time with (the categories can overlap). It can be one more list, and the assistant suggests "you haven't talked to so-and-so in a while; maybe send them a text".
- **Where the reading list comes from:** Goodreads stopped sharing lists publicly, so 0.3.1 reads the library export the user saves by hand, and reminds them to export again when they finish a book. Think about this some more later: something that stays current by itself, such as Open Library's public reading lists (a Goodreads export can be imported there once), or whatever service shares lists openly by then.
- Proposed: telling the assistant what you're doing now (an open-ended activity) never reshuffles the plan: it holds the plan, with no missed marks and no nudges for what it overlaps, until you say you're done or ask what's next. Ongoing work counts as worked on, not completed.

## Maybe (on probation)
Ideas that may not be wanted. Don't build without asking.
- **Help writing tasks:** the assistant helps draft tasks in the user's style, based on their earlier notes and tasks.

## After 0.1

1. **Use it for real days and log friction.** That's still the best input. Turn each friction point into a sim scenario.
2. **SLM understanding and efficiency** (judge: understanding 3.4, efficiency 3.4 on generated scenarios):
   - Decision fatigue: when the user says "you pick" or is low on energy, propose one low-effort plan and apply it on "sure". Tasks need a rough effort estimate for this.
   - Multi-part messages drop a part (50% on the parse benchmark: "work ran until 4:30, and move budget review to 4:30" loses the work change). Add a "did I cover everything in the message?" check in Python: look for nouns from the message that matched no action.
   - "Dinner, cooking and eating, listening to X" becomes three items; it should be one item with X alongside.
   - Speed: try E2B for parsing, shorter keys in the output, and a lighter context.
3. **Spike: which on-device model.** Compare Gemma 4 E4B with other small models that fit the same devices: Phi-4 Mini (3.8B) and Qwen (3–4B, and 7–9B where memory allows), on the same tasks: the parse benchmark (`tests/slm_parse_eval.py`), list sorting against Gemini's answers, and the day sim. Measure accuracy, latency and memory, and check the licence. First, put the brain behind a model-neutral runtime: `json_call`, `text_call` and the parser session are all it uses. Then check which models LiteRT-LM can run; llama.cpp (GGUF, Vulkan, JSON-schema grammars) is the fallback. Keep Gemma's own strengths in view: it was built for on-device use, it takes audio (for voice later), and it already runs on the GPU in the Flatpak.
4. **Contextual messages** ("have you started X?", "are you on your way?") only for items that matter, chosen by the app. Don't build this until the rule is clear.
5. **Calendar refinements:**
   - remember "not mine" decisions per recurring series, not per occurrence
   - choose per calendar: mine, show only, or ignore
   - (not planned: writing events back to Google Calendar)
6. **Connector abstraction (Anti-Pattern 1):** `TaskSource` and `CalendarSource` interfaces, beside the existing `SyncTransport`.
7. **Weekly patterns:** different routines per weekday (work hours, sleep).
8. **Triage for monolithic lists:** a one-time conversation that proposes splitting a list sorted by time horizon into lists by area of life.
9. **Housekeeping:**
   - `pyproject.toml` dependencies are stale (`astral` is unused; `litert-lm-api` should be optional)
   - `inference.py` hard-codes `~/dev/Thirties` runner paths
   - unused imports
   - the DST fall-back hour edge case: same-zone comparisons use wall time
   - the desktop app's periodic refresh runs on the UI thread
   - GUI tests in CI (they skip there: no display)
10. **Later:** Flathub, translations, a native mobile app. (The headless Joplin sync peer moved into 0.2.)
