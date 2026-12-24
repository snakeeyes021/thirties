"""What Profile → Routines shows and changes: each routine, with steps or without (how often it repeats, its usual
time and whether that's fixed, its parts or its length, whether it's skipped), read and written through the same core
as the assistant's tools (RoutineBook, RoutineTools.set_routine / change / skip_routine), so the page and the
chat can never disagree.

The page (src/views/routines_page.py) only lays these rows out. Everything here is plain data, for the page and
for tests without a display.

Decisions:
- Editing a routine's placement on the page counts as the user's own (placement_source "user", the same as
  set_routine parts): it stays until they change it, and placing it differently one day doesn't overwrite it.
- "Offer the defaults again" lists the defaults (lunch, dinner) that aren't active now, each with an Add;
  it doesn't re-arm the one-time chat offer (the page is where the user is choosing already).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from thirties_core.routines import (DEFAULT_ROUTINES, RoutineTools, _clock_of, _day_of, describe_repeat, is_due,
                                    next_due, note_of, own_id, time_text)
from thirties_core.week import DAYS

# The repeat choices, in the page's order: (key, label). "days" takes a number, "weekdays" a set of days.
REPEAT_KINDS = [("day", "Every day"), ("days", "Every few days"), ("weekdays", "On some weekdays"),
                ("work_days", "On work days"), ("days_off", "On days off"), ("asked", "Only when asked")]
PLACEMENT_SOURCES = {"user": "Set by you", "learned": "Learned from how you last placed it",
                     "history": "Read from your recent plans", "": "No usual time yet: place it once and it's kept"}


def repeat_text(kind: str, n: Any = None, days: Optional[List[str]] = None) -> str:
    """The words set_routine reads (routines.parse_repeat) for a choice on the page."""
    if kind == "days":
        return f"every {max(2, int(n or 2))} days"
    if kind == "weekdays":
        chosen = [d for d in DAYS if d in set(days or [])]
        if not chosen:
            raise ValueError("Pick at least one day.")
        return " and ".join(chosen)
    return {"day": "every day", "work_days": "work days", "days_off": "days off", "asked": "on request"}[kind]


def _skip_state(r, today: date) -> str:
    snoozed, skipped = _day_of(r.snoozed_until), _day_of(r.skipped_on)
    if snoozed and snoozed > today:
        return ("Skipped today" if (snoozed - today).days == 1 else f"Skipped until {snoozed.strftime('%a %b %-d')}")
    if skipped and skipped >= today:
        return f"Skipped this time ({skipped.strftime('%a %b %-d')})"
    return ""


def routine_rows(routines: RoutineTools) -> List[Dict[str, Any]]:
    """Each routine: title, steps (none for one without: ``own``, which has a length instead), repeat (key, n, days,
    words), whether its time is fixed, placement (parts with times and fallbacks, where it came from), skip state, and
    whether it's due today / when next."""
    if routines.db is None:
        return []
    book, today, gen = routines.book(), routines.a._today(), routines.gen
    out = []
    for note in routines.everything():
        r = book.get(note["id"], note["title"])
        done = routines.last_done(note, r)
        parts, source = routines.parts_for(note, r, today)
        rep = r.schedule
        upcoming = next_due(r, today - timedelta(days=1), gen, done)
        out.append({
            "note_id": note["id"], "title": note["title"], "steps": [] if r.own else routines.steps(note),
            "own": r.own, "minutes": r.minutes, "fixed": r.fixed,
            "repeat": {"kind": rep.get("every", "day"), "n": int(rep.get("n", 2) or 2),
                       "days": list(rep.get("days") or []), "text": describe_repeat(rep)},
            "parts": [{"items": list(p["items"]), "time": time_text(p), "fallback": p.get("fallback", "")}
                      for p in parts],
            "placement_source": source, "placement_text": PLACEMENT_SOURCES.get(source, source),
            "skip": _skip_state(r, today),
            "due_today": is_due(r, today, gen, done),
            "next": upcoming.strftime("%a %b %-d") if upcoming else "",
            "last_done": done.strftime("%a %b %-d") if done else "",
        })
    return out


def summary(row: Dict[str, Any]) -> str:
    """One line under a routine's name: how often, when, how long, and whether it's fixed or skipped."""
    often = row["repeat"]["text"]
    bits = [often[:1].upper() + often[1:]]  # the day names keep their capitals
    if row["parts"]:
        bits.append(" and ".join(p["time"] for p in row["parts"]))
    if row["own"]:
        bits.append(length_text(row["minutes"]))
    if row["fixed"]:
        bits.append("fixed")
    if row["skip"]:
        bits.append(row["skip"])
    elif not row["due_today"] and row["next"]:
        bits.append(f"next {row['next']}")
    return " · ".join(bits)


def length_text(minutes: int) -> str:
    """'15 min', '1 hour', '1 h 30 min': how long, as the page shows it."""
    h, m = divmod(int(minutes), 60)
    if not h:
        return f"{m} min"
    return (f"{h} hour" + ("s" if h > 1 else "")) if not m else f"{h} h {m} min"


def default_offers(routines: RoutineTools) -> List[Dict[str, Any]]:
    """The defaults that aren't on now (never added, removed, or declined): offered again on the page."""
    have = {r["title"].strip().lower() for r in routine_rows(routines)}
    return [{"title": t, "time": _clock_of(at), "minutes": m} for t, at, m in DEFAULT_ROUTINES if t.lower() not in have]


# --- changes: all through the tools' own functions ---

def save_repeat(routines: RoutineTools, title: str, kind: str, n: Any = None, days: Optional[List[str]] = None) -> str:
    return routines.set_routine(routine=title, repeat=repeat_text(kind, n, days))


def save_placement(routines: RoutineTools, title: str, parts: List[Dict[str, Any]]) -> str:
    """parts: [{"time": "9:00 AM", "items": [...], "fallback": "..."}]; empty parts are dropped."""
    clean = [{"start": p["time"], "items": [i.strip() for i in p["items"] if i.strip()],
              "fallback": (p.get("fallback") or "").strip()} for p in parts
             if str(p.get("time") or "").strip() and any(i.strip() for i in p.get("items") or [])]
    return routines.set_routine(routine=title, parts=clean)


def resume(routines: RoutineTools, title: str) -> str:
    """Take back a skip: the routine is due again by its schedule."""
    note = routines._note(title)
    book = routines.book()
    r = book.get(note["id"], note["title"])
    r.snoozed_until, r.skipped_on = "", ""
    book.save(r)
    return f"{note['title']} is back on."


def add(routines: RoutineTools, title: str, time: str = "", minutes: int = 30, fixed: bool = False,
        repeat: str = "every day") -> str:
    """A new routine without steps. ``time``: '5:00 PM', 'on waking' or 'after Lunch'."""
    title = title.strip()
    if any(r["title"].strip().lower() == title.lower() for r in routine_rows(routines)):
        raise ValueError(f"{title} is a routine already.")
    return save_own(routines, title, time=time, minutes=minutes, fixed=fixed, repeat=repeat)


def save_own(routines: RoutineTools, title: str, time: Optional[str] = None, minutes: Optional[int] = None,
             fixed: Optional[bool] = None, repeat: Optional[str] = None) -> str:
    """Change one without steps; what isn't given stays."""
    return routines.change(note_of(routines.book().get(own_id(title), title)), repeat=repeat, time=time,
                           duration=f"{int(minutes)} minutes" if minutes else None, fixed=fixed)


def save_fixed(routines: RoutineTools, title: str, fixed: bool) -> str:
    return routines.set_routine(routine=title, fixed=bool(fixed))


def remove(routines: RoutineTools, title: str) -> str:
    return routines.change(note_of(routines.book().get(own_id(title), title)), remove=True)


__all__ = ["REPEAT_KINDS", "PLACEMENT_SOURCES", "repeat_text", "routine_rows", "summary", "default_offers",
           "length_text", "save_repeat", "save_placement", "save_fixed", "resume", "add", "save_own", "remove"]
