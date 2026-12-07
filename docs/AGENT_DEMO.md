# Claude, harness-free (developer-only)

A demo with people behind the wall. The app is the facade and the display; a
plain Claude agent is the crew that operates it. This is not an app feature
and not more harness. The app hands the turn to `claude` and shows what comes
back; the agent judges, and the app's verbs do exactly what it calls.

## What it is

- The third Assistant choice, "Claude (harness-free developer debug mode)", in
  the main menu and in Preferences → Assistant. Picking it is the whole switch:
  a turn then runs the `claude` program directly, with Claude's own system
  prompt and its normal tools, in its own workspace folder. (Environment
  variable `THIRTIES_AGENT_MODE=1` holds it on for one run.)
- The account `claude` signs in from is a folder chosen on purpose, in
  Preferences → Assistant → Claude ("Claude account folder"). It is never
  `~/.claude`, however the path is written; with no folder chosen, Claude does
  not run.
- The workspace is a private folder (mode 0700) under the app's data folder.
  It holds a short job note, a read-only copy of the repo, and two message
  folders.
- Falling back to the regular assistant happens only when the agent is
  unavailable (usage limit, error, no program). That is the lunch break, and a
  one-line notice says so once.

## What the agent is told (the job note)

`thirties_core/agent_demo/job_note.md`, added to the end of its system prompt:

- What Thirties is meant to do, and that judgement is the agent's: the app
  gathers facts, and its tools do exactly what is called and report everything
  they touched.
- How to judge: read the situation first (a fact, a prediction, a request, a
  question, or talk), act when confident the user welcomes it and explain how
  to undo it, ask first when a change touches something they care about.
  Their approved rules always win.
- The tools (below), the notes folder, rules, messages, and what never to do.

There is no procedure rulebook in Python, no word gate, no reply check.

## The tools: `bin/thirties-tool`

One command, run on the host, reaching the running app over a socket (the app
answers only while a turn runs).

- `bin/thirties-tool` with no arguments lists the verbs.
- `bin/thirties-tool <verb> '<json>'` runs one. The twenty-one verbs are the
  same ones the other assistants have (`thirties_core/verbs/`): reads `look`,
  `find`, `history`, `world`; changes `place`, `change`, `take_off`, `replan`,
  `record`, `record_day`, `facts`, `lists`, `period`, `routine`, `time_off`,
  `remind`, `quiet`, `memory`, `calendar`, `settings`; and `undo`.
- Every change returns `changed` (everything it touched), `conflicts_left`,
  `facts_broken` and an `undo_id`. `"dry_run": true` previews any change.
- Two read-only extras: `describe_state` (the state database's tables) and
  `query_state` (one SELECT, up to 200 rows; a note set to be ignored never
  shows).

There is no separate write command. Changes to the user's own list lines go
through `lists` (the agent may tick, untick and edit them freely and names each
one in its reply; removing one the user wrote needs `"confirmed": true` after
they said yes).

## Undo

Every change is journaled with who made it and why, so `undo` (the verb) takes
it back. The user can send `/agent-undo` in the app or on Telegram for the same
thing: the last change is undone. The agent is told `/agent-undo` exists.

## The blueprint

The repo is the blueprint: a read-only copy in the workspace (files without
write permission), refreshed by the app when the app version changes. The agent
reads it to learn how each feature is supposed to work. It never edits app
code or its own job note.

## Data

- Reads of Joplin and the app state are direct.
- Changes go through the verbs only, so they are journaled and can be undone.
- Privacy: one setting, "Hide private details from Claude" (off by default), so
  the agent sees the user's real data. When on, chat and tool traffic are
  shielded; the agent can still read the data directly. The regular assistant
  keeps its own shield.

## Looping the agent in

At the start of each turn the app adds, before the user's words:

- `SINCE YOUR LAST TURN`: changes made outside this run (routines the app set
  up, its own placements, messages it sent, hand edits in the user's lists)
  and whether `to-agent/` has items.
- `RECENT CORRECTIONS`: recent instances over the past fortnight where the user reverted or
  changed what the assistant did.

Nothing else is wrapped around the turn.

## Message dropbox

`to-agent/` and `from-agent/` in the workspace, one small text file per
message. When the agent writes to `from-agent/`, one line goes to the engineers
only. Notes are evidence, never tasks: nothing starts
work. No service runs in the background.

## Notes and rules

Plain-text notes of facts in `notes/`, and `notes/learned.md` for how the user
likes their day handled. A standing rule is saved as text only after the user
says yes. The user's own words always beat notes. No seasons, no size caps, no
review pages.

## How we'd know it works

The user says something isn't right and it gets put right with no argument over what
the agent is allowed to do. It never says "I can't" about something possible on
their own data. The user can ask what the app did for it and it knows. Their data can
always be rolled back. Over weeks its notes get shorter.
