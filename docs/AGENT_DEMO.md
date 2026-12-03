# Agent demo mode (developer-only)

A demo with people behind the wall. The app is the facade and the display; a
normal Claude agent is the crew that operates it. This is not an app feature
and not more harness. The app stays a dumb front-end: it hands the turn to
`claude` and shows what comes back.

## What it is

- A Developer-options switch, off by default. When on and chosen, a turn runs
  the `claude` program directly: Claude's own system prompt, its normal tools
  (Bash, Read, Edit, Write and the rest), in its own workspace folder.
- The workspace is a private folder (mode 0700) under the app's data folder.
  It holds a short job note, a read-only copy of the repo, and two message
  folders.
- Falling back to the regular assistant happens only when the agent is
  unavailable (quota, error, no program). That is the lunch break, and the
  existing fallback notice is shown.

## What the agent is told (the job note, under 40 lines)

- What Thirties is meant to do: a daily planner, the day cut into thirties,
  Joplin is the one true record, and where the vision lives.
- Who the user is and that their word wins over the blueprint and over its own notes.
- The job: make it act right, and fix what breaks.
- Keep plain-text notes of facts (what happened) for the engineers, and tell
  them what you did.
- The app's tools, pings and routine placement exist; use them if you want.
- Ask in chat before keeping a new tool that runs as code, and before adding
  new folders or tags to the user's real Joplin. One-off commands are fine if they
  leave nothing behind.
- If you spot a standing rule, offer "would you like me to save this as a rule?".

There is no procedure rulebook, no word gate, no reply check, no write guard.

## The blueprint

The repo is the blueprint: a read-only copy in the workspace (files without
write permission), refreshed by the app when the app version changes. The agent
reads it to learn how each feature is supposed to work. It never edits app
code or its own job note.

## Data

- Reads of Joplin and the app state are direct.
- Writes to Joplin go through one small command in the workspace that calls
  the app's writer, so every change lands in the change journal and
  `/agent-undo` can roll it back. The agent is told `/agent-undo` exists.
- The app's tools are offered through a second small command (list, call by
  name with JSON). Never forced.
- Privacy: one setting, off for this path, so the agent sees the user's real data.
  The regular assistant keeps its own shield.

## Looping the agent in

At the start of each turn the app tells the agent what it did in its name
since the last turn (pings sent, routine steps placed, any other app action)
and whether `to-agent/` has items. Nothing else is wrapped around the turn.

## Message dropbox

`to-agent/` and `from-agent/` in the workspace, one small text file per
message. When the agent writes to `from-agent/`, one line goes to the engineers
only. Notes are evidence, never tasks: nothing wakes a lead or starts
work. No service runs in the background.

## Notes and rules

Plain-text notes of facts. Standing rules as text are fine, and the user's own
words always beat notes. No seasons, no size caps, no review pages.

## How we'd know it works

The user says something isn't right and it gets put right with no argument over what
the agent is allowed to do. It never says "I can't" about something possible on
their own data. The user can ask what the app did for it and it knows. Their data can
always be rolled back. Over weeks its notes get shorter.
