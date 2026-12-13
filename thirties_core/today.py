"""The day's list: the Today note in the user's task backend, plus their routines.

The Today note is the user's own list of what they mean to do today; they may edit
it by hand like any other note. Thirties writes to it only with permission
(write-back), and keeps one thing of its own about it: which Today item came from
which item on a home list ("Call the bank" from Errands), so ticking either one
ticks both. A routine note is a template: when a routine is on the day's plan it
goes on the Today note as one item, named after the routine, with its steps
nested under it. Nothing is written back into the routine note, and the group
leaves the Today note the next morning (routines never carry over).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX
from thirties_core.models import TaskItem
from thirties_core.scheduler import StateDatabase, utc_now_iso

SKIPPED_MARK = " - skipped"  # a skipped step under a parent on Today: ticked, with this after its words

_SCHEMA = """
CREATE TABLE IF NOT EXISTS today_links (
    today_title TEXT PRIMARY KEY,
    home_id TEXT NOT NULL,
    home_note_id TEXT NOT NULL DEFAULT '',
    home_title TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


def note_items(note: Optional[Dict[str, Any]]) -> List[Tuple[str, bool]]:
    """A note's checklist items, top level and nested, as (text, ticked), in order."""
    out = []
    for line in ((note or {}).get("body") or "").splitlines():
        m = CHECKBOX_REGEX.match(line)
        d = None if m else DONE_CHECKBOX_REGEX.match(line)
        if m or d:
            out.append(((m or d).group(2).strip(), bool(d)))
    return out


def with_done(note: Optional[Dict[str, Any]], done_ids: set, db=None) -> List[Tuple[str, bool]]:
    """note_items, with an open line counted as done when Thirties recorded it done: the record wins over a
    tick that didn't reach Joplin yet (or never will), so a done item isn't offered again (10-24). With ``db``, a
    line's id is the one Thirties' id table follows (item_ids.py), else the old hash."""
    from thirties_core.joplin_engine import item_id
    followed: List[str] = []
    if db is not None and note and note.get("id"):
        try:
            from thirties_core.item_ids import ItemIds
            followed = ItemIds(db).ids_for(note)
        except Exception:
            followed = []
    from thirties_core.item_ids import checklist_lines
    by_line = dict(enumerate(followed)) if len(followed) == len(checklist_lines((note or {}).get("body"))) else {}
    out, seen, k = [], {}, -1
    for text, ticked in note_items(note):
        k += 1
        if not ticked:
            n = seen.get(text, 0)
            seen[text] = n + 1
            ticked = (by_line.get(k) or item_id((note or {}).get("id", ""), text, n)) in done_ids
        out.append((text, ticked))
    return out


def group_items(note: Optional[Dict[str, Any]], name: str) -> Optional[List[str]]:
    """The items nested under the item named ``name`` (open or ticked), or None if there's no such item."""
    lines = ((note or {}).get("body") or "").splitlines()
    want = name.strip().lower()
    for i, line in enumerate(lines):
        m = CHECKBOX_REGEX.match(line) or DONE_CHECKBOX_REGEX.match(line)
        if not m or m.group(2).strip().lower() != want:
            continue
        width = len(m.group(1).replace("\t", "    "))
        children = []
        for child in lines[i + 1:]:
            c = CHECKBOX_REGEX.match(child) or DONE_CHECKBOX_REGEX.match(child)
            if c and len(c.group(1).replace("\t", "    ")) > width:
                children.append(c.group(2).strip())
            elif c or child.strip():
                break
        return children
    return None


def checkbox_info(line: str) -> Optional[Tuple[int, bool, str]]:
    """(indent width, ticked, words) of a checklist line, else None."""
    m = CHECKBOX_REGEX.match(line)
    done = False
    if not m:
        m = DONE_CHECKBOX_REGEX.match(line)
        done = bool(m)
    if not m:
        return None
    return len(m.group(1).replace("\t", "    ")), done, m.group(2).strip()


def parent_line_index(lines: List[str], i: int) -> Optional[int]:
    """Parent checklist index for line i, or None."""
    me = checkbox_info(lines[i])
    if me is None or me[0] == 0:
        return None
    for k in range(i - 1, -1, -1):
        b = checkbox_info(lines[k])
        if b is not None and b[0] < me[0]:
            return k
        if b is None and lines[k].strip():
            return None
    return None


def child_lines(lines: List[str], p: int) -> List[Tuple[int, bool, str]]:
    """The checklist lines nested under line ``p`` as (line index, ticked, words)."""
    top = checkbox_info(lines[p])
    out: List[Tuple[int, bool, str]] = []
    for k in range(p + 1, len(lines)):
        b = checkbox_info(lines[k])
        if b is not None and top is not None and b[0] > top[0]:
            out.append((k, b[1], b[2]))
        elif b is not None or lines[k].strip():
            break
    return out


def agent_line_op(note_id: str, lines: List[str], i: int, verb: str, **fields: Any) -> Dict[str, Any]:
    """Build an ``agent_edit`` op in the dialect accepted by both JoplinWriter and StagingWriter."""
    op: Dict[str, Any] = {"op": "agent_edit", "verb": verb, "note_id": note_id, "title": "",
                          "line_index": i, "line": i + 1, "_expect": lines[i]}
    op.update(fields)
    return op


def find_open_child(body: str, titles: Sequence[str], *, match_step_key: bool = False
                    ) -> Optional[Tuple[int, int, str]]:
    """(line index, parent line index, parent line) for the first open nested checklist line matching any of
    ``titles`` (case-insensitive, plus optional step-key fallback for timed routine steps); else None."""
    wanted = [str(t).strip().lower() for t in titles if str(t or "").strip()]
    if not wanted:
        return None
    lines = (body or "").split("\n")
    for w in wanted:
        for i, line in enumerate(lines):
            b = checkbox_info(line)
            if b is not None and not b[1] and b[2].lower() == w:
                p = parent_line_index(lines, i)
                if p is not None:
                    return (i, p, lines[p])
    if match_step_key:
        from thirties_core.step_times import key as step_key
        wanted_keys = [step_key(t) for t in titles if str(t or "").strip()]
        for wk in wanted_keys:
            if not wk:
                continue
            for i, line in enumerate(lines):
                b = checkbox_info(line)
                if b is not None and not b[1] and step_key(b[2]) == wk:
                    p = parent_line_index(lines, i)
                    if p is not None:
                        return (i, p, lines[p])
    return None


def skipped_child_op(note_id: str, body: str, line_idx: int) -> Optional[Dict[str, Any]]:
    """Edit op marking an open child line ``- [x] <words> - skipped``, or None if already ticked/absent."""
    lines = (body or "").split("\n")
    b = checkbox_info(lines[line_idx]) if 0 <= line_idx < len(lines) else None
    if b is None or b[1]:
        return None
    indent = lines[line_idx][:len(lines[line_idx]) - len(lines[line_idx].lstrip())]
    return agent_line_op(note_id, lines, line_idx, "edit_line", text=f"{indent}- [x] {b[2]}{SKIPPED_MARK}")


def close_parent_op(note_id: str, body: str, parent_idx: int, parent_line: str
                    ) -> Optional[Tuple[Dict[str, Any], str]]:
    """When every child under ``parent_idx`` is done or skipped (with at least one done), return
    ``(tick_line op, parent title)``; else None."""
    lines = (body or "").split("\n")
    if not (0 <= parent_idx < len(lines)) or lines[parent_idx] != parent_line:
        return None
    top = checkbox_info(lines[parent_idx])
    kids = child_lines(lines, parent_idx)
    if top is None or top[1] or not kids or not all(done for _, done, _ in kids):
        return None
    if not any(not text.lower().endswith(SKIPPED_MARK.strip().lower()) for _, _, text in kids):
        return None
    return agent_line_op(note_id, lines, parent_idx, "tick_line"), top[2]


def notes_with_role(roles: Dict[str, Dict[str, str]], notes: List[Dict[str, Any]], role: str) -> List[Dict[str, Any]]:
    return [n for n in notes if (roles.get(n["id"]) or {}).get("role") == role]


class TodayLinks:
    """Which Today item came from which home item (keyed by the Today item's text)."""

    def __init__(self, db: StateDatabase) -> None:
        self.db = db
        with db._get_connection() as conn:
            conn.executescript(_SCHEMA)

    def link(self, today_title: str, home: TaskItem, *, updated_at: Optional[str] = None) -> None:
        with self.db._get_connection() as conn:
            conn.execute("""
            INSERT INTO today_links (today_title, home_id, home_note_id, home_title, updated_at) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(today_title) DO UPDATE SET home_id = excluded.home_id, home_note_id = excluded.home_note_id,
                home_title = excluded.home_title, updated_at = excluded.updated_at
            """, (today_title.strip().lower(), home.id, home.parent_note_id or home.id, home.title,
                  updated_at or utc_now_iso()))

    def unlink(self, today_title: str) -> None:
        with self.db._get_connection() as conn:
            conn.execute("DELETE FROM today_links WHERE today_title = ?", (today_title.strip().lower(),))

    def home_of(self, today_title: str) -> Optional[Dict[str, str]]:
        with self.db._get_connection() as conn:
            row = conn.execute("SELECT * FROM today_links WHERE today_title = ?",
                               (today_title.strip().lower(),)).fetchone()
        return dict(row) if row else None

    def today_title_of(self, home_id: str) -> Optional[str]:
        with self.db._get_connection() as conn:
            row = conn.execute("SELECT today_title FROM today_links WHERE home_id = ?", (home_id,)).fetchone()
        return row["today_title"] if row else None

    def all(self) -> List[Dict[str, str]]:
        with self.db._get_connection() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM today_links").fetchall()]

    # sync: last write wins
    def all_records(self) -> List[Dict[str, Any]]:
        return self.all()

    def merge_record(self, record: Dict[str, Any]) -> bool:
        with self.db._get_connection() as conn:
            row = conn.execute("SELECT updated_at FROM today_links WHERE today_title = ?",
                               (record["today_title"],)).fetchone()
            if row and row["updated_at"] >= record["updated_at"]:
                return False
            conn.execute("INSERT OR REPLACE INTO today_links (today_title, home_id, home_note_id, home_title, updated_at)"
                         " VALUES (?, ?, ?, ?, ?)", (record["today_title"], record["home_id"],
                                                     record.get("home_note_id", ""), record.get("home_title", ""),
                                                     record["updated_at"]))
        return True


__all__ = ["TodayLinks", "note_items", "notes_with_role"]
