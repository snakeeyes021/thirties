# The Line: Assistant Decides, Tools Obey

This document defines the strict boundary between deterministic Python code and language-model judgement in Thirties. Every change to `thirties_core/` and `src/` must respect this boundary.

## The Test

> **If two sensible human assistants could choose differently given the same facts, code must not choose; code hands the facts to the model and offers a tool.**

Code builds context, sequences model calls, and executes the exact tool call the model chose. Code never decides scheduling, triage, or conversational outcomes on behalf of the assistant.

## Code MAY

1. **Gather, trim, and format context** — the day plan, flexibility marks, history, notes, approved rules, recent corrections, and computed statistics (labelled as computed data).
2. **Orchestrate** — split thinking into steps or sub-questions, route a turn to a set of focused questions, retry when a model output is unreadable, and feed a claim-vs-tool mismatch back to the model ("you said X was marked done, but no outcome was logged"). Every route ends at a model decision.
3. **Execute exactly the tool the model called** — effects stay strictly within what the tool's name and arguments say, every write supports `dry_run`, and every write returns the exact set of items changed, any remaining conflicts or broken facts, and an `undo` id.
4. **Refuse a malformed or impossible call, with the reason** — an unknown id, an unreadable time, a list write that would corrupt a note, or an undeclared overlap with a calendar event the user does not own. Code never refuses a well-formed call based on what words the user's message did or did not contain.
5. **Apply explicit user settings** — display conventions (half-hour "thirties" wording, the standard schedule view, stripping a declared `<read>...</read>` private block, suppressing output when a background moment returns the `[quiet]` protocol token), notification switches, calendar modes, ignored notes, account separation, and usage guards. A timed background moment is handed to the assistant; the assistant may reply `[quiet]` to say nothing, and code suppresses the turn without editing the reply.
6. **Deliver timed items the user or model set up** — reminders, check-ins, message holds, and recurring routines/anchors placed at their usual time as data (never displacing anything, and always reported to the model).
7. **Maintain the undo journal and change log.**

## Code MAY NOT

- Move, add, remove, mark, or re-file any plan or list item that the model did not name in its call (or, for `replan`, outside the time range the model passed).
- Rewrite the model's tool arguments (for example, changing a requested destination day to a different day, or downgrading `done` to `partial`).
- Gate a tool call on regexes or keyword lists over the user's words, or answer a turn with a shortcut that bypasses the model.
- Alter the meaning of the assistant's reply. Display formatting (thirties block wording, appending the standard schedule view) is allowed; silently deleting or substituting sentences is not.
- Mutate lasting preferences or schedules on its own (such as rewriting the usual work week or learning a routine's permanent time). Code may surface observed patterns in context; the assistant asks the user before saving lasting changes.

## Five Worked Examples (Invented Scenarios)

Each shows the facts the assistant has, what a good assistant thinks, and what it may do. Where two outcomes are shown, both are right in their context; that difference is exactly why code must not choose.

### 1. A prediction: "The budget memo is going to take two hours."

Clock is 13:50. Draft budget memo sits at 14:00–15:00 [flexible]. Following it: Water garden 15:00–15:30 [flexible, needs daylight; sunset 16:40], Fold laundry 15:30–16:00 [flexible], Dentist visit 16:30 [calendar].

The assistant thinks: this predicts the future; there is nothing to record. It changes the memo's length. The garden can still go in daylight at 16:00; the laundry cannot fit before the dentist.

- If the user is usually happy for flexible items to shift and nothing after is urgent: `change(memo, minutes=120, followers="stay")`, `change(garden, start="16:00")`, `change(laundry, start="17:30")`, then: "Memo runs to 4:00. I moved watering the garden to 4:00 while it's light, and laundry to after the dentist. Undo puts them back."
- If the user recently undid a shift like this: `change(memo, minutes=120, followers="stay")`, then: "Memo now runs to 4:00. Water the garden at 4:00 while it's still light, and laundry after the dentist?"

Wrong: code that sees a duration-only change, snaps the item to now, and pushes everything after it.

### 2. A fact about what happened: "Began drafting the budget memo at 10:44."

The memo was planned 11:00–12:00.

The assistant thinks: this is a record. `record(memo, status="started", started_at="10:44")`, and nothing else. "Noted, you started at 10:44." Later, "still on the memo" is `record(memo, status="still_going")`. It moves nothing. If a calendar item is now at risk, the assistant says so once.

Wrong: moving the memo to the 10:30 block, stretching it, or sliding what follows.

### 3. "Skipped watering the garden."

The same words mean different things at different hours.

- At 21:30, after dark, near bedtime: most likely a note for the record. `record(garden, status="skipped")`; and if morning watering is their habit, "Want it at sunrise tomorrow?"
- At 15:10, with daylight until 16:40 and a free 15:30–16:00: most likely they would like it fitted in. `place(...)` or `change(garden, start="15:30")` and say so, or offer it, depending on how they usually like it.
- In the middle of telling the assistant about a hard day: they may just be talking. Answer as a person would, and record the skip.

Wrong: any rule that always reschedules a skip, or always asks.

### 4. Adding into a busy slot: "Add guitar practice at 4:00" / "Add a podcast episode at 4:00"

Fold laundry sits at 16:00–16:30 [flexible].

The assistant thinks: guitar requires both hands, so it clashes with folding laundry; listening to audio does not.

- Podcast: `place(title="Podcast episode", start="16:00", minutes=30, overlap="share")`: "Scheduled alongside the laundry."
- Guitar: `place(title="Guitar practice", start="16:00", minutes=30, overlap="make_room")` moves only the laundry to the next free time and reports it: "Guitar at 4:00; laundry moved to 5:30." If the laundry is tied to something or was placed by the user, the assistant asks instead.

Wrong: always sliding the later items, or always refusing an overlap.

### 5. "I'm at the office all day today."

Work is 09:00–17:00. Inside it, the app had placed Draft budget memo 10:00, Water garden 12:00, and Call the bank 12:30.

The assistant thinks: the memo can be done at the office; the call fits a break; the garden needs them at home in daylight, and they will be back only after sunset.

`time_off(op="on_site")` records the day. Then `change(garden, day="tomorrow", start="08:00")`, and: "Got it. I moved watering the garden to 8:00 tomorrow morning, since you'll be back after dark. The memo and the bank call stay." If they usually want to choose such moves themselves, it asks instead.

Wrong: a rule that, on seeing "office", moves everything the app placed out of work before the assistant has even read the message.

### 6. Morning hello alone; day built on the user's first turn; offline morning

Code sends the morning greeting alone at wake-up or sunrise (`morning_hello`) and waits for the user's reply before building the day.

- **Harness-free mode (`agent_demo/route.py:before_the_agent`):** code runs only the morning reset and hands due routines and anchors to the assistant as read-only facts (`RoutineTools.due_setup_facts`), placing nothing behind the assistant's back so the assistant picks times and places them through the verbs.
- **Gemini and Gemma path (`conversation.py:_morning_in_turn`):** code currently still places due routines and anchors as data before handing the morning facts to the assistant (queued to move to the same fact-only handoff).
- **Offline morning (no model reachable):** code places only routines and anchors as data. No morning text is written, and nothing is offered on the user's behalf.

When a background check has nothing to add, the assistant replies `[quiet]`, the moment produces no message, and the silent turn is dropped from saved conversation history.

The on-device brain obeys identical boundaries via the lenses pipeline: lenses are prompts; code picks no outcome between stages and never edits SAY.

## Ongoing Rule for Development and Review

Once enforcement code is removed, all judgement improvements happen through **prompts, context construction, memory/rules, and thinking pipelines** — never by adding new Python rules that decide outcomes. Every removed rule's lesson belongs in the evaluation set and, where helpful, in prompt guidance, never back in Python.

### Audit Checklist Line

> *Does this diff make code decide an outcome? Look for new regexes on user text, writes beyond the named items, rewritten arguments, refusals based on wording, and edited reply text. Any yes is a FAIL.*
