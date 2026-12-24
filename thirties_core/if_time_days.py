"""The day each "If there's time" line belongs to.

The section (if_time.py) lives under a heading on the Today note, and a line there says nothing about when it was
added. Each belongs to one day, the day it was put there for: on a new morning yesterday's are not today's, whether or
not the morning reset has taken them off the note yet, and they're left over like anything else (carry.py).

One rule: **a line keeps the day it was put there for, for as long as it stays there. It gets a new day only when it's a
new line: Thirties put it there again, or the section has been without it since.** Nothing else changes a day: not
how old it is, not another line being ticked or cleared, not a change that hasn't reached Joplin, not an older record
arriving from another computer.

``IfTimeDays`` keeps one record for each wording: its day, and whether that copy has gone. Thirties writes it as it puts
a line there (``stamp``) or takes one off (``clear``), and as it reads the note and finds one gone. Those records sync
between devices. The day of a line typed by hand is worked out the first time it's seen, and stays on this device.

What counts as gone (``days_of``), always by when the note itself last changed, so a copy of the note that hasn't
caught up with a record says nothing about it:

- the note has changed since the line was put there, and the line isn't on it;
- the line is there, but so is one more copy with the same words than before, and one of them is ticked: the old one was
  ticked, and this one is new.

The day of a line with no record, or of a new copy (``_Signs``): today if Thirties added it today or the section was
without it earlier today; else, if the section was never read without it, the day Thirties' own records say; else the
day the note last changed. Where else on the note a line was before never counts.

From 4 AM on, after sleep, what's put there before sunrise is the coming day's, though the app is still on the day
before (day_edges.day_for): it shows at once, and stays for that day.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from thirties_core.astronomy import get_current_time
from thirties_core.joplin_engine import CHECKBOX_REGEX

logger = logging.getLogger(__name__)

SEEN_KEY = "if_time_seen"  # the section as last read on this device: {"at", "version", "titles": {line: its copies}}
LOOK_BACK_DAYS = 14  # how far back the lists of what was added each day are read
ADDED, SEEN = "added", "seen"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS if_time_days (
    title TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    gone INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'added',
    since TEXT NOT NULL DEFAULT '',
    copies INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
"""
_COLUMNS = ("title", "day", "gone", "source", "since", "copies", "updated_at")


def key(title: Any) -> str:
    return " ".join(str(title or "").split()).lower()


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _now() -> str:
    return _iso(get_current_time(timezone.utc))


def _just_after(iso: str) -> str:
    when = _when(iso)
    return _iso(when + timedelta(microseconds=1)) if when is not None else iso


class IfTimeDays:
    """The records. ``day``: the day the line was put there for; ``gone``: that copy has left the section; ``since``: for
    a day worked out here, when the note was last without the line ("" if never seen so); ``copies``: how many lines at
    the note's top level had these words then."""

    def __init__(self, db) -> None:
        self.db = db
        with db._get_connection() as conn:
            conn.executescript(_SCHEMA)

    def stamp(self, day: date, titles: Iterable[str], note: Optional[Dict[str, Any]] = None) -> None:
        """Thirties puts these lines there for this day, whatever day the same words had before. ``note``: the Today
        note, with or without them yet."""
        copies, _, still_open = _copies(note)
        at = _now()
        with self.db._get_connection() as conn:
            for k in dict.fromkeys(key(t) for t in titles):
                if k:
                    self._write(conn, title=k, day=day.isoformat(), updated_at=at,
                                copies=copies.get(k, 0) + (k not in still_open))

    def clear(self, titles: Iterable[str]) -> None:
        """Thirties takes these lines out of the section (finished, given a time, skipped)."""
        rows, at = self.rows(), _now()
        with self.db._get_connection() as conn:
            for k in dict.fromkeys(key(t) for t in titles):
                if k:
                    self._write(conn, **{**rows.get(k, {"title": k, "day": ""}), "gone": 1, "source": ADDED,
                                         "updated_at": at})

    @staticmethod
    def _write(conn, **row: Any) -> None:
        row = {"gone": 0, "source": ADDED, "since": "", "copies": 1, **row}
        conn.execute(f"INSERT INTO if_time_days ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))}) "
                     "ON CONFLICT(title) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS[1:]),
                     tuple(row[c] for c in _COLUMNS))

    def save(self, rows: Iterable[Dict[str, Any]]) -> None:
        with self.db._get_connection() as conn:
            for row in rows:
                self._write(conn, **row)

    def rows(self) -> Dict[str, Dict[str, Any]]:
        """{line, lower case: its record}, the ones that have gone included."""
        with self.db._get_connection() as conn:
            return {r["title"]: dict(r) for r in conn.execute("SELECT * FROM if_time_days").fetchall()}

    def all_records(self) -> List[Dict[str, Any]]:
        return [r for r in self.rows().values() if r["source"] == ADDED]

    def merge_record(self, record: Dict[str, Any]) -> bool:
        """The last write wins, with two exceptions. A day worked out here gives way to what the other device recorded
        as it added the line, unless the note has been without the line since. And an earlier day's copy being gone
        says nothing of one put there for a later day."""
        new = {"gone": 0, "copies": 1, **{c: record[c] for c in _COLUMNS if c in record}, "source": ADDED, "since": ""}
        mine = self.rows().get(new["title"])
        if mine is not None:
            at = new["updated_at"]
            if new["gone"] and not mine["gone"] and "" < new["day"] < mine["day"]:
                wins = False
            elif mine["gone"] and not new["gone"] and "" < mine["day"] < new["day"]:
                wins = True
            elif mine["source"] == SEEN and not new["gone"]:
                wins = at > mine["since"]
            else:
                wins = at > mine["updated_at"]
            if not wins:
                if mine["source"] == SEEN and new["gone"] and at > mine["since"]:
                    self.save([{**mine, "since": at}])  # whatever was put there before then went with it
                return False
        self.save([new])
        return True


def _copies(note: Optional[Dict[str, Any]]) -> Tuple[Dict[str, int], set, set]:
    """The note's top-level lines by wording: ({line: how many}, the ones with a ticked copy, with an open one)."""
    from thirties_core.if_time import lines
    count: Dict[str, int] = {}
    ticked, still_open = set(), set()
    for text, done, top, _ in lines(note):
        if top:
            k = key(text)
            count[k] = count.get(k, 0) + 1
            (ticked if done else still_open).add(k)
    return count, ticked, still_open


def _changed(note: Dict[str, Any]) -> str:
    """When the note last changed, by Joplin's own record ("" if it doesn't say)."""
    ms = note.get("updated_time")
    return _iso(datetime.fromtimestamp(ms / 1000, tz=timezone.utc)) if isinstance(ms, (int, float)) and ms else ""


def days_of(db, gen: Any, note: Optional[Dict[str, Any]], day: date, remember: bool = True) -> Dict[str, date]:
    """{line, lower case: the day it belongs to} for the section's open lines as ``day`` has them, and those still
    waiting to reach Joplin. ``remember`` False only reads."""
    if db is None or not note:
        return {}
    from thirties_core.if_time import items, queued_at
    waiting = {key(t): at for t, at in queued_at(db, note)}
    present = list(dict.fromkeys([key(t) for t in items(note)] + list(waiting)))
    copies, ticked, _ = _copies(note)
    changed, now = _changed(note), _now()
    seen = _json(db, SEEN_KEY)  # the last read
    before = seen.get("titles") if isinstance(seen.get("titles"), dict) else {}
    store = IfTimeDays(db)
    rows = store.rows()
    out: Dict[str, date] = {}
    new: List[Dict[str, Any]] = []
    signs = _Signs(db, gen, note, day, changed)
    for t in present:
        r = rows.get(t)
        since = "" if t in before else str(seen.get("version") or "")  # when the note was last seen without it
        if r is not None:
            if r["gone"]:
                if r["day"] and changed and changed < r["updated_at"]:
                    out[t] = date.fromisoformat(r["day"])  # this copy of the note is older: the line that left it
                    continue
                since = max(since, r["updated_at"])
            elif since and r["updated_at"] <= since:
                pass  # an older record of a line that has left the note since
            elif t in ticked and copies.get(t, 0) > _known_copies(r, before.get(t), seen):
                # that copy was ticked, and this one is new: put there after the last read that still had the old one
                since = max(r["updated_at"], str(seen.get("version") or "") if t in before else "")
            else:
                out[t] = date.fromisoformat(r["day"])
                continue
        out[t] = signs.day_for(t, since, waiting.get(t))
        new.append({"title": t, "day": out[t].isoformat(), "source": SEEN, "since": since,
                    "copies": copies.get(t, 1), "updated_at": max(changed or now, since)})
    if not remember:
        return out
    gone = [{**r, "gone": 1, "source": ADDED, "updated_at": max(changed or now, _just_after(r["updated_at"]))}
            for t, r in rows.items() if not r["gone"] and t not in present
            and (t in before or (changed or now) >= r["updated_at"])]
    titles = {t: copies.get(t, 1) for t in present}
    fresh = seen.get("titles") != titles or (seen.get("version") != changed if changed else
                                             (_when(seen.get("at")) or signs.start) <= signs.start)
    try:
        if new or gone:
            store.save(new + gone)
        if new or gone or fresh:
            db.set_sync_meta(SEEN_KEY, json.dumps({"at": now, "version": changed or now, "titles": titles}))
    except sqlite3.Error as e:  # worked out again at the next read
        logger.warning("Couldn't keep the days of the If there's time lines: %s", e)
    return out


def _known_copies(row: Dict[str, Any], last_read: Optional[int], seen: Dict[str, Any]) -> int:
    """How many lines had these words while the recorded one was there: at the last read, or when it was put there."""
    if last_read is not None and str(seen.get("at") or "") >= row["updated_at"]:
        return last_read
    return max(int(row["copies"] or 1), last_read or 0)


class _Signs:
    """What tells the day of a line that has none."""

    def __init__(self, db, gen: Any, note: Dict[str, Any], day: date, changed: str) -> None:
        from thirties_core.day_edges import day_for, morning_from
        self.db, self.gen, self.note, self.changed = db, gen, note, changed
        coming = day + timedelta(days=1)  # before sunrise, what's put there now is that day's already
        self.day = coming if day_for(db, gen, get_current_time(timezone.utc)) == coming else day
        self.start = morning_from(db, gen, self.day)
        self.before = self.day - timedelta(days=1)
        self._writes: Optional[List[tuple]] = None

    def day_for(self, title: str, since: str, queued_at: Optional[str]) -> date:
        """``since``: when the note was last without it ("" if never seen so). Then it's new since, and what's known of
        an earlier line with these words, or of this one elsewhere on the note, says nothing about its day."""
        if queued_at:
            return self._day_at(queued_at)
        earlier = bool(self.changed) and self._day_at(self.changed) < self.day  # nothing was put there today
        absent = _when(since)
        if not earlier and (title in self._added(self.day) or (absent is not None and absent >= self.start)):
            return self.day
        if not since:
            written = self._written(title)
            if written:
                return self._day_at(written)
            for back in range(1, LOOK_BACK_DAYS + 1):
                if title in self._added(self.day - timedelta(days=back)):
                    return self.day - timedelta(days=back)
        if earlier:
            return self._day_at(self.changed)
        if not since:
            sorted_out = _json(self.db, f"leftovers:{self.day.isoformat()}").get("off_today") or []
            if title in {key(t) for t in sorted_out} or self._id_from_before(title):
                return self.before
        if self.changed:
            return self.day
        from thirties_core.morning import is_done
        return self.day if is_done(self.db, self.day) else self.before

    def _added(self, day: date) -> set:
        from thirties_core.carry import added_on
        return {key(t) for t in added_on(self.db, day)}

    def _day_at(self, iso: str) -> date:
        """The day something put there then is for, no later than ``day``."""
        from thirties_core.day_edges import day_for
        when = _when(iso)
        if when is None or when >= self.start:
            return self.day
        return min(day_for(self.db, self.gen, when), self.before)

    def _written(self, title: str) -> str:
        """When Thirties last wrote this line on the note ("" if it didn't)."""
        if self._writes is None:
            self._writes = []
            until = (self.start + timedelta(days=1)).astimezone(timezone.utc).isoformat()
            try:
                with self.db._get_connection() as conn:
                    self._writes = [(r["at"], json.loads(r["added"] or "[]")) for r in conn.execute(
                        "SELECT at, added FROM joplin_writes WHERE ok = 1 AND note_id = ? AND at < ? "
                        "ORDER BY id DESC LIMIT 500", (str(self.note.get("id") or ""), until)).fetchall()]
            except (sqlite3.Error, ValueError):  # nothing written yet
                pass
        for at, added in self._writes:
            for line in added:
                m = CHECKBOX_REGEX.match(str(line))
                if m and key(m.group(2)) == title:
                    return at
        return ""

    def _id_from_before(self, title: str) -> bool:
        """The note's lines were last seen to change before today began, with this one on it (item_ids.py)."""
        try:
            with self.db._get_connection() as conn:
                rows = conn.execute("SELECT text, updated_at FROM item_ids WHERE note_id = ? AND state = 'live' "
                                    "AND done = 0", (str(self.note.get("id") or ""),)).fetchall()
        except sqlite3.Error:
            return False
        at = [_when(r["updated_at"]) for r in rows if key(r["text"]) == title]
        return any(a is not None and a < self.start for a in at)


def _json(db, name: str) -> Dict[str, Any]:
    try:
        data = json.loads(db.get_sync_meta(name) or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _when(iso: Any) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


__all__ = ["IfTimeDays", "days_of", "key", "ADDED", "SEEN"]
