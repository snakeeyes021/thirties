"""Schema definitions for the 21 verbs (Gemini and CLI exporters)."""

from __future__ import annotations

import copy
from typing import Any, Dict, List

_WRITE_PROPS: Dict[str, Any] = {
    "dry_run": {"type": "boolean", "default": False, "description": "Preview exact changes without writing."},
    "corrects": {"type": "string", "description": "Optional undo_id (u_...) this call reverses or corrects."},
}

_DAY = {"type": "string", "description": "YYYY-MM-DD, 'today', or 'tomorrow'."}
_TIME = {"type": "string", "description": "24-hour HH:MM on that day (e.g. '16:00'). "
         "04:00 up to sunrise is that day's own early morning; 00:00 to 03:59 is late that night."}
_MIN = {"type": "integer", "minimum": 1, "maximum": 1440, "description": "Duration in minutes (1..1440)."}
_REF = {"type": "string", "description": "Item id (p:... or l:...) or an exact unique title."}
_ITEM_ID = {"type": "string", "description": "Plan item id (p:...)."}
_LINE_ID = {"type": "string", "description": "List line id (l:...)."}
_NOTE_REF = {"type": "string", "description": "Note id (n:...) or exact note title."}


def _write_schema(props: Dict[str, Any], required: List[str] = ()) -> Dict[str, Any]:
    merged = dict(props)
    merged.update(_WRITE_PROPS)
    out: Dict[str, Any] = {"type": "object", "properties": merged}
    if required:
        out["required"] = list(required)
    return out


def _read_schema(props: Dict[str, Any], required: List[str] = ()) -> Dict[str, Any]:
    out: Dict[str, Any] = {"type": "object", "properties": dict(props)}
    if required:
        out["required"] = list(required)
    return out


VERB_SPECS: List[Dict[str, Any]] = [
    # --- Reads (4) ---
    {
        "name": "look",
        "read_only": True,
        "description": "Read-only view of a day: plan items with flexibility marks, after-now slice, unmarked items, open time stretches, leftovers, calendar invites, if-there's-time items, or formatted schedule.",
        "schema": _read_schema({
            "day": {**_DAY, "default": "today"},
            "scope": {
                "type": "string",
                "enum": ["plan", "after_now", "unmarked", "open_time", "leftovers", "calendar", "if_time", "not_yours", "schedule"],
                "default": "plan",
            },
            "min_minutes": _MIN,
            "daylight": {"type": "boolean"},
            "after": _TIME,
            "before": _TIME,
            "show_schedule": {"type": "boolean", "default": False, "description": "Attach standard schedule display below reply."},
        }),
    },
    {
        "name": "find",
        "read_only": True,
        "description": "Read-only search of lists, backlog, dropbox, and reminders by text or filters (note, urgency, due_before, horizon).",
        "schema": _read_schema({
            "text": {"type": "string"},
            "note": _NOTE_REF,
            "urgency": {"type": "string", "enum": ["now", "soon", "whenever", "someday"]},
            "due_before": _DAY,
            "horizon": {"type": "string", "enum": ["day", "week", "month", "year", "someday"]},
            "include": {
                "type": "array",
                "items": {"type": "string", "enum": ["lists", "backlog", "dropbox", "reminders", "done"]},
                "default": ["lists", "backlog"],
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        }),
    },
    {
        "name": "history",
        "read_only": True,
        "description": "Read-only past data: conversations, statistics, item history, week overview, people, epic reports, list style, verb change log, or recent user corrections.",
        "schema": _read_schema({
            "kind": {
                "type": "string",
                "enum": ["talk", "conversation", "stats", "item", "week", "people", "epic", "style", "changes", "corrections"],
            },
            "query": {"type": "string"},
            "id": {"type": "string"},
            "from": _DAY,
            "to": _DAY,
            "days": {"type": "integer", "minimum": 1, "maximum": 365},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        }, required=["kind"]),
    },
    {
        "name": "world",
        "read_only": True,
        "description": "Read-only external/clock info: current time & sun, weather forecast, sky/moon phase, or media suggestions.",
        "schema": _read_schema({
            "kind": {"type": "string", "enum": ["now", "weather", "sky", "media"]},
            "day": {**_DAY, "default": "today"},
            "media": {"type": "string", "enum": ["book", "film", "show", "any"], "default": "any"},
        }, required=["kind"]),
    },
    # --- Plan writes (4) ---
    {
        "name": "place",
        "read_only": False,
        "description": "Schedule an item at a clock time, in the earliest open gap ('anywhere'), or in 'If there's time'. Always set overlap: share, make_room, or leave.",
        "schema": _write_schema({
            "title": {"type": "string", "description": "Title of a new item (provide exactly one of title or line)."},
            "line": _LINE_ID,
            "source": {"description": "What this block stands for on the lists: one list line (l:...), a list of lines ([l:..., l:...]), or a whole note (n:...). Instead of line; a list or note also needs title."},
            "relation": {"type": "string", "enum": ["direct", "session"], "description": "direct: doing this block finishes its source; session: time spent on it, the source stays open until recorded for good."},
            "day": {**_DAY, "default": "today"},
            "when": {"type": "string", "enum": ["at", "anywhere", "if_time"], "default": "at"},
            "start": _TIME,
            "end": _TIME,
            "minutes": _MIN,
            "after": _TIME,
            "before": _TIME,
            "daylight": {"type": "boolean"},
            "overlap": {"type": "string", "enum": ["share", "make_room", "leave"]},
            "fixed": {"type": "boolean", "default": False},
            "exact_time": {"type": "boolean", "default": False, "description": "Show this item's exact clock time instead of its half-hour block, in the app and in every message about it. Set it whenever the user asks to see the clock time for this item; otherwise leave it out."},
            "placed_by": {"type": "string", "enum": ["user", "assistant"], "default": "assistant"},
            "category": {"type": "string", "enum": ["activity", "task"], "description": "Use 'task' for a new ad-hoc task with no existing list line (name its list in note, so it gets a line there and survives the morning reset); use 'activity' (default) for ephemeral one-day items like meals or breaks."},
            "note": {"type": "string", "description": "For a new task (with title): the list it belongs on, as n:<id> or its exact title. It gets a line there, linked to this block. Choose it yourself; don't ask first. A drop box takes only things from its own notebook."},
            "today_line": {"type": "boolean", "default": True},
        }, required=["overlap"]),
    },
    {
        "name": "change",
        "read_only": False,
        "description": "Edit one planned item (start, end, minutes, day, title, fixed, or swap_with). Later items move ONLY if you set followers to 'shift' or 'make_room'.",
        "schema": _write_schema({
            "item": _REF,
            "start": _TIME,
            "end": _TIME,
            "minutes": _MIN,
            "day": _DAY,
            "title": {"type": "string"},
            "fixed": {"type": "boolean"},
            "exact_time": {"type": "boolean", "description": "Show this item's exact clock time (true) or its half-hour block (false), in the app and in every message about it. Set true whenever the user asks to see the clock time for this item."},
            "swap_with": _ITEM_ID,
            "followers": {"type": "string", "enum": ["stay", "shift", "make_room"], "default": "stay"},
            "placed_by": {"type": "string", "enum": ["user", "assistant"]},
        }, required=["item"]),
    },
    {
        "name": "take_off",
        "read_only": False,
        "description": "Take item(s) or a time range off a day and file them where specified (remove, day, if_time, set_aside, dropped, or archived).",
        "schema": _write_schema({
            "items": {"type": "array", "items": _REF, "minItems": 1},
            "range": {
                "type": "object",
                "required": ["start", "end"],
                "properties": {
                    "day": _DAY,
                    "start": _TIME,
                    "end": _TIME,
                    "trim": {"type": "boolean", "default": True},
                    "include_work": {"type": "boolean", "default": False},
                    "include_sleep": {"type": "boolean", "default": False},
                },
            },
            "to": {"type": "string", "enum": ["remove", "day", "if_time", "set_aside", "dropped", "archived"]},
            "day": _DAY,
            "when": {"type": "string"},
            "why": {"type": "string"},
            "confirmed": {"type": "boolean", "default": False},
        }, required=["to"]),
    },
    {
        "name": "replan",
        "read_only": False,
        "description": "General re-layout for a range: relayout flexible items, shift them by minutes, or fill free stretches with new items. Reports every move and anything that did not fit.",
        "schema": _write_schema({
            "day": {**_DAY, "default": "today"},
            "from": _TIME,
            "until": _TIME,
            "mode": {"type": "string", "enum": ["relayout", "shift", "fill"]},
            "by": {"type": "integer", "minimum": -720, "maximum": 720, "description": "Minutes for mode='shift'."},
            "keep": {"type": "array", "items": _ITEM_ID},
            "priority": {"type": "array", "items": _ITEM_ID},
            "include": {"type": "array", "items": _ITEM_ID},
            "include_past": {"type": "boolean", "default": False, "description": "Also move every unmarked item whose time is already over into the range."},
            "add": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "line": _LINE_ID,
                        "minutes": _MIN,
                        "daylight": {"type": "boolean"},
                        "after": _TIME,
                        "before": _TIME,
                    },
                },
            },
            "unplaced": {"type": "string", "enum": ["report", "tomorrow", "if_time"], "default": "report"},
        }, required=["mode"]),
    },
    # --- Undo (1) ---
    {
        "name": "undo",
        "read_only": False,
        "description": "Restore everything one previous change touched (by undo_id or 'last').",
        "schema": _read_schema({
            "id": {"type": "string", "description": "undo_id (u_...) or 'last'."},
            "partial": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False},
        }, required=["id"]),
    },
    # --- Recording & facts (3) ---
    {
        "name": "record",
        "read_only": False,
        "description": "Record what happened to an item (done, partial, skipped, started, still_going, open, unknown). Never moves any other item.",
        "schema": _write_schema({
            "item": _REF,
            "status": {"type": "string", "enum": ["done", "partial", "skipped", "started", "still_going", "open", "unknown"]},
            "started_at": _TIME,
            "ended_at": _TIME,
            "at": {"type": "string", "description": "When it was finished, as a clock time ('14:30' or '2:30 PM'); same as ended_at."},
            "minutes_ago": {"type": "integer", "minimum": 0, "maximum": 1440, "description": "It was finished this many minutes ago (0 = just now)."},
            "minutes": _MIN,
            "expected_end": _TIME,
            "by": {"type": "string", "enum": ["user", "someone_else"], "default": "user"},
            "for_good": {"type": "boolean", "default": False},
            "relation": {"type": "string", "enum": ["direct", "session"], "description": "Overrides how the block was placed: direct finishes its source, session leaves it open (default when omitted)."},
            "tick_source": {"type": "boolean", "description": "true ticks the source list line(s) now; false (or omitted without relation='direct'/for_good) leaves them open and ticks only the Today copy."},
            "note": {"type": "string"},
        }, required=["item", "status"]),
    },
    {
        "name": "record_day",
        "read_only": False,
        "description": "Log wake, sleep, work start/end timestamps, or energy rating (1..5). Work keeps its planned hours, with the real times recorded beside them; Sleep moves to its real times. Nothing else changes.",
        "schema": _write_schema({
            "day": {**_DAY, "default": "today"},
            "woke": _TIME,
            "slept": _TIME,
            "work_started": _TIME,
            "work_ended": _TIME,
            "energy": {"type": "integer", "minimum": 1, "maximum": 5},
            "energy_note": {"type": "string"},
        }),
    },
    {
        "name": "facts",
        "read_only": False,
        "description": "Set or clear item constraints, urgency, horizon, or notes (never moves spans).",
        "schema": _write_schema({
            "item": _REF,
            "set": {
                "type": "object",
                "properties": {
                    "minutes": _MIN,
                    "after": {"type": "array", "items": _REF},
                    "before": {"type": "array", "items": _REF},
                    "not_before": _TIME,
                    "done_by": _TIME,
                    "daylight": {"type": "boolean"},
                    "exact_time": {"type": "boolean", "description": "Show this planned item's exact clock time everywhere, because the user asked to see it."},
                    "fixed_at": _TIME,
                    "goes_with": {"type": "array", "items": _REF},
                    "exclusive": {"type": "boolean"},
                    "shares_with": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"with": {"type": "string"}, "together": {"type": "boolean"}},
                        },
                    },
                    "travel": {"type": "object", "properties": {"minutes": _MIN}},
                    "time_set_by": {"type": "string"},
                    "relies_on": {"type": "string"},
                    "urgency": {"type": "string", "enum": ["now", "soon", "whenever", "someday"]},
                    "due": _DAY,
                    "estimate": {"type": "object", "properties": {"amount": {"type": "number"}, "unit": {"type": "string"}}},
                    "horizon": {"type": "string", "enum": ["day", "week", "month", "year", "someday"]},
                    "note": {"type": "string"},
                },
            },
            "clear": {"type": "array", "items": {"type": "string"}},
            "lasting": {"type": "boolean", "default": False},
        }, required=["item"]),
    },
    # --- Lists (1) ---
    {
        "name": "lists",
        "read_only": False,
        "description": "Edit Joplin lists (add, tick, untick, edit, remove, move, split, subtasks, new_list, regroup, set_role). Edits/ticks run freely with undo; deleting a user-written line requires confirmed=true after asking the user.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["add", "tick", "untick", "edit", "remove", "move", "split", "subtasks", "new_list", "regroup", "set_role"]},
            "note": _NOTE_REF,
            "line": _LINE_ID,
            "expect": {"type": "string"},
            "text": {"type": "string"},
            "after_line": _LINE_ID,
            "section": {"type": "string"},
            "nested": {"type": "boolean", "default": False},
            "checkbox": {"type": "boolean", "default": True},
            "to_note": _NOTE_REF,
            "to_section": {"type": "string"},
            "parts": {"type": "array", "items": {"type": "string"}, "minItems": 2},
            "steps": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "title": {"type": "string"},
            "items": {"type": "array", "items": _LINE_ID},
            "role": {"type": "string", "enum": ["list", "project", "backlog", "menu", "dropbox", "reference", "ignore"]},
            "confirmed": {"type": "boolean", "default": False},
        }, required=["op"]),
    },
    # --- Period, routine, time_off, remind, quiet, memory, calendar, settings (8) ---
    {
        "name": "period",
        "read_only": False,
        "description": "Period plans (week/month/quarter/year/day): show, list candidates (read-only), pin, or unpin items.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["show", "candidates", "pin", "unpin"]},
            "period": {"type": "string"},
            "items": {"type": "array", "items": _LINE_ID},
            "budget": {
                "type": "object",
                "properties": {"sessions": {"type": "integer"}, "minutes": _MIN},
            },
        }, required=["op"]),
    },
    {
        "name": "routine",
        "read_only": False,
        "description": "Routines: anything that repeats, with steps or without (lunch, feeding a pet, a walk every other day, a morning routine). set makes or changes one in a single call; one without steps needs no note. Also list, place, skip, remove, and week for the usual work/sleep hours.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["set", "list", "place", "skip", "remove", "week", "anchor"], "description": "anchor is an older form of set."},
            "name": {"type": "string", "description": "Which routine. With set, a name that isn't one yet makes a new one without steps."},
            "repeat": {"type": "string", "description": "How often: 'every day', 'every other day', 'every 12 days', 'weekdays', 'work days', 'days off', 'Mon and Thu', 'on request'. Every N days counts from the last time it was done."},
            "at": {"type": "string", "description": "Its usual time (set), or the time to put it at (place): 24-hour HH:MM, or 'wake' with set."},
            "after": {"type": "string", "description": "With set, instead of at: what it comes right after, by name (e.g. 'Lunch'). Add at only if that has no usual time."},
            "minutes": _MIN,
            "fixed": {"type": "boolean", "description": "Whether its time is fixed (it never slides) or can move."},
            "last_done": _DAY,
            "confirm": {"type": "boolean"},
            "fallback": {"type": "string"},
            "skip": {"type": "string", "enum": ["today", "this_time", "until"]},
            "until": _DAY,
            "day": {**_DAY, "default": "today"},
            "parts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "start": _TIME,
                        "after": {"type": "string"},
                        "steps": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
            "overlap": {"type": "string", "enum": ["share", "make_room", "leave"], "default": "leave"},
            "learn": {"type": "boolean", "default": False},
            "anchor": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "edit", "remove", "decline"]},
                    "at": _TIME,
                    "minutes": _MIN,
                    "days": {"type": "array", "items": {"type": "string"}},
                },
            },
            "week": {"type": "object"},
            "refresh_untouched": {"type": "boolean", "default": True},
        }, required=["op"]),
    },
    {
        "name": "time_off",
        "read_only": False,
        "description": "Log days off, work return, away ranges, pauses, or on-site/off-site status. Leaves spans untouched.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["off", "back", "away", "end_away", "pause", "unpause", "on_site", "off_site"]},
            "from": {**_DAY, "default": "today"},
            "to": _DAY,
            "what": {"type": "array", "items": {"type": "string"}},
        }, required=["op"]),
    },
    {
        "name": "remind",
        "read_only": False,
        "description": "Set or cancel a ping reminder, or toggle start-time check-on. Puts an item on the plan only if also_place=true.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["set", "cancel", "check_on"]},
            "id": {"type": "string"},
            "text": {"type": "string"},
            "day": _DAY,
            "at": _TIME,
            "also_place": {"type": "boolean", "default": False},
            "minutes": _MIN,
            "item": _ITEM_ID,
            "on": {"type": "boolean"},
        }, required=["op"]),
    },
    {
        "name": "quiet",
        "read_only": False,
        "description": "Hold or resume proactive messages, or mute/unmute check-ins.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["hold", "end", "mute", "unmute"]},
            "item": _ITEM_ID,
            "until": {"type": "string", "description": "HH:MM | YYYY-MM-DDTHH:MM | done:p:id | user_writes"},
        }, required=["op"]),
    },
    {
        "name": "memory",
        "read_only": False,
        "description": "Manage memory notes, profile sections, goal checks, user-approved rules (save_rule only after user's yes), nightly learned digest, or notes for developers.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["remember", "forget", "profile", "goal", "save_rule", "remove_rule", "learned", "dev_note"]},
            "text": {"type": "string"},
            "id": {"type": "string"},
            "section": {"type": "string", "enum": ["habits", "near_goals", "long_goals", "preferences"]},
            "replace": {"type": "boolean", "default": False},
            "state": {"type": "string", "enum": ["current", "done", "dropped"]},
        }, required=["op"]),
    },
    {
        "name": "calendar",
        "read_only": False,
        "description": "Accept/decline a calendar invite or hide/unhide someone else's event for today.",
        "schema": _write_schema({
            "op": {"type": "string", "enum": ["accept", "decline", "hide_today", "unhide"]},
            "event": _ITEM_ID,
            "series": {"type": "boolean"},
        }, required=["op", "event"]),
    },
    {
        "name": "settings",
        "read_only": False,
        "description": "Update explicit user display, notification, calendar, list, epic, people, or ticket settings.",
        "schema": _write_schema({
            "key": {
                "type": "string",
                "enum": [
                    "reply_extras", "sun_notices", "calendar_mode", "effort_unit", "list_settings",
                    "project_part", "epic", "keep_in_touch", "log_contact", "rush_tickets",
                ],
            },
            "value": {"type": "object"},
        }, required=["key", "value"]),
    },
]

CLAUDE_EXTRAS: List[Dict[str, Any]] = [
    {
        "name": "describe_state",
        "read_only": True,
        "description": "List SQLite schema tables (excluding hidden internal tables).",
        "schema": _read_schema({}),
    },
    {
        "name": "query_state",
        "read_only": True,
        "description": "Run one read-only SQL SELECT on state.sqlite (up to 200 rows; ignored notes filtered out).",
        "schema": _read_schema({
            "sql": {"type": "string"},
            "params": {"type": "array", "items": {"type": "string"}},
        }, required=["sql"]),
    },
]

SPECS_BY_NAME: Dict[str, Dict[str, Any]] = {s["name"]: s for s in VERB_SPECS}
READ_ONLY_VERBS = frozenset(s["name"] for s in VERB_SPECS if s["read_only"])


def gemini_declarations() -> List[Dict[str, Any]]:
    """Export VERB_SPECS in the format expected by Thirties inference engines / Frontier."""
    out = []
    for spec in VERB_SPECS:
        schema = copy.deepcopy(spec["schema"])
        props = {}
        for k, v in (schema.get("properties") or {}).items():
            desc = v.get("description") or ""
            if "enum" in v:
                enum_txt = "|".join(str(x) for x in v["enum"])
                desc = f"{enum_txt}. {desc}".strip() if desc else enum_txt
            props[k] = desc or v.get("type", "any")
        out.append({
            "name": spec["name"],
            "description": spec["description"],
            "parameters": props,
            "required": list(schema.get("required") or []),
            "json_schema": schema,
        })
    return out


def render_verb_menu() -> str:
    """Compact text menu of the 21 verbs for prompt inclusion (~4-6k tokens total)."""
    lines = []
    for decl in gemini_declarations():
        req = set(decl["required"])
        sig = ", ".join(p if p in req else f"{p}?" for p in decl["parameters"])
        lines.append(f"- {decl['name']}({sig}): {decl['description']}")
        for p, desc in decl["parameters"].items():
            if p in ("dry_run", "corrects"):
                continue
            lines.append(f"    {p}: {desc}")
    lines.append("Every write verb also accepts dry_run? (preview without writing) and corrects? (u_... undo_id).")
    return "\n".join(lines)


def cli_usage() -> str:
    """Compact usage summary for `bin/thirties-tool`."""
    rows = [f"{s['name']:12s} {'[read]' if s['read_only'] else '[write]'}  {s['description']}" for s in VERB_SPECS]
    rows += [f"{s['name']:12s} [read]   {s['description']}" for s in CLAUDE_EXTRAS]
    return "\n".join(rows)
