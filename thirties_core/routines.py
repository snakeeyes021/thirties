"""Routines: the parts of the day that set themselves up (0.2 item 8, B3).

The user's most repeated friction (R1, R2, 12+ days): having to ask, again and again, for routines to be
put on the schedule at all.
Each morning the day's due routines are handed to the assistant as facts, or, with no model to reach, go on the plan
where they usually go; nobody has to remember them, and the user is never asked.

**A routine is anything that repeats.** There's one kind (``Routine``), with three settings of its own:

  - **how often** (``repeat``): every day, every N days, some weekdays (work days, days off), or only when asked.
    Every N days counts from the last time it was actually done, not from a fixed date;
  - **when, and how fixed that is** (``parts``, ``fixed``): a usual clock time, on waking, or right after something
    else ("after Lunch"). A fixed one keeps its exact time; a flexible one can move. A usual time is learned from how
    the user places it (the last put_routine), unless they confirmed one ("that's how it always goes"), which then
    stays until they change it. Before any of that, it's read from the last two weeks of plans;
  - **its steps, if it has any.** Steps live in a note with the "routine" role (a template: it's never written to),
    and the routine's id is that note's. Its parts say which steps go together in one thirty, and each part can have
    a fallback the user gave ("after work"): the model's call, for a morning with no room, or the user's. Steps that
    aren't in the note (Brush teeth) may be part of it; they're planned with it, never written into the note.
    A routine **without steps** (lunch, feeding the fish) needs no note: it's its own one step, for ``minutes``. Its
    id is made from its title (``own_id``), and code that goes through routines sees it as a note with no lines
    (``note_of``), so everything here works the same way for both.

Any of them can be **skipped**, like a subscription: skip for today (back tomorrow), skip this time (a full cycle
later), or skip until a day. Lunch and dinner are offered once as defaults (DEFAULT_ROUTINES).

These are Thirties' own facts about the user's items (B3: "they live in Thirties' item facts, not in the notes"),
synced between devices like the list roles. Work and Sleep are never moved for them: they sit alongside.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from thirties_core.clock import (ClockError, format_clock, format_duration, parse_clock, parse_day,
                                 first_fitting_thirty, parse_duration_minutes, resolve_clock, thirty_ceil, thirty_of)
from thirties_core.day_edges import MORNING_FROM, day_of
from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.scheduler import StateDatabase, utc_now_iso
from thirties_core.step_times import clean_title, has_leading_time, key as step_key, split_leading_time
from thirties_core.week import DAYS, describe_days, parse_days, weekday_key, work_days

if TYPE_CHECKING:
    from thirties_core.assistant_tools import AssistantTools
    from thirties_core.models import DayPlan

logger = logging.getLogger(__name__)

# Offered once, as defaults (B3: daily things that aren't on any list). Dinner takes
# an hour (R6, 10-19: half an hour was too short for dinner).
DEFAULT_ROUTINES = (("Lunch", "12:00", 30), ("Dinner", "18:00", 60))
# How far back the plans are read for a routine that has no placement yet.
HISTORY_DAYS = 14
# Routines whose title says they're occasional are on request by default (B3: a trip checklist happens only on
# request); every other routine is daily until the user says otherwise.
ON_REQUEST_RE = re.compile(r"\b(pack(ing)?|travel|trip|vacation|moving|guests?|party)\b", re.IGNORECASE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS routine_plans (
    note_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    repeat TEXT NOT NULL DEFAULT '',
    parts TEXT NOT NULL DEFAULT '[]',
    placement_source TEXT NOT NULL DEFAULT '',
    last_done TEXT NOT NULL DEFAULT '',
    skipped_on TEXT NOT NULL DEFAULT '',
    snoozed_until TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    minutes INTEGER NOT NULL DEFAULT 30,
    fixed INTEGER NOT NULL DEFAULT 0,
    removed INTEGER NOT NULL DEFAULT 0
);
"""
# Columns added since (an older database lacks them): how long one without steps takes, whether it keeps its exact
# time, and whether it was stopped.
_NEWER = (("minutes", "INTEGER NOT NULL DEFAULT 30"), ("fixed", "INTEGER NOT NULL DEFAULT 0"),
          ("removed", "INTEGER NOT NULL DEFAULT 0"))
_COLUMNS = {"note_id": "", "title": "", "repeat": "", "parts": "[]", "placement_source": "", "last_done": "",
            "skipped_on": "", "snoozed_until": "", "updated_at": "", "minutes": 30, "fixed": 0, "removed": 0}
# The time of change of a stored one that has none: any real change since wins over it.
_NO_TIME = "1970-01-01T00:00:00+00:00"

# --- routines without steps ---

OWN_PREFIX = "own:"  # the id of a routine with no note: this and its title


def own_id(title: str) -> str:
    return OWN_PREFIX + str(title).strip().lower()


def _missing_columns(conn) -> List[Tuple[str, str]]:
    have = {r[1] for r in conn.execute("PRAGMA table_info(routine_plans)").fetchall()}
    return [(name, kind) for name, kind in _NEWER if have and name not in have]


def _keep_a_copy(db_path) -> None:
    """A copy of the database from before its routines are changed over, made once, beside it. Written to a temporary
    file first, so the copy is either whole or not there."""
    if str(db_path) == ":memory:":
        return
    target = f"{db_path}.pre-t9.bak"
    if os.path.exists(target):
        return
    handle, part = tempfile.mkstemp(prefix=os.path.basename(target) + ".", dir=os.path.dirname(target) or ".")
    os.close(handle)
    try:
        with closing(sqlite3.connect(db_path, timeout=5.0)) as source, closing(sqlite3.connect(part)) as copy:
            source.backup(copy)
        os.replace(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)


def _anchor_days(text: Any) -> List[str]:
    """The weekdays a stored daily anchor names; none (every day) when it can't be read or names all seven."""
    try:
        days = json.loads(text or "[]")
    except (TypeError, ValueError):
        logger.warning("Could not read a daily anchor's days; taking it as every day.")
        return []
    days = [d for d in days if d in DAYS] if isinstance(days, list) else []
    return [] if set(days) == set(DAYS) else days


def is_own(note: Dict[str, Any]) -> bool:
    """A routine without steps, seen as a note (note_of)."""
    return str(note.get("id") or "").startswith(OWN_PREFIX)


# --- repeat schedules ---

_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
            "ten": 10, "eleven": 11, "twelve": 12, "fourteen": 14, "twenty": 20, "thirty": 30}


def parse_repeat(text: Any, gen=None) -> Dict[str, Any]:
    """'every day', 'every other day', 'every 12 days', 'weekly', 'weekdays', 'work days', 'days off', 'Mon and
    Thu', 'on request' -> a schedule."""
    raw = re.sub(r"\s+", " ", str(text or "").strip().lower().rstrip("."))
    if raw in ("", "daily", "every day", "everyday", "each day", "every morning", "every evening", "every night"):
        return {"every": "day"}
    if re.search(r"\b(on request|request|when (i )?asks?|when asked|only when asked|as needed|when needed|on demand|"
                 r"never|manual(ly)?|ad hoc)\b", raw):
        return {"every": "asked"}
    if re.fullmatch(r"every (other|second) day|every 2(nd)? days?|alternate days", raw):
        return {"every": "days", "n": 2}
    if re.fullmatch(r"(weekly|every week|once a week)", raw):
        return {"every": "days", "n": 7}
    if re.fullmatch(r"(every other week|biweekly|fortnightly|every 2 weeks|every two weeks)", raw):
        return {"every": "days", "n": 14}
    m = re.fullmatch(r"(?:every|each|once every) (\d+|[a-z]+) (days?|weeks?)", raw)
    if m and (m.group(1).isdigit() or m.group(1) in _NUMBERS):
        n = int(m.group(1)) if m.group(1).isdigit() else _NUMBERS[m.group(1)]
        n *= 7 if m.group(2).startswith("week") else 1
        return {"every": "day"} if n <= 1 else {"every": "days", "n": n}
    if re.fullmatch(r"(on )?(my )?(work ?days?|working days|days i work)", raw):
        return {"every": "work_days"}
    if re.fullmatch(r"(on )?(my )?(days? off|off days?|non-?work(ing)? days|free days)", raw):
        return {"every": "days_off"}
    try:
        days = parse_days(re.sub(r"^(on|every) ", "", raw), gen)
    except ValueError:
        raise ValueError(f"Could not read how often '{text}' repeats. Say e.g. 'every day', 'every other day', "
                         "'every 12 days', 'weekdays', 'work days', 'days off', 'Mon and Thu' or 'on request'.")
    return {"every": "day"} if len(days) == 7 else {"every": "weekdays", "days": days}


def describe_repeat(rep: Dict[str, Any]) -> str:
    every = rep.get("every", "day")
    if every == "days":
        n = int(rep.get("n", 1))
        return "every other day" if n == 2 else ("every week" if n == 7 else f"every {n} days")
    return {"day": "every day", "asked": "only when asked", "work_days": "on work days",
            "days_off": "on days off"}.get(every) or f"on {describe_days(rep.get('days') or [])}"


def repeat_days(rep: Dict[str, Any], gen) -> List[str]:
    every = rep.get("every", "day")
    if every == "work_days":
        return work_days(gen)
    if every == "days_off":
        return [d for d in DAYS if d not in work_days(gen)]
    if every == "weekdays":
        return list(rep.get("days") or [])
    return list(DAYS)


def repeat_on(days: Any, gen=None) -> Dict[str, Any]:
    """A schedule from days as words ('work days', 'Sat and Sun') or as a list of weekdays."""
    if isinstance(days, str):
        return parse_repeat(days, gen)
    found = parse_days(days, gen)
    return {"every": "day"} if len(found) == 7 else {"every": "weekdays", "days": found}


def _day_of(text: str) -> Optional[date]:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


@dataclass
class Routine:
    """Anything that repeats, with steps (note_id is its note) or without (note_id is own_id(title))."""
    note_id: str
    title: str = ""
    repeat: Dict[str, Any] = field(default_factory=dict)  # empty: the default (daily, or on request by its title)
    parts: List[Dict[str, Any]] = field(default_factory=list)  # [{"items": [...], "at": "HH:MM", "fallback": ""}]
    # and "after": the name of what a part follows, if it does; "at" is then where it goes on a day without that
    placement_source: str = ""  # "" (none yet), "learned" (the last put_routine) or "user" (confirmed)
    last_done: str = ""         # said by the user; task history adds what was ticked since
    skipped_on: str = ""        # "skip this time": the next one counts from here
    snoozed_until: str = ""     # "skip today" / "skip until a day": not due before this day
    updated_at: str = ""
    minutes: int = 30           # how long one without steps takes (a part of steps is always one thirty)
    fixed: bool = False         # keeps its exact time (the fish food at 5, which must not move, 10-27)
    removed: bool = False       # one without steps the user stopped

    @property
    def own(self) -> bool:
        return self.note_id.startswith(OWN_PREFIX)

    @property
    def key(self) -> str:
        return self.title.strip().lower()

    @property
    def at(self) -> str:
        """When its first part usually goes ("HH:MM" or "wake"), or ''."""
        return str(self.parts[0].get("at") or "") if self.parts else ""

    @property
    def schedule(self) -> Dict[str, Any]:
        if self.repeat:
            return self.repeat
        return {"every": "asked"} if ON_REQUEST_RE.search(self.title or "") else {"every": "day"}


def is_due(r: Routine, day: date, gen, last_done: Optional[date]) -> bool:
    """Whether a routine happens on a day, counting from the last time it was really done (or skipped this time)."""
    if r.removed:
        return False
    snoozed = _day_of(r.snoozed_until)
    if snoozed and day < snoozed:
        return False
    skipped = _day_of(r.skipped_on)
    if skipped == day:
        return False
    rep = r.schedule
    every = rep.get("every", "day")
    if every == "asked":
        return False
    if every in ("weekdays", "work_days", "days_off"):
        return weekday_key(day) in repeat_days(rep, gen)
    if every == "days":
        if last_done == day:
            return True
        since = max([d for d in (last_done, skipped) if d and d < day], default=None)
        return since is None or (day - since).days >= max(1, int(rep.get("n", 1)))
    return True


def next_due(r: Routine, after: date, gen, last_done: Optional[date], horizon: int = 400) -> Optional[date]:
    for k in range(1, horizon):
        d = after + timedelta(days=k)
        if is_due(r, d, gen, last_done):
            return d
    return None


def own_routine(title: str, at: str = "", minutes: int = 30, fixed: bool = False,
                repeat: Optional[Dict[str, Any]] = None, after: str = "") -> Routine:
    """A routine without steps."""
    title = str(title).strip()
    return Routine(own_id(title), title, repeat or {"every": "day"}, [part_of([title], at, after=after)] if at else [],
                   "user" if at else "", minutes=minutes, fixed=fixed)


def note_of(r: Routine) -> Dict[str, Any]:
    """A routine without steps as the code that goes through routine notes sees it: a note with no lines."""
    return {"id": r.note_id, "title": r.title, "body": ""}


def part_of(items: List[str], at: str, fallback: str = "", after: str = "") -> Dict[str, Any]:
    out = {"items": list(items), "at": at, "fallback": fallback}
    if after:
        out["after"] = after
    return out


class RoutineBook:
    """Every routine's schedule, usual time and skips. Synced, last write wins."""

    def __init__(self, db: StateDatabase) -> None:
        self.db = db
        with db._get_connection() as conn:
            conn.executescript(_SCHEMA)
            if not _missing_columns(conn):
                return
        with db._get_connection() as conn:
            # The app and the bridge can open an older database at once: take the write lock, then look again. The
            # copy is made while holding it, so it's never of a half-changed database.
            conn.execute("BEGIN IMMEDIATE")
            missing = _missing_columns(conn)
            if missing:
                _keep_a_copy(db.db_path)
            for name, kind in missing:
                conn.execute(f"ALTER TABLE routine_plans ADD COLUMN {name} {kind}")

    @staticmethod
    def _routine(row: Any, title: str = "") -> Routine:
        return Routine(row["note_id"], title or row["title"], json.loads(row["repeat"] or "{}"),
                       json.loads(row["parts"] or "[]"), row["placement_source"], row["last_done"], row["skipped_on"],
                       row["snoozed_until"], row["updated_at"], int(row["minutes"] or 30), bool(row["fixed"]),
                       bool(row["removed"]))

    def get(self, note_id: str, title: str = "") -> Routine:
        with self.db._get_connection() as conn:
            row = conn.execute("SELECT * FROM routine_plans WHERE note_id = ?", (note_id,)).fetchone()
        return self._routine(row, title) if row else Routine(note_id, title)

    def all(self) -> List[Routine]:
        """Every routine something is stored for (one with steps and no settings yet isn't here), stopped ones left
        out."""
        with self.db._get_connection() as conn:
            rows = conn.execute("SELECT * FROM routine_plans WHERE removed = 0").fetchall()
        return [self._routine(r) for r in rows]

    def own(self, include_removed: bool = False) -> List[Routine]:
        """The routines without steps, in the order of the day."""
        with self.db._get_connection() as conn:
            rows = conn.execute("SELECT * FROM routine_plans WHERE substr(note_id, 1, ?) = ?",
                                (len(OWN_PREFIX), OWN_PREFIX)).fetchall()
        out = [r for r in map(self._routine, rows) if include_removed or not r.removed]
        return sorted(out, key=lambda r: ("" if r.at.startswith("wake") else r.at or "~", r.key))

    def own_time_titles(self) -> set:
        """Titles that have their own time by themselves, lowercased: every routine without steps, and the steps of
        a fixed one."""
        out: set = set()
        for r in self.all():
            if r.own:
                out.add(r.key)
            elif r.fixed:
                out |= {step_key(i) for p in r.parts for i in p["items"]}
        return out

    def save(self, r: Routine) -> None:
        r.updated_at = utc_now_iso()
        self._write({"note_id": r.note_id, "title": r.title, "repeat": json.dumps(r.repeat),
                     "parts": json.dumps(r.parts), "placement_source": r.placement_source, "last_done": r.last_done,
                     "skipped_on": r.skipped_on, "snoozed_until": r.snoozed_until, "updated_at": r.updated_at,
                     "minutes": int(r.minutes), "fixed": int(r.fixed), "removed": int(r.removed)})

    def _write(self, row: Dict[str, Any]) -> None:
        with self.db._get_connection() as conn:
            conn.execute(f"INSERT OR REPLACE INTO routine_plans ({', '.join(_COLUMNS)}) "
                         f"VALUES ({', '.join('?' * len(_COLUMNS))})", [row[c] for c in _COLUMNS])

    # --- sync ---

    def all_records(self) -> List[Dict[str, Any]]:
        """Every routine, for the other devices. One that still runs a version with separate "daily anchors" reads
        what it can: a routine without steps goes out in that shape (kind "anchor", with everything newer beside it)
        when it repeats every day or on set weekdays. Any other goes out as a routine, with a stopped anchor of the
        same name, so that device doesn't keep putting it on every day."""
        with self.db._get_connection() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM routine_plans").fetchall()]
        out, anchors = [], []
        for row in rows:
            r = self._routine(row)
            if not r.own:
                out.append(dict(row, kind="routine"))
                continue
            old = {"kind": "anchor", "key": r.note_id[len(OWN_PREFIX):], "title": r.title, "at": r.at,
                   "minutes": r.minutes, "fixed": int(r.fixed), "days": json.dumps(r.repeat.get("days") or []),
                   "removed": int(r.removed), "updated_at": r.updated_at}
            clock = re.fullmatch(r"\d{2}:\d{2}", r.at) and r.schedule.get("every") in ("day", "weekdays")
            if clock or r.removed:
                anchors.append({**row, **old})
            else:
                out.append(dict(row, kind="routine"))
                anchors.append({**old, "removed": 1})
        return out + anchors  # the routines first: on an equal time the first one read is kept

    def merge_record(self, record: Dict[str, Any]) -> bool:
        """Another device's record (or a stored one from before routines and daily anchors were one kind). What an
        older version doesn't know about stays as it is here."""
        rec = dict(record)
        if rec.get("kind") == "anchor":
            rec["note_id"] = OWN_PREFIX + rec["key"]
            rec["updated_at"] = rec.get("updated_at") or _NO_TIME
            if "minutes" in rec:
                rec["minutes"] = int(rec["minutes"] or 30)
            if "repeat" not in rec:
                days = _anchor_days(rec.get("days"))
                rec["repeat"] = json.dumps({"every": "weekdays", "days": days} if days else {"every": "day"})
            if "parts" not in rec:
                rec["parts"] = json.dumps([part_of([rec["title"]], rec["at"])] if rec.get("at") else [])
                rec["placement_source"] = "user"
        with self.db._get_connection() as conn:
            row = conn.execute("SELECT * FROM routine_plans WHERE note_id = ?", (rec["note_id"],)).fetchone()
        if row and row["updated_at"] >= rec["updated_at"]:
            # An older version sends a routine back without how long it takes or whether it's fixed. The stopped
            # anchor of the same change (all_records) still has both.
            stand_in = (record.get("kind") == "anchor" and rec.get("removed") and not row["removed"]
                        and row["updated_at"] == rec["updated_at"])
            kept = {c: rec[c] for c in ("minutes", "fixed") if stand_in and c in rec and rec[c] != row[c]}
            if not kept:
                return False
            self._write({**dict(row), **kept})
            return True
        known = {**_COLUMNS, **(dict(row) if row else {})}
        self._write({c: rec.get(c, known[c]) for c in _COLUMNS})
        return True


def bring_in_anchors(db: StateDatabase) -> int:
    """Daily anchors stored before they and routines were one kind become routines without steps. Read from their old
    table each time the database is opened, never written to it: one that's already here, or changed since, stays as
    it is (last write wins). Returns how many came in."""
    with db._get_connection() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'daily_anchors'").fetchone():
            return 0
        rows = [dict(r) for r in conn.execute("SELECT * FROM daily_anchors").fetchall()]
    book = RoutineBook(db)
    return sum(book.merge_record(dict(r, kind="anchor")) for r in rows)


def last_done_on(db: StateDatabase, note: Dict[str, Any], r: Routine, gen) -> Optional[date]:
    """The last day a routine was really done: what the user said, or the latest tick of any of its steps; for one
    without steps, the last time it was marked done on a plan."""
    from thirties_core.item_ids import line_id
    days = [_day_of(r.last_done)]
    if r.own:
        with db._get_connection() as conn:
            rows = conn.execute("SELECT json_extract(data, '$.title') AS title, data FROM spans WHERE deleted = 0 "
                                "AND json_extract(data, '$.status') = ? ORDER BY start_utc DESC",
                                (SpanStatus.DONE.value,))
            for row in rows:
                if step_key(row["title"] or "") == step_key(r.title):
                    span = EventSpan.from_dict(json.loads(row["data"]))
                    days.append(day_of(db, gen, span) if gen is not None else span.start_dt.date())
                    break
    else:
        for step in RoutineTools.raw_steps(note):
            rec = db.get_task_history(line_id(db, note["id"], step))
            days.append(_day_of(rec.completed_date) if rec and rec.completed_date else None)
    return max((d for d in days if d), default=None)


STEP_MINUTES = 5   # a routine step's length when nothing says otherwise (a quick step: feed the fish, make the bed)


def natural_parts(note: Dict[str, Any], minutes_of=None) -> List[List[str]]:
    """A routine's steps in the parts it naturally falls into, each about a thirty, in the note's order: the note's
    own groups (steps separated by a blank line or a heading) if it has them, else the steps by their usual lengths
    (``minutes_of``, else STEP_MINUTES each) split evenly over as many thirties as they need. A routine that fits
    one thirty is one part; one opaque item with no steps never happens (it has its steps, always)."""
    import math
    from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX
    groups: List[List[str]] = [[]]
    for line in (note.get("body") or "").splitlines():
        m = CHECKBOX_REGEX.match(line) or DONE_CHECKBOX_REGEX.match(line)
        if m:
            groups[-1].append(m.group(2).strip())
        elif (not line.strip() or line.lstrip().startswith("#")) and groups[-1]:
            groups.append([])  # a blank line or a heading ends a group
    groups = [g for g in groups if g]

    def length(step: str) -> int:
        n = minutes_of(step) if minutes_of else 0
        return n or STEP_MINUTES

    def split(steps: List[str]) -> List[List[str]]:
        total = sum(length(s) for s in steps)
        n = max(1, math.ceil(total / 30))
        if n == 1:
            return [steps]
        out, part, done = [], [], 0
        for s in steps:  # cut where the running length passes each even share
            part.append(s)
            done += length(s)
            if done >= total * (len(out) + 1) / n and len(out) < n - 1:
                out.append(part)
                part = []
        return out + ([part] if part else [])
    if len(groups) > 1:
        return [p for g in groups for p in split(g)]
    return split(groups[0]) if groups else []


def step_minutes(lasting=None, history=()) -> Callable[[str], int]:
    """How long each step of a routine takes the user, for packing its parts (natural_parts): the length the user
    stated for it (item_facts), else how long it really took them (stats.typical_minutes: done steps with times
    they gave, to the minute), else 0 (natural_parts then uses STEP_MINUTES). Steps the user really finishes
    quickly share a thirty; ones that run long get one of their own."""
    from thirties_core.stats import typical_minutes
    spans = list(history or [])

    def minutes_of(step: str) -> int:
        stated = lasting.for_item(step).minutes if lasting is not None else 0
        return stated or (typical_minutes(spans, step, unit=1) if spans else None) or 0
    return minutes_of


def _hhmm(dt: datetime) -> str:
    return dt.strftime("%H:%M")


WAKE_RE = re.compile(r"^\s*(?:on |when (?:i |they )?|right )?(?:wak(?:e|ing)(?: up)?|get(?:ting)? up)\s*$", re.I)
NEXT_RE = re.compile(r"^\s*(?:right |straight )?after (?:that|the (?:first|previous|last) (?:part|one|chunk|thirty))"
                     r"\s*$|^\s*then\s*$", re.I)


def _clock_of(hhmm: str) -> str:
    """A stored 'HH:MM' (24-hour) as the user reads it: '3:00 PM'; 'wake' / 'wake+N' as said."""
    if hhmm.startswith("wake"):
        n = int(hhmm[5:] or 0) if "+" in hhmm else 0
        return "on waking" if n == 0 else ("right after the part before" if n == 1 else f"{n} thirties after waking")
    return format_clock(datetime.strptime(hhmm, "%H:%M"))


def _next_after(at: str) -> str:
    if at.startswith("wake"):
        return f"wake+{(int(at[5:]) if '+' in at else 0) + 1}"
    return (datetime.strptime(at, "%H:%M") + timedelta(minutes=30)).strftime("%H:%M")


def _at(hhmm: str, day_start: datetime) -> datetime:
    """A stored 'HH:MM' on the diurnal day that starts at day_start."""
    return resolve_clock(_clock_of(hhmm), day_start)


AFTER_RE = re.compile(r"^\s*(?:right |straight )?after\s+(\S.*?)\s*$", re.I)


def clock_start(db: Optional[StateDatabase], plan: "DayPlan", at: str) -> Optional[datetime]:
    """When a stored "HH:MM", or "wake" / "wake+N", falls on this day."""
    at = str(at or "")
    if at.startswith("wake"):
        from thirties_core.day_times import wake_time
        history = (db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_start) if db is not None else [])
        woke = wake_time(plan, history) or plan.day_start
        return thirty_ceil(woke) + timedelta(minutes=30 * (int(at[5:]) if "+" in at else 0))
    try:
        return _at(at, plan.reaches_from)
    except Exception:
        return None


def end_of(book: RoutineBook, plan: "DayPlan", name: str) -> Tuple[str, Optional[datetime]]:
    """What a part follows, by its own name, and when that ends on this day: where it is on the plan, else at its
    usual time if it's a routine. None when it's neither."""
    want = step_key(name)
    r = next((x for x in book.all() if step_key(x.title) == want), None)
    names = {want} | ({step_key(i) for p in r.parts for i in p["items"]} if r else set())
    there = [s for s in plan.spans if step_key(s.title) in names and s.status != SpanStatus.SKIPPED]
    if there:
        last = max(there, key=lambda s: s.end_dt)
        return (r.title if r else last.title), last.end_dt
    if r is None or not r.parts:
        return (r.title if r else str(name).strip()), None
    start = clock_start(book.db, plan, r.parts[-1].get("at", ""))
    return r.title, start + timedelta(minutes=r.minutes if r.own else 30) if start else None


def follow(book: RoutineBook, plan: "DayPlan", name: str, at: str = "") -> Tuple[str, str]:
    """"after Lunch" as it's stored: the name of what it follows, and the clock time for a day without that (``at``
    if one was given, else the thirty after it ends on ``plan``). ValueError when neither is known."""
    found, end = end_of(book, plan, name)
    if at:
        return found, at
    if end is None:
        raise ValueError(f"When is {found} usually over? It isn't a routine with a time, or on today's plan: give a "
                         "usual clock time too.")
    return found, _hhmm(thirty_ceil(end))


def part_start(book: RoutineBook, plan: "DayPlan", part: Dict[str, Any]) -> Optional[datetime]:
    """When a part goes on this day: right after what it follows, else its own usual time."""
    if part.get("after"):
        end = end_of(book, plan, part["after"])[1]
        if end is not None:
            return thirty_ceil(end)
    return clock_start(book.db, plan, part.get("at", ""))


def time_text(part: Dict[str, Any]) -> str:
    """A part's usual time as it was said: '3:00 PM', 'on waking', 'after Lunch'."""
    return f"after {part['after']}" if part.get("after") else _clock_of(part["at"])


FALLBACK_CLOCK_RE = re.compile(r"\b(\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)|noon)\b", re.I)
AFTER_WORK_RE = re.compile(r"\bafter work\b", re.I)


def fallback_start(text: str, plan: "DayPlan") -> Optional[datetime]:
    """Where a part goes when its own spot won't do, read from the fallback the user gave (set_routine): a clock
    time in it ('3 PM when the day is crunched') or 'after work' (today's Work end). None when it names neither,
    or it's 'after work' on a day with no Work."""
    if not text:
        return None
    m = FALLBACK_CLOCK_RE.search(text)
    if m:
        try:
            return resolve_clock(m.group(1).replace(".", ""), plan.reaches_from)
        except ClockError:
            return None
    if AFTER_WORK_RE.search(text):
        work = [sp for sp in plan.as_happened().spans if sp.category == SpanCategory.WORK and sp.status != SpanStatus.SKIPPED]
        return thirty_ceil(max(sp.end_dt for sp in work)) if work else None
    return None


def _as_list(value: Any) -> List[Any]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return [value]
    return value if isinstance(value, list) else [value]


def _true(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


ROUTINE_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "set_routine",
        "description": "Anything that repeats is a routine: lunch, feeding a pet, a walk every other day, or a "
                       "morning routine with steps. Record or change one when the user says how it goes: how often it "
                       "repeats, its usual time (a clock time, or right after something else), whether that time is "
                       "fixed, how long it takes. A name that isn't a routine yet makes a new one without steps; only "
                       "one with steps needs a note, marked as a routine. Routines go on the plan by themselves on "
                       "the days they're due.",
        "parameters": {"routine": "Which routine: its name, or what a new one is, in the user's words.",
                       "repeat": "'every day', 'every other day', 'every 12 days', 'weekly', 'weekdays', 'work days', "
                                 "'days off', 'Mon and Thu' or 'on request'.",
                       "time": "Its usual clock time, e.g. '5:00 PM'.",
                       "after": "Instead of a clock time: what it comes right after, e.g. 'Lunch'.",
                       "duration": "How long one without steps takes (default 30 minutes).",
                       "fixed": "true if it keeps its exact time and never slides (the fish food at 5).",
                       "last_done": "When it was last done, if the user says (e.g. 'Oct 20', 'yesterday').",
                       "parts": "With steps: its usual placement, as a list of {start, items} like put_routine's.",
                       "confirm": "true when the user says the way it's on the plan today is how it always goes.",
                       "fallback": "Where a part goes when the user says its morning has no room, in their words "
                                   "(e.g. 'straight after work'); one for every part, or a list with one per part.",
                       "remove": "true to stop one without steps."},
        "required": ["routine"],
    },
    {
        "name": "skip_routine",
        "description": "Skip a routine, the way the user picks: 'today' (it comes back tomorrow), 'this_time' (the "
                       "next one is a full cycle later) or 'until' a day. If they didn't say which, call it without "
                       "how: it returns the three choices with their dates, to ask in one short question.",
        "parameters": {"routine": "Which routine.", "how": "'today', 'this_time' or 'until'.",
                       "until": "With 'until': the day it comes back, e.g. 'Monday' or 'Nov 3'.",
                       "day": "The day being skipped, if not today."},
        "required": ["routine"],
    },
    {
        "name": "set_anchor",
        "description": "The same as set_routine for one without steps that happens every day or on some weekdays, "
                       "like lunch or dinner; decline=true when the user doesn't want the offered ones.",
        "parameters": {"title": "What it is, in the user's words (e.g. 'Fish food').",
                       "time": "Its usual clock time, e.g. '5:00 PM'.",
                       "duration": "How long it takes (default 30 minutes).",
                       "fixed": "true if it keeps its exact time and never slides (the fish food at 5).",
                       "days": "Which days, if not every day ('weekdays', 'work days', 'Sat and Sun').",
                       "remove": "true to stop it.", "decline": "true: the user doesn't want the offered ones."},
        "required": [],
    },
    {
        "name": "set_week",
        "description": "Record the user's usual work hours or sleep, for some weekdays or all of them (\"I work 7–3 "
                       "on weekdays, off weekends\", \"I sleep in until 9 on Saturdays\"). Work and Sleep on the plan "
                       "follow it from today on, except where they were changed by hand.",
        "parameters": {"days": "Which days: 'weekdays', 'weekends', 'every day', 'Mon-Thu', 'Friday'.",
                       "work_start": "Clock time work starts.", "work_end": "Clock time work ends.",
                       "no_work": "true if those are days off.",
                       "bedtime": "Clock time they go to bed on those days.",
                       "wake": "Clock time they get up on those days."},
        "required": ["days"],
    },
]


class RoutineTools:
    """The routine tools, and the morning set-up, on top of an AssistantTools."""

    def __init__(self, assistant: "AssistantTools") -> None:
        self.a = assistant
        self.placing = False  # the morning set-up is placing: put_routine doesn't learn from it
        self._titles_cleaned: set = set()  # the days whose stored step titles were cleaned (clean_stored_titles)

    # --- helpers ---

    @property
    def pt(self):
        return self.a.pt

    @property
    def db(self) -> Optional[StateDatabase]:
        return self.a._db

    @property
    def gen(self):
        return self.pt.scheduler.config.general if self.pt.scheduler else None

    def book(self) -> Optional[RoutineBook]:
        return RoutineBook(self.db) if self.db is not None else None

    def everything(self) -> List[Dict[str, Any]]:
        """Every routine: the notes of the ones with steps, then the ones without, each as a note with no lines."""
        return list(self.a._routines()) + ([note_of(r) for r in self.book().own()] if self.db is not None else [])

    def _verb_context(self):
        from thirties_core.verbs.envelope import VerbContext
        return VerbContext(scheduler=self.pt.scheduler, joplin_engine=getattr(self.pt.services, "joplin", None),
                           writer_factory=getattr(self.a, "_writer", None), origin="app",
                           plan_tools=self.pt, assistant_tools=self.a, services=self.pt.services)

    def _note(self, name: str) -> Dict[str, Any]:
        from thirties_core.assistant_tools import ToolError, _same_words, _stem, _words
        routines = self.everything()
        found = [n for n in routines if _same_words(n["title"], name)][:1]
        if not found:
            want = {_stem(w) for w in _words(name)} - {"routine"}
            found = [n for n in routines if want and want <= {_stem(w) for w in _words(n["title"])}] or \
                [n for n in routines if want & {_stem(w) for w in _words(n["title"])}]
        if len(found) != 1:
            names = ", ".join(n["title"] for n in routines) or "none yet (mark a note as a routine in Profile → Lists)"
            raise ToolError(f"Which routine? Routines: {names}.")
        return found[0]

    def _note_to_set(self, name: str) -> Dict[str, Any]:
        """The routine a call that says how often or when one goes means: the one of that name, the only one whose
        name holds every word given, else a new one without steps."""
        from thirties_core.assistant_tools import ToolError, _same_words, _stem, _words
        if not str(name or "").strip():
            raise ToolError("Say which routine, or what a new one is.")
        routines = self.everything()
        want = {_stem(w) for w in _words(name)} - {"routine"}
        for found in ([n for n in routines if _same_words(n["title"], name)][:1],
                      [n for n in routines if want and want <= {_stem(w) for w in _words(n["title"])}]):
            if len(found) == 1:
                return found[0]
        return note_of(own_routine(name))

    @staticmethod
    def steps(note: Dict[str, Any]) -> List[str]:
        """The routine's steps by name, in the note's order: a clock time the note gives at the start of a step
        ("6:15 Water the plants") is its time, not its name (step_times.py). One without steps is its own one."""
        if is_own(note):
            return [note["title"].strip()]
        return list(dict.fromkeys(clean_title(raw) for raw in RoutineTools.raw_steps(note)))

    @staticmethod
    def raw_steps(note: Dict[str, Any]) -> List[str]:
        """The steps worded exactly as in the note: what their ids are read by."""
        from thirties_core.today import note_items
        return [text for text, _ in note_items(note)]

    @staticmethod
    def raw_of(note: Dict[str, Any]) -> Dict[str, str]:
        """Each step's name (lowercased, without its leading time) to its wording in the note."""
        out: Dict[str, str] = {}
        for raw in RoutineTools.raw_steps(note):
            out.setdefault(step_key(raw), raw)
        return out

    def last_done(self, note: Dict[str, Any], r: Optional[Routine] = None) -> Optional[date]:
        """The last day it was really done (last_done_on)."""
        return last_done_on(self.db, note, r or self.book().get(note["id"], note["title"]), self.gen)

    # --- placement ---

    def parts_for(self, note: Dict[str, Any], r: Optional[Routine] = None, before: Optional[date] = None
                  ) -> Tuple[List[Dict[str, Any]], str]:
        """The routine's usual placement and where it came from: stored, or read from recent plans."""
        r = r or self.book().get(note["id"], note["title"])
        if r.parts:
            return r.parts, r.placement_source or "learned"
        parts = self.placement_from_history(note, before or self.pt.day_plan.target_date)
        return parts, "history" if parts else ""

    def placement_from_history(self, note: Dict[str, Any], before: date) -> List[Dict[str, Any]]:
        """For a routine with no placement yet: each step at the thirty it was most often planned in over the last
        two weeks (ties: the latest), grouped into parts in the note's order. On 0.2's first morning this is the
        pattern the user built by hand since 10-18."""
        from thirties_core.item_ids import line_ids
        if self.pt.scheduler is None:
            return []
        steps = self.steps(note)
        by_id = {i: clean_title(s) for s in self.raw_steps(note)
                 for i in line_ids(self.pt.scheduler.state_db, note["id"], s)}
        by_title = {s.lower(): s for s in steps}
        tz = self.pt.day_plan.day_start.tzinfo
        end = datetime.combine(before, datetime.min.time(), tzinfo=tz)
        seen: Dict[str, List[Tuple[datetime, str]]] = {}
        for span in self.db.get_spans_between(end - timedelta(days=HISTORY_DAYS), end):
            step = by_id.get(span.task_id or "") or by_title.get(step_key(span.title))
            if step and span.status != SpanStatus.SKIPPED and not span.is_envelope:
                start = span.planned_start or span.start_dt
                seen.setdefault(step, []).append((start, _hhmm(thirty_of(start.astimezone(tz)))))
        at: Dict[str, str] = {}
        for step, times in seen.items():
            counts = Counter(t for _, t in times)
            best = max(counts.values())
            at[step] = max((when, t) for when, t in times if counts[t] == best)[1]
        groups: Dict[str, List[str]] = {}
        for step in steps:
            if step in at:
                groups.setdefault(at[step], []).append(step)
        return [{"items": items, "at": t, "fallback": ""} for t, items in sorted(groups.items())]

    def learn(self, note: Dict[str, Any], parts: List[Dict[str, Any]]) -> None:
        """How the user placed it (a put_routine) becomes its usual placement, unless they confirmed one or its time
        is fixed. Steps the
        call didn't mention keep their old part, so placing one part doesn't lose the other."""
        if self.placing or self.db is None:
            return
        book = self.book()
        r = book.get(note["id"], note["title"])
        if r.placement_source == "user" or (r.fixed and r.parts):
            return
        new = self._normalize_parts(note, parts)
        late = self._caught_up(r, new)
        new = [{**p, "items": [i for i in p["items"] if i.lower() not in late]} for p in new]
        new = [p for p in new if p["items"]]
        if not new:
            return
        r.parts, r.placement_source = self._merge_parts(r.parts, new), "learned"
        book.save(r)

    def unplace_for_move(self, plan: "DayPlan", note: Dict[str, Any], parts: Any) -> List[str]:
        """Placing a routine that's already on the plan moves it (11-03: put_routine refused, while the user had
        asked for it somewhere else). The steps this placement names come off the plan where they're still to do,
        so put_routine puts them at their new time; a step already done today stays done where it was. The morning
        set-up never moves anything: what the user placed by hand stays. Returns the steps taken off; the spans
        themselves are kept in ``unplaced`` until the next call, so a step that can't go to its new time goes back."""
        self.unplaced: List[Any] = []
        if self.placing:
            return []
        from thirties_core.item_ids import line_ids
        steps = self.steps(note)
        named = set()
        for part in _as_list(parts) or [{}]:
            names = (part.get("items") if isinstance(part, dict) else None) or steps
            named |= {step_key(str(n)) for n in names if str(n).strip()}
        if not named:
            return []
        ids = ({i for s in self.raw_steps(note) if step_key(s) in named for i in line_ids(self.db, note["id"], s)}
               if self.db else set())
        done = {step_key(s.title) for s in plan.spans if s.status == SpanStatus.DONE}
        moving = [s for s in plan.spans if s.status == SpanStatus.PLANNED and not s.is_envelope
                  and s.source != "calendar" and step_key(s.title) in named
                  and step_key(s.title) not in done
                  and (not s.task_id or s.task_id in ids)]
        gone = {s.id for s in moving}
        plan.spans = [s for s in plan.spans if s.id not in gone]
        state = self.pt._state_db
        for s in moving:
            if state is not None:
                state.delete_span(s.id)
        self.unplaced = list(moving)
        return [s.title for s in moving]
    def _caught_up(self, r: Routine, new: List[Dict[str, Any]]) -> set:
        """Steps placed later than their usual time once that time has already gone by today, lowercased: the user
        is catching up on a missed step, not saying where it goes. Learning those put a morning routine's steps at
        3:30 PM the next morning too."""
        plan = self.pt.day_plan
        if not r.parts or not self.pt.is_current(plan):
            return set()
        now = self.pt._now()
        if not plan.holds(now):
            return set()
        usual: Dict[str, datetime] = {}
        for p in r.parts:
            when = self._part_start(plan, p)
            for i in p["items"]:
                if when is not None:
                    usual[i.lower()] = when
        late = set()
        for p in new:
            when = self._part_start(plan, p)
            for i in p["items"]:
                was = usual.get(i.lower())
                if when is not None and was is not None and was + timedelta(minutes=30) <= now and when > was:
                    late.add(i.lower())
        return late

    def learn_move(self, span) -> None:
        """A routine step the user moved by itself (update_event, from either brain or a Day page drag): its new
        thirty becomes its usual one, the same way a put_routine is learned, so the next morning sets the day up the
        way the user last had it. Moves made inside another tool (a redraw, push back, the rollover) aren't the
        user placing a step, so they teach nothing."""
        from thirties_core.plan_log import outer_tool
        if span is None or span.is_envelope or self.placing or self.db is None or outer_tool() != "update_event":
            return
        from thirties_core.item_ids import line_ids
        want = step_key(span.title)
        for note in self.a._routines():
            name = next((clean_title(s) for s in self.raw_steps(note)
                         if step_key(s) == want or span.task_id in line_ids(self.a._db, note["id"], s)), None)
            if name is None and want in self.known_extras(note):
                name = span.title.strip()
            if name is not None:
                self.learn(note, [{"start": format_clock(thirty_of(span.start_dt)), "items": [name]}])
                return

    def _normalize_parts(self, note: Dict[str, Any], parts: Any) -> List[Dict[str, Any]]:
        from thirties_core.assistant_tools import ToolError
        by_text = {s.lower(): s for s in self.steps(note)}
        out = []
        for part in _as_list(parts):
            if not isinstance(part, dict):
                raise ToolError("parts must be a list of {start, items}.")
            # kept by name: a time typed at the start of a step is its time, never part of the name (step_times.py)
            items = [by_text.get(step_key(str(n)), clean_title(str(n))) for n in (part.get("items") or list(by_text.values()))
                     if str(n).strip()]
            when = part.get("start") or part.get("at")
            after = str(part.get("after") or "").strip()
            if (when in (None, "") and not after) or not items:
                continue
            text = str(when or "").strip()
            if not after and not (NEXT_RE.match(text) and out) and AFTER_RE.match(text):  # "after Lunch" as its time
                after, text = AFTER_RE.match(text).group(1), ""
            if after and not text:
                name, at = self._follow(after)
                out.append(part_of(items, at, str(part.get("fallback") or ""), name))
                continue
            if text.startswith("wake") or WAKE_RE.match(text) or (NEXT_RE.match(text) and out):
                # relative to the day's waking (10-30: the two blocks belong right after waking): late
                # risers get them when they're up, through the missed-part rule
                at = text if text.startswith("wake") else ("wake" if WAKE_RE.match(text) else _next_after(out[-1]["at"]))
                out.append(part_of(items, at, str(part.get("fallback") or ""), after))
                continue
            if re.fullmatch(r"\d{2}:\d{2}", text):
                when = _clock_of(text)  # a stored part's "15:00"
            try:
                start = thirty_of(self.pt._start(when))
            except (ClockError, ValueError) as e:
                raise ToolError(f"Couldn't read the time '{when}': {e}")
            out.append(part_of(items, _hhmm(start), str(part.get("fallback") or ""), after))
        return out

    def _follow(self, name: str, at: str = "") -> Tuple[str, str]:
        from thirties_core.assistant_tools import ToolError
        try:
            return follow(self.book(), self.pt.day_plan, name, at)
        except ValueError as e:
            raise ToolError(str(e))

    @staticmethod
    def _merge_parts(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        named = {i.lower() for p in new for i in p["items"]}
        kept = []
        for p in old:
            items = [i for i in p["items"] if i.lower() not in named]
            if items:
                kept.append({**p, "items": items})
        for p in new:  # a part at an old part's time keeps that part's fallback unless it brings one
            if not p.get("fallback"):
                p["fallback"] = next((o.get("fallback", "") for o in old if o.get("at") == p["at"]), "")
        merged: Dict[str, Dict[str, Any]] = {}
        for p in kept + new:
            if p["at"] in merged:
                merged[p["at"]]["items"] += [i for i in p["items"] if i not in merged[p["at"]]["items"]]
            else:
                merged[p["at"]] = part_of(p["items"], p["at"], p.get("fallback", ""), p.get("after", ""))
        return sorted(merged.values(), key=lambda p: p["at"])

    def known_extras(self, note: Dict[str, Any]) -> set:
        """Steps the user places with the routine that aren't in its note (Brush teeth), lowercased."""
        if self.db is None:
            return set()
        steps = {s.lower() for s in self.steps(note)}
        return {step_key(i) for p in self.book().get(note["id"]).parts for i in p["items"] if step_key(i) not in steps}

    def namer(self) -> Callable[[Any], Optional[str]]:
        """span -> the name of the routine it's a step of, or None: by the note line it's linked to, else by the
        step's wording (a step the user places with the routine included) when only one routine has it. The routine
        notes are read once, here."""
        from thirties_core.item_ids import line_ids
        by_id: Dict[str, str] = {}
        by_words: Dict[str, set] = {}
        for note in self.a._routines():
            name = note["title"].strip()
            for step in self.raw_steps(note):
                by_words.setdefault(step_key(step), set()).add(name)
                if self.db is not None:
                    by_id.update({i: name for i in line_ids(self.db, note["id"], step)})
            for extra in self.known_extras(note):
                by_words.setdefault(extra, set()).add(name)

        def name_of(span) -> Optional[str]:
            if span.source == "calendar" or span.category == SpanCategory.CALENDAR:
                return None
            if span.task_id in by_id:
                return by_id[span.task_id]
            names = by_words.get(step_key(span.title), set())
            return next(iter(names)) if len(names) == 1 else None
        return name_of

    def daily_titles(self) -> set:
        """Titles that happen again by themselves (routines and their extra steps): they never carry over
        to the next day, and yesterday's copies leave the Today note."""
        if self.db is None:
            return set()
        book = self.book()
        out = set()
        for note in self.everything():
            out.add(note["title"].strip().lower())
            out |= {i.lower() for p in book.get(note["id"]).parts for i in p["items"]}
        return out

    # --- the morning set-up ---

    def _setup_key(self, day: date) -> str:
        return f"day_set_up:{day.isoformat()}"

    def set_up_state(self, day: date) -> Dict[str, Any]:
        raw = self.db.get_sync_meta(self._setup_key(day)) if self.db is not None else None
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {}

    def set_up_elsewhere(self, day: date, now: datetime, by: str) -> None:
        """The day was set up by someone else (the Claude choice: the agent built it): the same records set_up_day writes,
        with nothing placed by the app, so set_up_day leaves that day as it is. Never over a day already set up."""
        if self.db is None or self.db.get_sync_meta(self._setup_key(day)):
            return
        self.db.set_sync_meta(f"day_built_at:{day.isoformat()}", now.isoformat())  # check-ins
        self.db.set_sync_meta(self._setup_key(day), json.dumps(
            {"state": "done", "placed": [], "moved": [], "unplaced": [], "on_today": [], "by": by}))

    def on_today_for(self, day: date) -> set:
        """What the set-up put on the Today note for that day (the morning reset leaves it there)."""
        return {t.lower() for t in self.set_up_state(day).get("on_today", [])}

    @staticmethod
    def _bedtime(plan: "DayPlan") -> datetime:
        return min((s.start_dt for s in plan.spans if s.category == SpanCategory.SLEEP and s.start_dt > plan.day_start
                    and s.status != SpanStatus.SKIPPED), default=plan.day_end)

    def clean_stored_titles(self, plan: Optional["DayPlan"] = None) -> int:
        """Thirties' own copies of step titles that still start with a clock time (stored before a leading time was
        read as the step's time, step_times.py): the learned placements, the routines without steps and the day's
        planned steps get the title without it. Once per day and safe to repeat; the routine notes themselves are never
        written. Returns how many were cleaned."""
        if self.db is None:
            return 0
        plan = plan or self.pt.day_plan
        if plan is None or plan.target_date in self._titles_cleaned:
            return 0
        self._titles_cleaned.add(plan.target_date)
        from thirties_core.item_ids import line_ids
        changed = 0
        book = self.book()
        notes = self.a._routines()
        for note in notes:
            r = book.get(note["id"], note["title"])
            if any(has_leading_time(i) for p in r.parts for i in p.get("items", [])):
                for p in r.parts:
                    p["items"] = list(dict.fromkeys(clean_title(i) for i in p.get("items", [])))
                book.save(r)
                changed += 1
        timed = {raw.strip().lower() for n in notes for raw in self.raw_steps(n) if has_leading_time(raw)}
        ids = {i for n in notes for raw in self.raw_steps(n) if has_leading_time(raw)
               for i in line_ids(self.db, n["id"], raw)}
        own = book.own(include_removed=True)
        keys = {r.key for r in own}
        for r in own:
            named, said, _ = split_leading_time(r.title)
            if said is None:
                continue
            timed.add(r.key)
            if named.strip().lower() not in keys:  # the routine under its name; the old row stays, removed, so a
                book.save(replace(r, note_id=own_id(named), title=named,  # device that hasn't cleaned it yet doesn't
                                  parts=[{**p, "items": [named]} for p in r.parts]))  # bring it back
                keys.add(named.strip().lower())
                changed += 1
            if not r.removed:
                r.removed = True
                book.save(r)
        for s in plan.spans:
            if s.is_envelope or s.source == "calendar" or not has_leading_time(s.title):
                continue
            if s.title.strip().lower() in timed or (s.task_id and s.task_id in ids):
                s.title = clean_title(s.title)
                self.pt._persist(s)
                changed += 1
        if changed:
            logger.info("Took the leading clock time off %d stored step title(s).", changed)
        return changed

    def set_up_current(self) -> str:
        """Before a turn: set up the day being lived, which near sunrise is the coming one (planning at 6:30 on a
        dark morning is planning that day)."""
        if self.db is None or self.pt.scheduler is None:
            return ""
        try:
            self.clean_stored_titles(self.pt.day_plan)
        except Exception as e:  # never costs the user their turn
            logger.warning("Couldn't clean the stored step titles: %s", e)
        out = [self.set_up_day(self.pt.day_plan)]
        if self.pt._now() >= self.pt.day_plan.day_end - timedelta(hours=3):
            out.append(self.set_up_day(self.pt.plan_for(self.pt.day_plan.target_date + timedelta(days=1))))
        return " ".join(o for o in out if o)

    def set_up_day(self, plan: Optional["DayPlan"] = None) -> str:
        """Once per day, before the morning message: the day's due routines go on the plan at their
        usual times with overlap=leave, journaled as origin='app' (never moving or displacing other items).
        Returns a short summary, or ''."""
        plan = plan or self.pt.day_plan
        if self.db is None or self.pt.scheduler is None or not self.pt.is_current(plan):
            return ""
        try:
            self.clean_stored_titles(plan)
        except Exception as e:  # never keeps the day from being set up
            logger.warning("Couldn't clean the stored step titles: %s", e)
        key = self._setup_key(plan.target_date)
        if self.db.get_sync_meta(key):
            return ""
        now = self.pt._now()
        if now >= self._bedtime(plan) - timedelta(minutes=30):
            return ""  # that day's waking hours are over (6:30 AM: yesterday's day isn't set up any more)
        self.db.set_sync_meta(f"day_built_at:{plan.target_date.isoformat()}", now.isoformat())  # check-ins
        self.db.set_sync_meta(key, json.dumps({"state": "running"}))  # first: placing writes to Today, which asks
        saved, self.pt.day_plan, self.placing = self.pt.day_plan, plan, True
        state: Dict[str, Any] = {"state": "done", "placed": [], "moved": [], "unplaced": [], "on_today": []}
        try:
            from thirties_core.break_down import release  # broken down since: its first piece can be offered
            release(self.a)
        except Exception as e:
            logger.warning("Couldn't release what was broken down: %s", e)
        try:
            # each step on its own: one that fails (the Today note, one routine) never keeps the rest of the day's
            # routines off the plan, and never gets in the way of the user's turn
            for step in (self.a._day_begun,  # the morning reset of the Today note comes before anything is written
                         lambda: self._place_routines(plan, now, state)):
                try:
                    step()
                except Exception as e:
                    logger.exception("Setting up %s: a step failed: %s", plan.target_date, e)
        finally:
            self.pt.day_plan, self.placing = saved, False
            self.db.set_sync_meta(key, json.dumps(state))
        try:  # anything still planned that's paused for the time away comes off (away_periods.py)
            from thirties_core.away_periods import settle
            settle(self.db, plan, self.pt._persist)
        except Exception as e:
            logger.warning("Couldn't settle the time away: %s", e)
        if state["placed"]:
            logger.info("Set up %s: %s", plan.target_date, "; ".join(state["placed"]))
        holiday = self.db.get_sync_meta(f"holiday:{plan.target_date.isoformat()}")
        note = f"It's {holiday}, so I've left Work off today; say if you're working." if holiday else ""
        return " ".join(t for t in (note, self.summary(state)) if t)

    @staticmethod
    def summary(state: Dict[str, Any]) -> str:
        out = ""
        if state.get("placed"):
            out = "On today by themselves: " + "; ".join(state["placed"]) + "."
            if state.get("moved"):
                out += " " + " ".join(state["moved"])
        if state.get("unplaced"):
            unplaced_line = "Not placed: " + "; ".join(state["unplaced"]) + "."
            out = (out + " " + unplaced_line) if out else unplaced_line
        return out

    def due_setup_facts(self, plan: Optional["DayPlan"] = None, now: Optional[datetime] = None) -> str:
        """What's due today and not on the plan yet, as plain facts for whoever builds the day: each due routine, with
        steps or without, with its usual time (and what it follows), how often it repeats when that isn't every day,
        whether its time is fixed, its parts and fallbacks, or its length. A usual time that has already passed is said
        so, never dropped: choosing a time is the builder's call. Read-only: nothing is placed or written. '' when
        nothing is due."""
        plan = plan or self.pt.day_plan
        if self.db is None or self.pt.scheduler is None or plan is None:
            return ""
        now = now or self.pt._now()
        on_plan = {s.title.strip().lower() for s in plan.spans if s.status != SpanStatus.SKIPPED}
        from thirties_core.away_periods import kept_steps, paused_on
        book = self.book()
        out: List[str] = []
        for note in self.everything():
            r = book.get(note["id"], note["title"])
            if (r.own and r.key in on_plan) or not is_due(r, plan.target_date, self.gen, self.last_done(note, r)) \
                    or paused_on(self.db, note["title"], plan.target_date):
                continue
            about = [describe_repeat(r.schedule)] if r.schedule.get("every") != "day" else []
            parts, _ = self.parts_for(note, r, plan.target_date)
            if not parts:
                out.append(f"{note['title']} ({', '.join(about + ['no usual time yet'])})")
                continue
            bits = []
            for part in parts:
                items = [str(i) for i in kept_steps(self.db, plan.target_date, part["items"])]
                if not items or (not r.own and all(i.strip().lower() in on_plan for i in items)):
                    continue
                start = self._part_start(plan, part)
                when = _clock_of(part["at"])
                if part.get("after"):
                    when = f"right after {part['after']}" + (f", {format_clock(start)} today" if start else "")
                words = [] if r.own else [", ".join(items)]
                words.append(f"usually {when}")
                if r.own:
                    words.append(format_duration(r.minutes))
                if r.fixed:
                    words.append("fixed")
                if start is not None and start + timedelta(minutes=r.minutes if r.own else 30) <= now:
                    words.append("that time has passed")
                bits.append(", ".join(words) + self._fallback_words(part, plan))
            if bits:
                out.append(f"{note['title']} ({', '.join(about + ['; '.join(bits)])})")
        return "Routines: " + "; ".join(out) + "." if out else ""

    def _spot(self, plan: "DayPlan", part: Dict[str, Any], now: datetime, minutes: int = 30
              ) -> Tuple[Optional[datetime], str]:
        """Where a part goes today: its usual time only (or after morning sleep ends).
        If its usual time has already passed, returns (None, '') without relocating it."""
        bed = self._bedtime(plan)
        start = self._part_start(plan, part)
        if start is None:
            return None, ""
        if plan.slept_until is not None and start < plan.slept_until:  # never while they're still asleep
            start = thirty_ceil(plan.slept_until)
        for s in plan.spans:  # sleeping in (a weekend): when this morning's sleep ends
            if (s.category == SpanCategory.SLEEP and s.start_dt <= start < s.end_dt
                    and s.end_dt <= plan.day_start + timedelta(hours=12)):
                start = thirty_ceil(s.end_dt)
        if start + timedelta(minutes=minutes) > now:
            return start, ""
        return None, ""

    @staticmethod
    def _fallback_words(part: Dict[str, Any], plan: "DayPlan") -> str:
        """A part's fallback for the prompt: the user's words and, when they name one, today's time for it. It's
        for a morning with no room (the model's call); otherwise the part follows the one before it."""
        words = str(part.get("fallback") or "").strip()
        if not words:
            return ""
        at = fallback_start(words, plan)
        return f" (if the morning has no room: {words}" + (f", {format_clock(at)} today" if at else "") + ")"

    def _free_from(self, plan: "DayPlan", t: datetime) -> Optional[datetime]:
        """The first thirty from ``t`` without sleep or a fixed calendar event in it, before bed (None: none left).
        A routine's steps sit alongside Work and other items (11-03)."""
        bed = self._bedtime(plan)
        while t + timedelta(minutes=30) <= bed:
            if not any(s.start_dt < t + timedelta(minutes=30) and t < s.end_dt and s.status != SpanStatus.SKIPPED
                       and (s.category == SpanCategory.SLEEP or (s.category == SpanCategory.CALENDAR and s.is_firm))
                       for s in plan.spans):
                return t
            t += timedelta(minutes=30)
        return None

    def _place_routines(self, plan: "DayPlan", now: datetime, state: Dict[str, Any]) -> None:
        book = self.book()
        for note in self.everything():
            try:  # one routine that can't be placed never keeps the others off
                self._place_routine(note, book.get(note["id"], note["title"]), plan, now, state)
            except Exception as e:
                logger.exception("Couldn't set up %s: %s", note.get("title"), e)
                state["unplaced"].append(f"{note['title']}: couldn't be placed")

    def _place_routine(self, note: Dict[str, Any], r: Routine, plan: "DayPlan", now: datetime,
                       state: Dict[str, Any]) -> None:
        from thirties_core.assistant_tools import ToolError
        if not is_due(r, plan.target_date, self.gen, self.last_done(note, r)):
            return
        from thirties_core.away_periods import paused_on  # paused while the user is away (away_periods.py)
        if paused_on(self.db, note["title"], plan.target_date):
            return
        parts, _ = self.parts_for(note, r, plan.target_date)
        if not parts:
            state["unplaced"].append(f"{note['title']}: no usual time yet")
            return
        from thirties_core.away_periods import kept_steps  # steps paused while away stay off (away_periods.py)
        parts = [{**p, "items": kept_steps(self.db, plan.target_date, p["items"])} for p in parts]
        parts = [p for p in parts if p["items"]]  # every step of a part paused: the part goes
        if not parts:
            return
        if r.own:
            self._place_own(r, parts[0], plan, now, state)
            return
        from thirties_core import verbs
        ctx = self._verb_context()
        times = []
        for part in parts:
            start, _ = self._spot(plan, part, now)
            if start is None:
                state["unplaced"].append(
                    f"{note['title']} ({', '.join(str(i) for i in part['items'])}): usual time has passed — needs a time"
                )
                continue
            planned_titles = {s.title.strip().lower() for s in plan.spans if s.status != SpanStatus.SKIPPED}
            if all(str(item).strip().lower() in planned_titles for item in part["items"]):
                continue  # placed already
            report = verbs.run("routine", {
                "op": "place",
                "name": note["title"],
                "day": plan.target_date.isoformat(),
                "parts": [{"start": start.strftime("%H:%M"), "steps": part["items"]}],
                "overlap": "leave",
            }, ctx)
            if not report.get("ok"):
                state["unplaced"].append(f"{note['title']}: {report.get('error', 'failed')}")
                continue
            plan.spans[:] = self.pt.scheduler.build_day_plan(plan.target_date)[0].spans
            times.append(format_clock(start))
        if times:
            state["placed"].append(f"{note['title']} at " + " and ".join(times))
            state["on_today"].append(note["title"].strip())

    def _place_own(self, r: Routine, part: Dict[str, Any], plan: "DayPlan", now: datetime, state: Dict[str, Any]
                   ) -> None:
        """One without steps, at its usual time: left off when that has passed (it's moot) or falls in sleep."""
        if any(s.title.strip().lower() == r.key and s.status != SpanStatus.SKIPPED for s in plan.spans):
            return
        start = self._part_start(plan, part)
        asleep = plan.slept_until is not None and start is not None and start < plan.slept_until
        if start is None or asleep or start + timedelta(minutes=r.minutes) <= now or any(
                s.category == SpanCategory.SLEEP and s.start_dt <= start < s.end_dt for s in plan.spans):
            return
        from thirties_core import verbs
        report = verbs.run("place", {
            "title": r.title,
            "day": plan.target_date.isoformat(),
            "start": start.strftime("%H:%M"),
            "minutes": r.minutes,
            "fixed": r.fixed,
            "overlap": "leave",
        }, self._verb_context())
        if not report.get("ok"):
            state["unplaced"].append(f"{r.title}: {report.get('error', 'failed')}")
            return
        plan.spans[:] = self.pt.scheduler.build_day_plan(plan.target_date)[0].spans
        state["placed"].append(f"{r.title} at {format_clock(start)}")
        state["on_today"].append(r.title.strip())

    def put_own(self, note: Dict[str, Any], start: Any = None, day: Any = None) -> str:
        """put_routine for one without steps: on the plan at ``start``, or at its usual time."""
        from thirties_core.assistant_tools import ToolError
        from thirties_core import verbs
        plan = self.pt.plan_for(day) if day not in (None, "") else self.pt.day_plan
        args: Dict[str, Any] = {"op": "place", "name": note["title"], "day": plan.target_date.isoformat()}
        if start not in (None, ""):
            at = self.pt._start(start)
            args["at"] = at.strftime("%H:%M")
        report = verbs.run("routine", args, self._verb_context())
        if not report.get("ok"):
            raise ToolError((report.get("error") or {}).get("message") if isinstance(report.get("error"), dict)
                            else str(report.get("error") or f"{note['title']} couldn't be placed."))
        plan.spans[:] = self.pt.scheduler.build_day_plan(plan.target_date)[0].spans
        there = next((s for s in plan.spans if s.title.strip().lower() == note["title"].strip().lower()
                      and s.status != SpanStatus.SKIPPED), None)
        return f"{note['title']} is on the plan" + (f" at {format_clock(there.start_dt)}." if there else ".")

    def _near(self, start: datetime, minutes: int) -> Optional[datetime]:
        need = timedelta(minutes=minutes)
        options = []
        for a, b in self.pt.open_windows():
            for t in (max(a, start - timedelta(hours=1)), min(b - need, start + timedelta(hours=1))):
                if a <= t and t + need <= b and abs(t - start) <= timedelta(hours=1) and t == thirty_of(t):
                    options.append(t)
        return min(options, key=lambda t: (abs(t - start), t)) if options else None

    # --- what the model sees ---

    def offer_due(self) -> bool:
        """The defaults haven't been offered yet (they're offered once, on the first day it comes up)."""
        if self.db is None or self.book().own(include_removed=True):
            return False
        offered = self.db.get_sync_meta("anchors_offered")
        return not offered or offered == self.a._today().isoformat()

    def prompt_section(self) -> str:
        """ROUTINES for a prompt: each routine's schedule, usual time and today's state, the week's work and sleep, and
        the one-time offer of the defaults."""
        if self.db is None or self.pt.scheduler is None:
            return ""
        plan, book = self.pt.day_plan, self.book()
        lines = []
        on_plan = {s.title.strip().lower(): s for s in plan.spans if s.status != SpanStatus.SKIPPED}
        for note in self.everything():
            r = book.get(note["id"], note["title"])
            done = self.last_done(note, r)
            due = is_due(r, plan.target_date, self.gen, done)
            parts, source = self.parts_for(note, r, plan.target_date)
            line = f"- {note['title']}: {describe_repeat(r.schedule)}"
            if r.own:
                line += f"; {format_duration(r.minutes)}"
            if r.fixed:
                line += "; its time is fixed"
            if r.schedule.get("every") == "days":
                upcoming = next_due(r, plan.target_date - timedelta(days=0 if done == plan.target_date else 1),
                                    self.gen, done)  # done today: the next one
                line += f"; last done {done.strftime('%b %-d') if done else 'unknown'}" + (
                    f"; next due {upcoming.strftime('%a %b %-d')}" if upcoming and upcoming != plan.target_date else "")
            if parts:
                how = {"user": "confirmed by the user", "learned": "learned from how it was last placed",
                       "history": "read from recent plans"}.get(source, source)
                line += f". Usual placement ({how}): " + "; ".join(
                    time_text(p) + ("" if r.own else f": {', '.join(p['items'])}") + self._fallback_words(p, plan)
                    for p in parts)
            else:
                line += ". No usual time yet: when the user places it, that becomes its placement"
            if r.snoozed_until and plan.target_date < _day_of(r.snoozed_until):
                line += f". Skipped until {_day_of(r.snoozed_until).strftime('%a %b %-d')}"
            from thirties_core.away_periods import paused_on  # paused while the user is away (away_periods.py)
            if due and paused_on(self.db, note["title"], plan.target_date):
                line += ". Today: paused while the user is away (not on the plan)"
            elif due:
                there = [p for p in parts if any(i.lower() in on_plan for i in p["items"])]
                line += ". Today: " + ("on the plan" if there and len(there) == len(parts) else
                                       "partly on the plan" if there else "due, not on the plan")
            else:
                line += ". Not due today"
            lines.append(line + ".")
        state = self.set_up_state(plan.target_date)
        if state.get("placed"):
            lines.append("Put on this morning by Python: " + "; ".join(state["placed"]) + ".")
        if state.get("unplaced"):
            lines.append("Couldn't be placed: " + "; ".join(state["unplaced"]) + ".")
        if self.offer_due():
            if not self.db.get_sync_meta("anchors_offered"):
                self.db.set_sync_meta("anchors_offered", self.a._today().isoformat())
            lines.append("OFFER ONCE (today only): nothing happens every day by itself yet. Offer to put these on every "
                         "day: " + ", ".join(f"{t} at {_clock_of(at)} ({format_duration(m)})"
                                             for t, at, m in DEFAULT_ROUTINES)
                         + ", and ask what else happens at a set time each day (like feeding a pet). Record each "
                           "with set_routine; if they don't want them, set_anchor decline=true.")
        if not lines and not getattr(self.gen, "week", None):
            return ""
        from thirties_core.week import describe_week
        lines.append("Usual week (work and sleep; change with set_week):\n" + describe_week(self.gen))
        return ("ROUTINES (each morning Python puts the due ones on the plan by itself, at their "
                "usual times; never ask whether to add them)\n" + "\n".join(lines) + "\n\n")

    def skip_choices(self, note_ref: Any, day: Optional[date] = None) -> List[Dict[str, Any]]:
        """The three ways to skip, with the day each brings the routine back (for buttons in the app, and the
        question in chat)."""
        note = note_ref if isinstance(note_ref, dict) else self._note(str(note_ref))
        day = day or self.pt.day_plan.target_date
        r = self.book().get(note["id"], note["title"])
        done = self.last_done(note, r)
        back_today = next_due(replace(r, snoozed_until=(day + timedelta(days=1)).isoformat()), day, self.gen, done)
        back_cycle = next_due(replace(r, skipped_on=day.isoformat()), day, self.gen, done)
        return [{"how": "today", "label": "Skip today", "back": back_today},
                {"how": "this_time", "label": "Skip this time", "back": back_cycle},
                {"how": "until", "label": "Skip until…", "back": None}]

    def day_routines(self, plan: Optional["DayPlan"] = None) -> List[Dict[str, Any]]:
        """The routines a day holds that can still be skipped, for the app's Agenda: each due one, and each on the
        plan (one put on by request too), unless every step of it on the plan is already marked. Each comes with
        its state in a few words and its three skip choices (skip_choices)."""
        if self.db is None or self.pt.scheduler is None:
            return []
        plan = plan or self.pt.day_plan
        day, book = plan.target_date, self.book()
        out = []
        for note in self.everything():
            r = book.get(note["id"], note["title"])
            names = {s.lower() for s in self.steps(note)} | {i.lower() for p in r.parts for i in p["items"]}
            steps = [s for s in plan.spans if not s.is_envelope and step_key(s.title) in names]
            planned = [s for s in steps if s.status == SpanStatus.PLANNED]
            due = is_due(r, day, self.gen, self.last_done(note, r))
            from thirties_core.away_periods import paused_on  # paused while the user is away (away_periods.py)
            due = due and not paused_on(self.db, note["title"], day)
            if not planned and (steps or not due):
                continue  # all marked (done or skipped), or not today's
            # its time goes in the Agenda's time column like every row (11-05): when it's on the plan, else when it
            # usually goes
            at = min(s.start_dt for s in planned) if planned else self._usual_start(plan, r)
            state = "On the plan" if planned else "Due, not on the plan yet"
            out.append({"title": note["title"], "note_id": note["id"], "state": state, "at": at,
                        "choices": self.skip_choices(note, day)})
        return out

    def _usual_start(self, plan: "DayPlan", r: Routine) -> Optional[datetime]:
        """When its first part usually goes on this day: its clock time, or the day's waking."""
        if not r.parts:
            return None
        return self._part_start(plan, r.parts[0])

    def _part_start(self, plan: "DayPlan", part: Dict[str, Any]) -> Optional[datetime]:
        """When a part goes on this day (part_start)."""
        return part_start(self.book(), plan, part)

    # --- tools ---

    def set_routine(self, routine: str = "", repeat: Any = None, last_done: Any = None, parts: Any = None,
                    confirm: Any = None, fallback: Any = None, time: Any = None, after: Any = None,
                    duration: Any = None, fixed: Any = None, remove: Any = None, **_: Any) -> str:
        from thirties_core.assistant_tools import ToolError
        if self.db is None:
            raise ToolError("Routines can't be saved here.")
        says_how = any(v not in (None, "") for v in (repeat, time, after))
        note = self._note_to_set(routine) if says_how and not _true(remove) else self._note(routine)
        return self.change(note, repeat=repeat, last_done=last_done, parts=parts, confirm=confirm, fallback=fallback,
                         time=time, after=after, duration=duration, fixed=fixed, remove=remove)

    def change(self, note: Dict[str, Any], repeat: Any = None, last_done: Any = None, parts: Any = None,
             confirm: Any = None, fallback: Any = None, time: Any = None, after: Any = None, duration: Any = None,
             fixed: Any = None, remove: Any = None) -> str:
        """Record what was said about a routine, given as its note (note_of for one without steps, new or not)."""
        from thirties_core.assistant_tools import ToolError
        book = self.book()
        r = book.get(note["id"], note["title"])
        if r.own:
            self.db.set_sync_meta("anchors_offered", "answered")
        if _true(remove):
            if not r.own:
                raise ToolError(f"{r.title}'s steps are a note: it stops being a routine in Profile → Lists.")
            r.removed = True
            book.save(r)
            return f"{r.title} won't go on the plan by itself any more."
        if r.own:
            r.removed = False
            r.repeat = r.repeat or {"every": "day"}
        said = []
        if repeat not in (None, ""):
            try:
                r.repeat = repeat if isinstance(repeat, dict) else parse_repeat(repeat, self.gen)
            except ValueError as e:
                raise ToolError(str(e))
            said.append(f"it repeats {describe_repeat(r.repeat)}")
        if last_done not in (None, ""):
            try:
                r.last_done = parse_day(str(last_done), self.a._today()).isoformat()
            except ClockError as e:
                raise ToolError(str(e))
            said.append(f"last done {_day_of(r.last_done).strftime('%a %b %-d')}")
        if parts not in (None, "", []):
            new = self._normalize_parts(note, parts)
            if not new:
                raise ToolError("Give parts as a list of {start, items}.")
            if r.own and (len(new) > 1 or {step_key(i) for i in new[0]["items"]} != {step_key(r.title)}):
                raise ToolError(f"{r.title} has no steps. One with steps needs a note with them, marked as a routine.")
            r.parts, r.placement_source = new, "user"
            said.append("its usual placement")
        elif time not in (None, "") or after not in (None, ""):
            r.parts, r.placement_source = [self._timed_part(note, r, time, after)], "user"
            said.append("its usual placement")
        elif _true(confirm):
            r.parts, r.placement_source = self._from_plan(note, r), "user"
            if not r.parts:
                raise ToolError(f"{note['title']} isn't on this day's plan, so there's no placement to keep. Give parts.")
            said.append("today's placement as the usual one")
        if duration not in (None, ""):
            if not r.own:
                raise ToolError(f"{r.title} has steps: each part of it is one half hour.")
            r.minutes = parse_duration_minutes(duration)
            said.append(f"it takes {format_duration(r.minutes)}")
        if fixed not in (None, ""):
            r.fixed = _true(fixed)
            said.append("its time is fixed" if r.fixed else "its time can move")
        if fallback not in (None, ""):
            fb = _as_list(fallback) if isinstance(fallback, list) or str(fallback).strip().startswith("[") else [fallback]
            if not r.parts:
                r.parts, src = self.parts_for(note, r)
                r.placement_source = r.placement_source or ("learned" if src == "history" else src)
            if not r.parts:
                raise ToolError(f"{note['title']} has no usual placement yet; give parts first.")
            for k, p in enumerate(r.parts):
                p["fallback"] = str(fb[k] if k < len(fb) else fb[-1]).strip()
            said.append("where a missed part goes")
        if not said:
            raise ToolError("Say what to record: repeat, time, after, duration, fixed, last_done, parts, confirm or "
                            "fallback.")
        book.save(r)
        placed = "its usual placement" in said or "today's placement as the usual one" in said
        if r.own:
            out = self._goes_on(r)
        else:
            out = f"Noted for {note['title']}: " + ", ".join(said) + "."
            if r.parts and placed:
                out += " Usual placement: " + "; ".join(f"{time_text(p)}: {', '.join(p['items'])}" for p in r.parts) + "."
        if r.schedule.get("every") == "days":
            upcoming = next_due(r, self.pt.day_plan.target_date - timedelta(days=1), self.gen, self.last_done(note, r))
            if upcoming:
                out += f" Next due {upcoming.strftime('%a %b %-d')}."
        return out + (self._on_today_too(note, r) if r.own else "")

    def _timed_part(self, note: Dict[str, Any], r: Routine, time: Any, after: Any) -> Dict[str, Any]:
        """The one part of a routine whose usual time is said by itself ('5:00 PM', 'on waking', 'after Lunch')."""
        from thirties_core.assistant_tools import ToolError
        if len(r.parts) > 1:
            raise ToolError(f"{r.title} has {len(r.parts)} parts: give parts, each with its start.")
        old = r.parts[0] if r.parts else part_of(self.steps(note), "")
        text, after = str(time or "").strip(), str(after or "").strip()
        if not after and AFTER_RE.match(text):
            after, text = AFTER_RE.match(text).group(1), ""
        at = ""
        if text:
            try:
                clock = None if WAKE_RE.match(text) else parse_clock(text)
            except ClockError as e:
                raise ToolError(str(e))
            at = "wake" if clock is None else clock.strftime("%H:%M")
            if clock is not None and not r.own:  # a part of steps is one thirty
                at = f"{clock.hour:02d}:{0 if clock.minute < 30 else 30:02d}"
        if after:
            if step_key(after) == step_key(r.title):
                raise ToolError(f"{r.title} can't come after itself.")
            after, at = self._follow(after, at)
        return part_of(old["items"], at, old.get("fallback", ""), after)

    def _goes_on(self, r: Routine) -> str:
        """What a routine without steps does now, in a sentence."""
        how = f"({format_duration(r.minutes)}{', fixed' if r.fixed else ''})"
        if r.schedule.get("every") == "asked":
            return f"{r.title} goes on the plan only when asked {how}."
        if not r.parts:
            return f"{r.title} is due {describe_repeat(r.schedule)} {how}, with no usual time yet."
        when = time_text(r.parts[0]) if r.parts[0].get("after") or r.at.startswith("wake") else f"at {_clock_of(r.at)}"
        return f"{r.title} goes on the plan by itself {when} {how}, {describe_repeat(r.schedule)}."

    def _on_today_too(self, note: Dict[str, Any], r: Routine) -> str:
        """The day is already set up: one without steps that's due today goes on it too."""
        plan = self.pt.day_plan
        if not self.pt.is_current(plan) or not self.set_up_state(plan.target_date) or not r.parts:
            return ""
        state: Dict[str, Any] = {"placed": [], "unplaced": [], "on_today": []}
        self._place_routine(note, r, plan, self.pt._now(), state)
        return f" It's on today's plan at {state['placed'][0].split(' at ')[-1]}." if state["placed"] else ""

    def _from_plan(self, note: Dict[str, Any], r: Routine) -> List[Dict[str, Any]]:
        """The routine as it is on the day's plan, as parts: each thirty holding its steps (and the extra steps
        the user places with it)."""
        names = {s.lower(): s for s in self.steps(note)}
        names.update({i.lower(): i for p in r.parts for i in p["items"]})
        groups: Dict[str, List[str]] = {}
        for span in sorted(self.pt.day_plan.spans, key=lambda s: s.start_dt):
            name = names.get(step_key(span.title))
            if name and span.status != SpanStatus.SKIPPED and not span.is_envelope:
                groups.setdefault(_hhmm(thirty_of(span.start_dt)), []).append(name)
        old = {p["at"]: p.get("fallback", "") for p in r.parts}
        return [{"items": items, "at": at, "fallback": old.get(at, "")} for at, items in sorted(groups.items())]

    def skip_routine(self, routine: str = "", how: str = "", until: Any = None, **_: Any) -> str:
        from thirties_core.assistant_tools import ToolError
        if self.db is None:
            raise ToolError("Routines can't be saved here.")
        note = self._note(routine)
        day = self.pt.day_plan.target_date
        how = re.sub(r"[\s-]+", "_", str(how or "").strip().lower())
        how = {"for_today": "today", "today_only": "today", "this_one": "this_time", "once": "this_time",
               "cycle": "this_time", "until_a_day": "until"}.get(how, how)
        if how == "" and until not in (None, ""):
            how = "until"
        if how not in ("today", "this_time", "until"):
            choices = self.skip_choices(note, day)
            back = {c["how"]: c["back"] for c in choices}

            def when(d: Optional[date]) -> str:
                return d.strftime("%a %b %-d") if d else "only when asked"
            raise ToolError(f"Ask the user which, in one short question: skip {note['title']} today (it's back "
                            f"{when(back['today'])}), skip this time (the next one is {when(back['this_time'])}), "
                            "or skip it until a day they pick. Then call again with how.")
        book = self.book()
        r = book.get(note["id"], note["title"])
        if how == "today":
            r.snoozed_until = (day + timedelta(days=1)).isoformat()
        elif how == "this_time":
            r.skipped_on = day.isoformat()
        else:
            if until in (None, ""):
                raise ToolError("Until which day? Give until.")
            try:
                back = parse_day(str(until), self.a._today())
            except ClockError as e:
                raise ToolError(str(e))
            if back <= day:
                raise ToolError(f"{back.strftime('%a %b %-d')} isn't after {day.strftime('%a %b %-d')}.")
            r.snoozed_until = back.isoformat()
        book.save(r)
        off = self._off_the_day(note, r)
        upcoming = next_due(r, day, self.gen, self.last_done(note, r))
        return (f"Skipped {note['title']}" + (f" ({off})" if off else "") + ". "
                + (f"Next: {upcoming.strftime('%a %b %-d')}." if upcoming else "It's next only when asked."))

    def _off_the_day(self, note: Dict[str, Any], r: Routine) -> str:
        """A skipped routine's planned steps on the day are marked skipped (they didn't happen; a daily thing
        skipped isn't "put off", B2), and its group leaves the Today note."""
        names = {s.lower() for s in self.steps(note)} | {i.lower() for p in r.parts for i in p["items"]}
        steps = [s for s in self.pt.day_plan.spans if s.status == SpanStatus.PLANNED and not s.is_envelope
                 and step_key(s.title) in names]
        for s in steps:
            s.status = SpanStatus.SKIPPED
            self.pt._persist(s)
        if steps and self.pt.is_current(self.pt.day_plan):
            today, writer = self.a._today_note(), self.a._writer()
            if today is not None and writer is not None:
                writer.submit({"op": "remove", "note_id": today["id"], "title": note["title"].strip(),
                               "valid_until": self.a.valid_until()})  # today's group, today only
                self.a._today_groups.pop((self.a._today().isoformat(), note["title"].strip().lower()), None)
        return f"{len(steps)} planned step{'s' if len(steps) != 1 else ''} off today's plan" if steps else ""

    def set_anchor(self, title: str = "", time: Any = None, duration: Any = None, fixed: Any = None, days: Any = None,
                   remove: Any = None, decline: Any = None, **_: Any) -> str:
        """set_routine for one without steps, by the older name and arguments."""
        from thirties_core.assistant_tools import ToolError
        if self.db is None:
            raise ToolError("Routines can't be saved here.")
        self.db.set_sync_meta("anchors_offered", "answered")
        if _true(decline) and not str(title or "").strip():
            return "Noted: nothing goes on every day by itself for now."
        if not str(title or "").strip():
            raise ToolError("Give its title.")
        named, own, _ = split_leading_time(str(title))
        if own is not None:  # "7:00 Feed the cat": the time is its usual time, never part of its name
            title = named
            if time in (None, ""):
                time = own.strftime("%H:%M")
        r = self.book().get(own_id(title), str(title).strip())
        if _true(remove):
            if not r.updated_at or r.removed:
                raise ToolError(f"There's no routine called '{title}'.")
            return self.change(note_of(r), remove=True)
        if time in (None, "") and not r.parts:
            raise ToolError(f"What time is {title} usually? Give time.")
        try:
            repeat = repeat_on(days, self.gen) if days not in (None, "", []) else (r.repeat or {"every": "day"})
        except ValueError as e:
            raise ToolError(str(e))
        return self.change(note_of(r), repeat=repeat, time=time, duration=duration, fixed=fixed)

    def set_week(self, days: Any = "", work_start: Any = None, work_end: Any = None, no_work: Any = None,
                 bedtime: Any = None, wake: Any = None, **_: Any) -> str:
        from thirties_core.assistant_tools import ToolError
        from thirties_core.plan_tools import ENVELOPE_WORDS_RE
        from thirties_core.week import describe_week, thirty_index
        if self.db is None or self.pt.scheduler is None:
            raise ToolError("The week can't be saved here.")
        said = self.pt.user_message
        if said is not None and not ENVELOPE_WORDS_RE.search(said):
            raise ToolError("Work and sleep hours only change when the user talks about them.")
        gen = self.gen
        try:
            chosen = parse_days(days, gen)
        except ValueError as e:
            raise ToolError(str(e))
        try:
            start = thirty_index(parse_clock(str(work_start))) if work_start not in (None, "") else None
            end = (thirty_index(parse_clock(str(work_end)), round_up=True) - 1) % 48 if work_end not in (None, "") else None
            bed = thirty_index(parse_clock(str(bedtime))) if bedtime not in (None, "") else None
            up = thirty_index(parse_clock(str(wake)), round_up=True) if wake not in (None, "") else None
        except ClockError as e:
            raise ToolError(str(e))
        if not (start is not None or end is not None or _true(no_work) or bed is not None or up is not None):
            raise ToolError("Say what's usual on those days: work_start and work_end, no_work, bedtime or wake.")
        # --- only the hours the user talked about change (change_scope.py) ---
        from thirties_core.change_scope import week_refused
        work_said = start is not None or end is not None or _true(no_work)
        sleep_said = bed is not None or up is not None
        why = week_refused(self.pt, work_said, sleep_said)
        if why:
            raise ToolError(why)
        # --- end only the hours talked about ---
        from thirties_core.settings import Settings
        settings = Settings(self.db)
        week = {k: dict(v) for k, v in (getattr(gen, "week", None) or {}).items()}
        workdays = [d for d in DAYS if d in work_days(gen)]
        if _true(no_work):
            workdays = [d for d in workdays if d not in chosen]
        elif start is not None or end is not None:
            workdays = [d for d in DAYS if d in workdays or d in chosen]
        changes: Dict[str, Any] = {}
        if workdays != [d for d in DAYS if d in work_days(gen)]:
            changes["general.work_days"] = workdays
        for name, value in (("work_start_thirty", start), ("work_end_thirty", end), ("sleep_start_thirty", bed),
                            ("sleep_end_thirty", up)):
            if value is None:
                continue
            group = workdays if name.startswith("work") else list(DAYS)
            if set(group) and set(group) <= set(chosen):
                # the usual hours themselves (what Preferences shows): those days' differences go
                changes[f"general.{name}"] = value
                for d in chosen:
                    week.get(d, {}).pop(name, None)
            else:
                for d in chosen:
                    week.setdefault(d, {})[name] = value
        week = {d: v for d, v in week.items() if v}
        if week != (getattr(gen, "week", None) or {}):
            changes["general.week"] = week
        for key, value in changes.items():
            settings.set(key, value)
            setattr(gen, key.split(".", 1)[1], value)  # live, for everything holding this config
        refreshed = self._refresh_envelopes(kinds=tuple(k for k, said in (("work", work_said), ("sleep", sleep_said))
                                                        if said))  # what wasn't talked about stays as it is
        return ("Noted the usual week:\n" + describe_week(gen)
                + (f"\nWork and Sleep on the plan follow it from today ({refreshed} updated)." if refreshed else ""))

    def _refresh_envelopes(self, days: int = 14, kinds: tuple = ("work", "sleep")) -> int:
        """Default Work and Sleep spans nobody changed by hand follow the new pattern, from today on. One the user
        moved (or removed) stays as it is, and so does the kind whose hours didn't change (``kinds``)."""
        from thirties_core.models import EventSpan
        sched, db = self.pt.scheduler, self.db
        first = self.a._today()
        changed = 0
        for k in range(days):
            d = first + timedelta(days=k)
            if not db.get_day_meta(d).routines_applied:
                continue  # not built yet: it's made from the new pattern when it is
            fresh = {s.id: s for s in sched.routine_spans(d)}
            for kind in kinds:
                sid = f"routine-{d.isoformat()}-{kind}"
                with db._get_connection() as conn:
                    row = conn.execute("SELECT data, deleted FROM spans WHERE id = ?", (sid,)).fetchone()
                if row is None:
                    if sid in fresh:  # a new work day
                        db.upsert_span(fresh[sid])
                        changed += 1
                    continue
                stored = EventSpan.from_dict(json.loads(row["data"]))
                if row["deleted"] or stored.source != "routine" or stored.status != SpanStatus.PLANNED:
                    continue  # changed or removed by hand
                if sid not in fresh:
                    db.delete_span(sid)
                    changed += 1
                elif (fresh[sid].start_dt, fresh[sid].end_dt) != (stored.start_dt, stored.end_dt):
                    db.upsert_span(fresh[sid])
                    changed += 1
        if changed:
            self._reload_plans()
        return changed

    def _reload_plans(self) -> None:
        """The plans held in memory see the refreshed Work and Sleep."""
        pt = self.pt
        plan = pt.day_plan
        stored = {s.id: s for s in pt.scheduler.state_db.get_spans_between(plan.day_start, plan.day_end)
                  if s.id.startswith("routine-")}
        plan.spans = [s for s in plan.spans if not s.id.startswith("routine-")] + list(stored.values())
        plan.spans.sort(key=lambda s: s.start_dt)
        pt._other_days.clear()

    def handlers(self) -> Dict[str, Any]:
        return {"set_routine": self.set_routine, "skip_routine": self.skip_routine, "set_anchor": self.set_anchor,
                "set_week": self.set_week}


__all__ = ["RoutineBook", "RoutineTools", "Routine", "ROUTINE_TOOL_SPECS", "DEFAULT_ROUTINES", "own_routine", "own_id",
           "is_own", "note_of", "part_of", "bring_in_anchors", "last_done_on", "part_start", "follow", "time_text",
           "parse_repeat", "repeat_on", "describe_repeat", "is_due", "next_due"]
