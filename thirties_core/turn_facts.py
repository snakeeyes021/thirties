"""The turn's facts, for the model to read before every draft of its reply.

Python used to read the model's reply for what it claimed: word patterns decided whether a sentence said the plan
changed this turn, whether a move it named had happened, and whether a refusal was mentioned. Word patterns
don't carry meaning: a reply that rightly spoke of an earlier message's change got taken for a claim about the
present turn, was returned to the model, and in the end gave way to a canned line that was itself untrue and asked
the user to say it again. Each patch for that added more word matching.

Now Python reads no reply for those claims. Before each draft, the model gets one line of facts instead, built from
this turn's tool results and the plan log (plan_log.py):

    This turn: <each change that went through: the item and its new place or state>; refused: <item: why>;
    nothing else changed. Earlier today: <the day's changes from earlier messages and the Day page>.

or "This turn: no change went through." The model writes its reply from those facts, and its reply stands: nothing
Python writes takes its place.

The line is a check the model reads, sent with each model call of the turn (FrontierBrain._with_turn_facts). It is
never kept in the conversation, never shown, and never fed back in a later turn; a copy of it in a reply is taken
out like any other text meant for the model only (internal_text.py).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

# fixed pieces of the line; internal_text.py uses them to spot the line echoed in a reply
OPENER = "This turn: "
NONE_CHANGED = "no change went through"
NOTHING_ELSE = "nothing else changed"

# the most changes from earlier in the day the line names (the latest ones)
EARLIER_MAX = 8
# a refusal's reason: up to its opening full stop, and at most this many characters
REASON_MAX = 160

_ID_RE = re.compile(r"^[0-9a-f]{8,}$|^cal:|^routine-", re.IGNORECASE)


# --- which call each tool result answers, and which item it was about ---

def turn_calls(messages: Sequence[Dict[str, Any]], turn_start: int) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """(tool result, the call's arguments) for each tool result this turn. A result carries its arguments, or is
    paired with its call in the order the calls were made."""
    out, queue = [], []
    for m in messages[turn_start:]:
        if m.get("role") == "assistant":
            queue = list(m.get("tool_calls") or [])
        elif m.get("role") == "tool":
            call = queue.pop(0) if queue else {}
            args = m.get("arguments") if isinstance(m.get("arguments"), dict) else call.get("arguments")
            out.append((m, args if isinstance(args, dict) else {}))
    return out


def call_title(tools: Any, args: Dict[str, Any]) -> str:
    """Which item a call named, as a title; "" for a raw id that names nothing."""
    ref = next((args.get(k) for k in ("event", "title", "item", "task", "target", "routine") if args.get(k)), "")
    if isinstance(ref, list):
        ref = " ".join(map(str, ref))
    ref = str(ref or "").strip()
    try:
        span = tools.day_plan.get_span(ref) if ref else None
    except Exception:
        span = None
    if span is not None:
        try:
            return tools._title(span)
        except Exception:
            return span.title
    return "" if _ID_RE.match(ref) else ref

# --- end which call ---


# --- the plan log ---

def log_mark(tools: Any) -> int:
    """Id of the newest plan-log entry as the turn begins; entries with a higher id belong to this turn. -1 without
    a log."""
    db = getattr(tools, "_state_db", None)
    if db is None:
        return -1
    from thirties_core import plan_log
    try:
        with db._get_connection() as conn:
            plan_log._ensure(db, conn)
            return int(conn.execute("SELECT COALESCE(MAX(id), 0) AS n FROM plan_changes").fetchone()["n"])
    except Exception:
        return -1


def _rows(tools: Any, after: Optional[int] = None, upto: Optional[int] = None,
          plan_date: Optional[str] = None) -> List[Dict[str, Any]]:
    db = getattr(tools, "_state_db", None)
    if db is None:
        return []
    from thirties_core import plan_log
    sql, params = "SELECT * FROM plan_changes WHERE 1 = 1", []
    if after is not None:
        sql, params = sql + " AND id > ?", params + [after]
    if upto is not None:
        sql, params = sql + " AND id <= ?", params + [upto]
    if plan_date is not None:
        sql, params = sql + " AND plan_date = ?", params + [plan_date]
    import json
    with db._get_connection() as conn:
        plan_log._ensure(db, conn)
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY id", params).fetchall()]
    for r in rows:
        r["before"], r["after"] = json.loads(r["before"] or "{}"), json.loads(r["after"] or "{}")
    return rows


def _net(rows: Sequence[Dict[str, Any]]) -> List[Tuple[str, str, Dict[str, Any], Dict[str, Any]]]:
    """(item id, title, before, after) for each item, comparing the state ahead of its earliest entry with the state
    after its newest one, ordered by each item's newest entry. An item put back as it was (a refusal's roll-back)
    changed nothing."""
    first: Dict[str, Dict[str, Any]] = {}
    last: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        first.setdefault(r["span_id"], r)
        last.pop(r["span_id"], None)
        last[r["span_id"]] = r
    out = []
    for sid, r in last.items():
        before, after = first[sid]["before"], r["after"]
        if before != after:
            out.append((sid, str(after.get("title") or before.get("title") or r.get("title") or ""), before, after))
    return out

# --- end the plan log ---


# --- each change in a few words ---


def _when(iso: Optional[str], tz: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return dt.astimezone(tz) if tz is not None and dt.tzinfo is not None else dt


def _same(dt: datetime, iso: Any) -> bool:
    when = _when(iso, None)
    try:
        return when is not None and when == dt
    except TypeError:  # one with a zone, one without
        return False


def _live(tools: Any, sid: str) -> Any:
    plan = getattr(tools, "day_plan", None)
    try:
        return plan.get_span(sid) if plan is not None else None
    except Exception:
        return None


def _place(tools: Any, sid: str, after: Dict[str, Any], today: Optional[str]) -> str:
    """Where an item is now, as the schedule shows it: "at 2:10 PM" for a time the user or a calendar gave (or an item
    marked to show its clock time, on any day), else
    "in the 6:30 AM block"; "on Friday" before it for another day."""
    from thirties_core.clock import format_clock, thirty_of
    span = _live(tools, sid)
    if span is not None and _same(span.start_dt, after.get("start_dt")):
        from thirties_core.plain_admit import where
        return where(span)
    plan = getattr(tools, "day_plan", None)
    tz = plan.day_start.tzinfo if plan is not None else None
    start = _when(after.get("start_dt"), tz)
    if start is None:
        return ""
    day = "" if today is None or start.date().isoformat() == today else f"on {start:%A}, "
    db = getattr(tools, "_state_db", None)
    kept = db.get_span(sid) if db is not None else None
    if kept is not None and kept.exact_time and _same(kept.start_dt, after.get("start_dt")):
        return f"{day}at {format_clock(start)}"
    return f"{day}in the {format_clock(thirty_of(start))} block"


def _said(tools: Any, sid: str, title: str, before: Dict[str, Any], after: Dict[str, Any],
          today: Optional[str]) -> str:
    """One change in a few words: "Glue the spine moved, now in the 6:30 AM block"."""
    span = _live(tools, sid)
    if span is not None:
        try:
            title = tools._title(span)
        except Exception:
            pass
    if not before:
        place = _place(tools, sid, after, today)
        return f"{title} added" + (f" {place}" if place else "")
    if not after:
        return f"{title} taken off the plan"
    what = []
    if before.get("title") != after.get("title"):
        what.append(f"renamed to {after.get('title')}")
        title = str(before.get("title") or title)
    if before.get("start_dt") != after.get("start_dt"):
        place = _place(tools, sid, after, today)
        what.append(f"moved, now {place}" if place else "moved")
    elif before.get("end_dt") != after.get("end_dt"):
        plan = getattr(tools, "day_plan", None)
        end = _when(after.get("end_dt"), plan.day_start.tzinfo if plan is not None else None)
        if end is not None:
            from thirties_core.clock import format_clock, thirty_ceil
            from thirties_core.shown_times import shown_end
            shown = shown_end(span) if span is not None else thirty_ceil(end)
            what.append(f"now ends at {format_clock(shown)}")
    if before.get("status") != after.get("status"):
        what.append(f"marked {after.get('status')}")  # the plan log's own words (plan_log._change)
    elif (before.get("actual_start"), before.get("actual_end")) != (after.get("actual_start"), after.get("actual_end")):
        what.append("its real times recorded")
    if before.get("tentative") and not after.get("tentative"):
        what.append("confirmed")
    return f"{title} " + ", ".join(what) if what else ""

# --- end each change ---


def _refused(tools: Any, calls: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]]) -> List[Tuple[str, str]]:
    """(the item, why) for each change refused this turn with no later call on the same item that went through. A
    move the user never asked for, refused by the guard, isn't news to them (unasked.py)."""
    from thirties_core.plan_tools import NOT_DONE, READ_ONLY_TOOLS
    from thirties_core.unasked import skip as unasked
    last: Dict[str, Tuple[str, str, str]] = {}
    for m, args in calls:
        name = str(m.get("name") or "")
        if name in READ_ONLY_TOOLS:
            continue
        title = call_title(tools, args)
        key = title.strip().lower() or f"<{name}>"
        last.pop(key, None)
        last[key] = (title, name, str(m.get("content") or ""))
    out = []
    for title, name, result in last.values():
        if not result.startswith(NOT_DONE) or unasked(tools, title, result):
            continue
        why = result[len(NOT_DONE):].lstrip(": ").strip()
        why = re.split(r"(?<=[.!?])\s", why, maxsplit=1)[0].rstrip(" .")
        if len(why) > REASON_MAX:
            why = why[:REASON_MAX].rsplit(" ", 1)[0] + "…"
        out.append((title or name, why))
    return out


def fact_line(tools: Any, messages: Sequence[Dict[str, Any]], turn_start: int, mark: int) -> str:
    """The turn's facts in one line (see the module notes). ``mark``: the plan log's last row when the turn began
    (log_mark); -1 when there's no log, and then the changes are read from the tool results alone."""
    from thirties_core.plan_tools import NOT_DONE, READ_ONLY_TOOLS
    plan = getattr(tools, "day_plan", None)
    today = plan.target_date.isoformat() if plan is not None else None
    calls = turn_calls(messages, turn_start)

    changes: List[str] = []
    logged_tools = set()
    earlier: List[str] = []
    if mark >= 0:
        rows = [r for r in _rows(tools, after=mark) if r.get("tool")]
        logged_tools = {str(r["tool"]).split(" > ")[0] for r in rows}
        changes = [x for x in (_said(tools, sid, t, b, a, today) for sid, t, b, a in _net(rows)) if x]
        if today is not None:
            before = [r for r in _rows(tools, upto=mark, plan_date=today)
                      if r.get("message") or r.get("via") == "Day page"]
            earlier = [x for x in (_said(tools, sid, t, b, a, today) for sid, t, b, a in _net(before)) if x]
            earlier = earlier[-EARLIER_MAX:]
    # a change that went through and isn't on the plan (a list, a goal, a note): said by its call
    for m, args in calls:
        name = str(m.get("name") or "")
        if name in READ_ONLY_TOOLS or name in logged_tools or str(m.get("content") or "").startswith(NOT_DONE):
            continue
        title = call_title(tools, args)
        said = f"{name} went through" + (f" for {title}" if title else "")
        if said not in changes:
            changes.append(said)

    refused = _refused(tools, calls)
    line = OPENER + ("; ".join(changes) if changes else NONE_CHANGED)
    if refused:
        line += "; refused: " + "; ".join(f"{t}: {why}" for t, why in refused)
    if changes:
        line += f"; {NOTHING_ELSE}"
    line += "."
    if earlier:
        line += " Earlier today: " + "; ".join(earlier) + "."
    return line


__all__ = ["EARLIER_MAX", "NONE_CHANGED", "NOTHING_ELSE", "OPENER", "call_title", "fact_line", "log_mark",
           "turn_calls"]
