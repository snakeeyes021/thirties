"""Gemini's tools: plain verbs over Thirties' own data layer, with a journal and a one-step undo.

No meaning checks and no rewrites: a verb does what it's told, or says plainly why it couldn't (a line that isn't
there any more, Joplin not reachable). Three safety rails only, none of them a judgement:

- every write is appended to the journal (kept beside Gemini's workspace, not in it), with what was there before;
- ``undo_last`` takes the last write back, only if nothing has changed it since;
- a whole note is never deleted, a note's last line is never removed, and routine notes are never written (they
  are reset by Thirties each morning).

A list write goes the way every other write of Thirties' goes (``JoplinWriter.submit``): through the same checks,
written now when Joplin is up, else kept in the outbox and written when it's back (``apply_edit`` works the change
out again then, on the note as it is). What Gemini is sent goes through the privacy shield, as every other cloud
call does; what it sends back has the shield's placeholders turned back into the real words.

Notes are addressed by id or exact title, lines by their 1-based number in ``read_lists``; a write may also give
the line's current text (``expect``), and then refuses when the line no longer says that.

Every tool of the regular assistant (brains.frontier TOOL_SPECS) is Gemini's too, run through the regular assistant's
own dispatcher; where one has the same name as a tool of Gemini's own, Gemini's own is kept.

``query_state`` reads the app's state database with one SELECT, on a read-only connection where sqlite itself
refuses anything else; ``describe_state`` lists its tables and columns. Their rows go through the shield like
everything else, cell by cell, before a long cell is cut, and a note set to be ignored never shows in them.

Gemini's own notes (state.md and history/<YYYY-MM-DD>.md in its workspace) are read and written with
``open_notes`` and ``save_notes``, the only files it can reach: those two names and nothing else, never through a link.
They are Gemini's own words, not the person's data: not journaled, not counted as a write.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_BOX_RE = re.compile(r"^(\s*)([-*+])\s+\[([ xX])\]\s?(.*)$")
_BULLET_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_NUMBERED_RE = re.compile(r"^(\s*)(\d+[.)])\s+(.*)$")
_MARKUP_START_RE = re.compile(r"^\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s)")


class ToolError(Exception):
    """A verb that couldn't do its job: the reason is returned to Gemini unchanged."""


# --- the journal ---

class Journal:
    """Append-only: one JSON object per line. An undo is another line ({"undo": <id>}), never a rewrite."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def entries(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def append(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        entry = {"id": uuid.uuid4().hex[:12], "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 **entry}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        return entry

    def last_write(self) -> Optional[Dict[str, Any]]:
        """The newest write not undone yet."""
        rows = self.entries()
        undone = {r["undo"] for r in rows if "undo" in r}
        for row in reversed(rows):
            if "undo" not in row and row.get("id") not in undone and row.get("kind") in ("note", "plan"):
                return row
        return None


# --- line helpers (pure) ---

def _lines(body: str) -> Tuple[List[str], bool]:
    return body.split("\n") if body else [], body.endswith("\n")


def _join(lines: List[str]) -> str:
    return "\n".join(lines)


def _pick(lines: List[str], line: Any, expect: Optional[str]) -> int:
    """The 0-based index of a 1-based line number, checked against ``expect`` when given."""
    try:
        n = int(line)
    except (TypeError, ValueError):
        raise ToolError(f"line must be a line number, got {line!r}.")
    if not 1 <= n <= len(lines):
        raise ToolError(f"The note has {len(lines)} lines; there's no line {n}.")
    if expect is not None and _plain(expect) not in (_plain(lines[n - 1]), _shown(_plain(lines[n - 1]))):
        raise ToolError(f"Line {n} now reads {lines[n - 1]!r}, not {expect!r}. Read the lists again.")
    return n - 1


def _shown(text: str) -> str:
    """A line as Gemini was shown it (the privacy shield's version)."""
    from thirties_core.privacy import SHIELD
    return SHIELD.redact(text)


def _plain(text: str) -> str:
    """A line's words: no indent, bullet or box, for comparing with what Gemini expects."""
    text = str(text or "")
    for rx, group in ((_BOX_RE, 4), (_BULLET_RE, 3), (_NUMBERED_RE, 3)):
        m = rx.match(text)
        if m:
            return m.group(group).strip()
    return text.strip()


def tick(text: str, on: bool) -> Optional[str]:
    m = _BOX_RE.match(text)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)} [{'x' if on else ' '}] {m.group(4)}".rstrip()


def _indent_of(text: str) -> str:
    return re.match(r"^\s*", text).group(0)


def _indent_unit(lines: List[str]) -> str:
    for line in lines:
        ind = _indent_of(line)
        if ind and line.strip():
            return "\t" if ind.startswith("\t") else ind
    return "    "


def _meridiem(text: str) -> str:
    """A bare "HH:MM" is a 24-hour time (the tools read times out that way): "13:50" -> "1:50 PM"."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text)
    if not m or not (0 <= int(m.group(1)) <= 23):
        return text
    hour = int(m.group(1))
    return f"{hour % 12 or 12}:{m.group(2)} {'AM' if hour < 12 else 'PM'}"


def new_line(text: str, indent: str = "", checkbox: bool = True) -> str:
    """The line to write: as given when it already has markup, else a to-do (or a plain bullet)."""
    text = str(text).rstrip("\n")
    if "\n" in text:
        raise ToolError("One line at a time: the text has a line break.")
    if _MARKUP_START_RE.match(text):
        return indent + text.lstrip()
    return f"{indent}- [ ] {text.strip()}" if checkbox else f"{indent}- {text.strip()}"


# --- one change to a note, worked out on its body (now, or later from the outbox) ---

def _change(verb: str, lines: List[str], i: int, op: Dict[str, Any]) -> List[str]:
    """``lines`` with the change made at index ``i`` (for add_line: the line it goes after, -1 for the top)."""
    if verb == "add_line":
        indent = _indent_of(lines[i]) if i >= 0 and not lines[i].lstrip().startswith("#") else ""
        if op.get("nested") and i >= 0:
            indent += _indent_unit(lines)
        lines.insert(i + 1, new_line(op["text"], indent, op.get("checkbox", True)))
    elif verb in ("tick_line", "untick_line"):
        changed = tick(lines[i], verb == "tick_line")
        if changed is None:
            raise ToolError(f"Line {i + 1} has no checkbox: {lines[i]!r}.")
        lines[i] = changed
    elif verb == "edit_line":
        text, old = str(op["text"]), lines[i]
        if "\n" in text:
            raise ToolError("One line at a time: the text has a line break.")
        if _MARKUP_START_RE.match(text):
            lines[i] = _indent_of(old) + text.lstrip()
        else:  # the words change; the indent, bullet and box stay
            m = _BOX_RE.match(old)
            b = _BULLET_RE.match(old) or _NUMBERED_RE.match(old)
            if m:
                lines[i] = f"{m.group(1)}{m.group(2)} [{m.group(3)}] {text.strip()}"
            elif b:
                lines[i] = f"{b.group(1)}{b.group(2)} {text.strip()}"
            else:
                lines[i] = _indent_of(old) + text.strip()
    elif verb == "remove_line":
        del lines[i]
    else:
        raise ToolError(f"unknown change {verb!r}")
    if not any(line.strip() for line in lines):
        raise ToolError("That would leave the note empty; a whole note is never cleared.")
    return lines


def _end(lines: List[str]) -> int:
    """The last line with words on it (-1 for an empty note): where a line added at the end goes after."""
    anchor = len(lines) - 1
    while anchor >= 0 and not lines[anchor].strip():
        anchor -= 1
    return anchor


def _found(lines: List[str], number: Any, text: Optional[str]) -> int:
    """Where the line the change was worked out for is now: at its number if it still says the same, else the one
    line that says it (a line added above it meanwhile)."""
    n = int(number)
    if 1 <= n <= len(lines) and lines[n - 1] == text:
        return n - 1
    same = [k for k, line in enumerate(lines) if line == text]
    if len(same) == 1:
        return same[0]
    raise ToolError("the line isn't there any more")


def apply_edit(op: Dict[str, Any], body: str) -> Optional[str]:
    """A list write of Gemini's (an "agent_edit" change, as the outbox keeps it) made on ``body``, the note as it is
    when the change is written: the new body, or None when the line it was for isn't there any more."""
    lines = _lines(body)[0]
    verb = op.get("verb")
    try:
        if verb == "add_line":
            after = op.get("after_line")
            i = _end(lines) if after is None else -1 if int(after) == 0 else _found(lines, after, op.get("_anchor"))
        else:
            i = _found(lines, op.get("line"), op.get("_expect"))
        return _join(_change(str(verb), list(lines), i, op))
    except (ToolError, KeyError, TypeError, ValueError):
        return None


# --- the privacy shield on what goes to Gemini and what comes back (privacy.py) ---

def _walk(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_walk(v, fn) for v in value]
    if isinstance(value, dict):
        return {k: _walk(v, fn) for k, v in value.items()}
    return value


def shielded(value: Any) -> Any:
    """What a tool returns, as it may go to the cloud: every text through the shield (counts logged, never values)."""
    from thirties_core.privacy import SHIELD, log_counts
    counts: Dict[str, int] = {}
    out = _walk(value, lambda s: SHIELD.redact(s, counts))
    log_counts(counts)
    return out


def restored(value: Any) -> Any:
    """What Gemini sent, with the shield's placeholders turned back into the real words before anything acts on it."""
    from thirties_core.privacy import SHIELD
    return _walk(value, SHIELD.restore)


# --- the tools ---

READ_TOOLS = ("read_lists", "read_calendar", "read_plan", "now")
LIST_WRITE_TOOLS = ("add_line", "tick_line", "untick_line", "edit_line", "remove_line", "confirm_change")
WRITE_TOOLS = LIST_WRITE_TOOLS + ("set_plan",)
# Notes written by Gemini for itself, never journaled or counted as a write, and left out of the privacy shield
# both ways (Gemini only ever saw shielded text, so its notes hold nothing else)
NOTES_TOOLS = ("open_notes", "save_notes")
DATA_TOOLS = ("describe_state", "query_state")  # the state database, read only
OWN_TOOLS = READ_TOOLS + WRITE_TOOLS + NOTES_TOOLS + DATA_TOOLS  # the tool server's own list (tools_server.TOOLS)


def regular_split(specs: List[Dict[str, Any]]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """(the regular tools Gemini gets, the ones left out): every tool in ``specs``, in their order, except one with
    the name of a tool of Gemini's own, which keeps its own (one name, one tool)."""
    names = [str(s.get("name") or "") for s in specs if s.get("name")]
    kept = tuple(n for n in dict.fromkeys(names) if n not in OWN_TOOLS)
    return kept, tuple(n for n in dict.fromkeys(names) if n in OWN_TOOLS)


def _regular_specs() -> List[Dict[str, Any]]:
    from thirties_core.brains.frontier import TOOL_SPECS
    return list(TOOL_SPECS)


def _regular_read_only() -> frozenset:
    from thirties_core.plan_tools import READ_ONLY_TOOLS
    return frozenset(READ_ONLY_TOOLS)


# The regular assistant's own tools, run through its own dispatcher (route.run_regular), with its own descriptions:
# all of them, as the regular assistant has them
REGULAR_TOOLS, REGULAR_SKIPPED = regular_split(_regular_specs())
# the ones that change something: all but those the regular code itself counts as read-only (plan_tools)
REGULAR_WRITE = tuple(n for n in REGULAR_TOOLS if n not in _regular_read_only())
REGULAR_TOOLS_FILE = "regular_tools.json"  # beside the tool server, which can't import the app


def regular_tool_schemas(specs: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """The regular tools as the tool server lists them: each one's own description and parameters (brains.frontier
    TOOL_SPECS, or ``specs``), every parameter a string, as the regular assistant passes them."""
    specs = _regular_specs() if specs is None else specs
    kept, _ = regular_split(specs)
    out, seen = [], set()
    for spec in specs:
        name = spec.get("name")
        if name not in kept or name in seen:
            continue
        seen.add(name)
        props = {k: {"type": "string", "description": str(v)} for k, v in (spec.get("parameters") or {}).items()}
        schema = {"type": "object", "properties": props}
        if spec.get("required"):
            schema["required"] = list(spec["required"])
        out.append({"name": name, "description": spec.get("description", ""), "inputSchema": schema})
    return out


# --- Gemini's notes ---

STATE_NOTE = "state.md"
_HISTORY_NOTE_RE = re.compile(r"history/([0-9]{4}-[0-9]{2}-[0-9]{2})\.md")
NOTES_ONLY = "Only two kinds of note exist here: state.md and history/YYYY-MM-DD.md."


def notes_path(folder: Path, file: Any) -> Path:
    """A note's place in the model's folder: "state.md" or "history/YYYY-MM-DD.md" (a real date), and
    nothing else. A link in the way (in place of the note or of history/) is refused, wherever it points."""
    name = file if isinstance(file, str) else ""
    day = _HISTORY_NOTE_RE.fullmatch(name)
    if name != STATE_NOTE and day is None:
        raise ToolError(NOTES_ONLY)
    if day is not None:
        try:
            date.fromisoformat(day.group(1))
        except ValueError:
            raise ToolError(f"{day.group(1)} isn't a date. {NOTES_ONLY}") from None
    root = Path(os.path.realpath(folder))
    path = root / name
    for part in (path.parent, path):
        if part != root and os.path.islink(part):
            raise ToolError(f"{name} can't be used: it's a link.")
    return path


def read_note(folder: Path, file: Any) -> Dict[str, Any]:
    path = notes_path(folder, file)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {"file": file, "exists": False, "text": "", "note": "No such note yet."}
    except OSError as e:
        raise ToolError(f"{file} couldn't be read ({e.strerror}).") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ToolError(f"{file} isn't a note.")
    with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
        return {"file": file, "exists": True, "text": f.read()}


def write_note(folder: Path, file: Any, text: Any) -> Dict[str, Any]:
    """The whole note replaced by ``text``, atomically (a new 0600 file moved into place); history/ made 0700."""
    if not isinstance(text, str):
        raise ToolError("text is the note's whole new text.")
    path = notes_path(folder, file)
    if path.parent != Path(os.path.realpath(folder)):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if os.path.islink(path.parent) or not path.parent.is_dir():
            raise ToolError(f"{file} can't be written here.")
        os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")  # mkstemp makes it 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise ToolError(f"{file} couldn't be written ({e.strerror}).") from None
    return {"file": file, "written": True, "characters": len(text)}


# --- the state database, read only (query_state, describe_state) ---

QUERY_ROWS = 200  # rows back at most: a narrower query (WHERE, LIMIT) shows the rest
QUERY_CELL = 2000  # characters of one cell at most
QUERY_SECONDS = 5.0  # a query running longer is stopped (the bridge waits on it)
QUERY_VALUE_BYTES = 8_000_000  # sqlite's own cap on one value, so a made-up giant value can't fill the memory
# Never read by these tools: this device's own settings, where a password kept off the keyring falls back to
# (settings.py "secret:" keys) and where the shield keeps its list of private lines (backlog.PRIVATE_KEY)
# Closed to query_state: the device's own settings, and the tables that keep old copies of list text by no note id
# (the write queue's operations, item facts, the plan's change log), which a filter by note couldn't clean
HIDDEN_TABLES = frozenset({"local_settings", "joplin_outbox", "item_facts", "plan_changes"})
# What a query may read besides the app's own tables: the schema, and sqlite's JSON helpers for the JSON columns.
# Nothing else, so none of sqlite's built-in views of the raw file (sqlite_dbpage) reads round the hidden tables.
SQLITE_READABLE = frozenset({"sqlite_master", "sqlite_schema", "sqlite_temp_master", "json_each", "json_tree"})
_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                              sqlite3.SQLITE_RECURSIVE})
NO_RECORDS = "The app's own records can't be read right now, so the lists and its data aren't available."
ONE_SELECT = "query_state runs one SELECT (or WITH ... SELECT) and nothing else."


def _readonly_connection(db_path: Any, ignored: Iterable[str] = ()) -> Tuple[sqlite3.Connection, frozenset]:
    """The state database opened read-only (sqlite's own mode=ro, and query_only on top), with the rows of the
    notes set to be ignored taken out first (_leave_out_ignored). Returns it, and the tables that stand in for
    their own copy in main (only to be read by their plain name)."""
    path = Path(db_path) if db_path else None
    if path is None or not path.is_file():
        raise ToolError("The app's data isn't available here.")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0, isolation_level=None)
    try:
        covered = _leave_out_ignored(conn, ignored)
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error as e:
        conn.close()
        raise ToolError(f"The app's data couldn't be read: {e}") from None
    return conn, covered


def _app_tables(conn: sqlite3.Connection) -> List[str]:
    """The app's own tables and views, the hidden ones left out."""
    names = [r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type IN ('table', 'view') "
                                         "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return [n for n in names if n.lower() not in HIDDEN_TABLES]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _leave_out_ignored(conn: sqlite3.Connection, ignored: Iterable[str]) -> frozenset:
    """Each table that can hold a row of a note set to be ignored gets a TEMP TABLE of the same name: its rows
    without those. A plain name in a query finds the temp table first (sqlite's temp schema comes before main),
    and the authorizer refuses main.<table> itself. Which tables, from the schema as it is now: every column
    named note_id or *_note_id, and task_id (a note's own id, or the item id of one of its lines, item_ids); in
    list_roles a row whose role is ignore; in sync_meta a value that is one of those ids.

    Copies, not views: a read through a view reaches sqlite's authorizer exactly like a read through a WITH table
    of the same name, so a view's base table couldn't be kept closed to a query that names it in its own WITH."""
    ids = sorted({str(i) for i in ignored if i})
    if not ids:
        return frozenset()
    tables = _app_tables(conn)
    conn.execute("CREATE TEMP TABLE _ignored_keys (id TEXT PRIMARY KEY)")
    conn.executemany("INSERT OR IGNORE INTO temp._ignored_keys (id) VALUES (?)", [(i,) for i in ids])
    if "item_ids" in tables:  # the ids of their lines, as task ids carry them
        conn.execute("INSERT OR IGNORE INTO temp._ignored_keys (id) SELECT id FROM main.item_ids "
                     "WHERE note_id IN (SELECT id FROM temp._ignored_keys)")
    out_of_reach = "(SELECT id FROM temp._ignored_keys)"
    covered = set()
    for name in tables:
        if conn.execute("SELECT type FROM main.sqlite_master WHERE name = ?", (name,)).fetchone()[0] != "table":
            continue
        columns = [r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?)", (name,))]
        keep = [f"({_quoted(c)} IS NULL OR {_quoted(c)} NOT IN {out_of_reach})" for c in columns
                if c.lower() in ("note_id", "task_id") or c.lower().endswith("_note_id")]
        if name.lower() == "list_roles" and "role" in columns:
            keep.append("role IS NOT 'ignore'")
        if name.lower() == "sync_meta" and "value" in columns:
            keep.append(f"(value IS NULL OR value NOT IN {out_of_reach})")
        if name.lower() == "spans" and "data" in columns:  # a plan item whose record names one of those ids
            keep.append("(data IS NULL OR NOT EXISTS (SELECT 1 FROM temp._ignored_keys k WHERE instr(data, k.id) > 0))")
        if keep:
            conn.execute(f"CREATE TEMP TABLE {_quoted(name)} AS SELECT * FROM main.{_quoted(name)} WHERE "
                         + " AND ".join(keep))
            covered.add(name.lower())
    conn.execute("DROP TABLE temp._ignored_keys")
    return frozenset(covered)


def _cell(value: Any) -> Any:
    """One cell as it goes back: through the shield, then cut to QUERY_CELL characters. JSON text (spans.data and
    many others) is read as JSON first, so the shield sees the words themselves, never their escaped form; and the
    shield runs before the cut, so a cut can't leave part of a private line where the shield no longer finds it."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    if not isinstance(value, str):
        return value  # a number or NULL
    text = value
    data: Any = None
    if text.lstrip()[:1] in "{[\"":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    if isinstance(data, (dict, list, str)):
        text = json.dumps(shielded(data), ensure_ascii=False)
    else:
        text = shielded(text)
    if len(text) > QUERY_CELL:
        kept = text[:QUERY_CELL]
        text = kept + f"… (shortened from {len(text)})"
    return text


def query_state(db_path: Any, sql: Any, ignored: Iterable[str] = ()) -> Dict[str, Any]:
    """One SELECT on the state database: the header and the rows (up to QUERY_ROWS, each value shielded and cut).
    Read-only by sqlite itself, not by reading the SQL: the file is opened mode=ro with query_only, an authorizer
    lets only a SELECT's own steps through (no PRAGMA, ATTACH or write of any kind) and reads of the app's own
    tables, sqlite3 runs one statement at a time, and a query is stopped after QUERY_SECONDS. The rows of the
    notes in ``ignored`` (ids) are never in what it reads (_leave_out_ignored)."""
    if not isinstance(sql, str) or not sql.strip():
        raise ToolError("sql is one SELECT statement, as text.")
    refused: List[str] = []

    def authorize(action: int, arg1: Any, arg2: Any, db_name: Any, source: Any) -> int:
        if action not in _ALLOWED_ACTIONS:
            refused.append(ONE_SELECT)
            return sqlite3.SQLITE_DENY
        table = str(arg1 or "").lower()
        # a read of no column (count(*)) of a name not in the schema is of the query's own WITH table, whose own
        # reads are checked here too; a hidden table is refused even that
        if action == sqlite3.SQLITE_READ and (table in HIDDEN_TABLES or (table not in readable and arg2 != "")):
            refused.append(f"The table {arg1} isn't open to query_state.")
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ and db_name == "main" and table in covered:  # round the copy: refused
            refused.append(f"main.{arg1} isn't open to query_state: read it as {arg1}.")
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    deadline = time.monotonic() + QUERY_SECONDS
    conn, covered = _readonly_connection(db_path, ignored)
    try:
        try:
            readable = {n.lower() for n in _app_tables(conn)} | SQLITE_READABLE
        except sqlite3.Error as e:
            raise ToolError(f"The app's data couldn't be read: {e}") from None
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, QUERY_VALUE_BYTES)
        conn.set_authorizer(authorize)
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        try:
            cur = conn.execute(sql)
            if cur.description is None:
                raise ToolError(ONE_SELECT)
            columns = [d[0] for d in cur.description]
            rows: List[List[Any]] = []
            more = False
            for row in cur:
                if len(rows) == QUERY_ROWS:
                    more = True
                    break
                rows.append([_cell(v) for v in row])
        except (sqlite3.Warning, sqlite3.ProgrammingError) as e:  # more than one statement (sqlite3's own check)
            raise ToolError(f"{ONE_SELECT} ({e})") from None
        except sqlite3.Error as e:
            if time.monotonic() > deadline:
                raise ToolError(f"The query ran over {QUERY_SECONDS:g} seconds and was stopped.") from None
            if refused:
                raise ToolError(refused[0]) from None
            raise ToolError(f"The query didn't run: {e}") from None
    finally:
        conn.close()
    out: Dict[str, Any] = {"columns": columns, "rows": rows}
    if more:
        out["more_rows"] = f"Only the first {QUERY_ROWS} rows are here: narrow the query to see the rest."
    return out


def describe_state(db_path: Any) -> Dict[str, Any]:
    """The state database's tables and columns, for writing a query_state query (the hidden tables left out)."""
    conn, _ = _readonly_connection(db_path)
    try:
        tables = []
        for name in _app_tables(conn):
            cols = [f"{c} {t}".strip() for c, t in conn.execute("SELECT name, type FROM pragma_table_info(?)",
                                                                  (name,))]
            tables.append({"table": name, "columns": cols})
    except sqlite3.Error as e:
        raise ToolError(f"The app's data couldn't be read: {e}") from None
    finally:
        conn.close()
    return {"tables": tables,
            "note": "Text columns that hold JSON (spans.data and others) come back as JSON text; sqlite's JSON "
                    "functions work on them (json_extract, json_each). Times stored as *_utc are UTC."}


class AgentTools:
    """The verbs, bound to one person's data: the scheduler (state database and config), the Joplin reader and a
    writer, the day the conversation is on, and the workspace's journal; and Gemini's notes folder (its workspace)."""

    def __init__(self, scheduler, joplin_engine, writer_factory: Callable[[], Any], journal: Journal,
                 day: Callable[[], date], on_change: Optional[Callable[[], None]] = None,
                 on_plan_set: Optional[Callable[[date], None]] = None,
                 regular: Optional[Callable[[str, Dict[str, Any]], str]] = None,
                 notes_dir: Optional[Path] = None) -> None:
        self.scheduler = scheduler
        self.notes_dir = notes_dir
        self._regular = regular  # the regular assistant's dispatcher for REGULAR_TOOLS (route.run_regular)
        self.joplin = joplin_engine
        self._writer_factory = writer_factory
        self.journal = journal
        self._day = day
        self._on_change = on_change
        self._on_plan_set = on_plan_set  # a day's plan was set (route.py: the morning counts as done)
        self.writes = 0  # this session's writes (route.py refreshes the views when any were made)
        self.turn = ""  # the user's turn these calls answer, as every write of a turn records it (current_turn)
        self.turn_id = ""  # that turn's own id (route.py sets a fresh one each turn): held changes key on it
        self._own_turn = None

    def own_turn(self):
        """This turn's record for own_text.py: its id, the user's words, the workspace; one per turn id."""
        from thirties_core.agent_mode.own_text import AgentTurn
        if self._own_turn is None or self._own_turn.id != self.turn_id:
            self._own_turn = AgentTurn(self.turn_id, self.turn, self.notes_dir)
        return self._own_turn

    def changed_own(self) -> List[str]:
        """Return confirmed modifications to user-authored entries during this turn for the reply footer."""
        return list(self._own_turn.changed) if self._own_turn is not None else []

    # --- the dispatcher (what the MCP bridge calls) ---

    def call(self, name: str, args: Optional[Dict[str, Any]] = None) -> str:
        """One tool call from Gemini (the bridge's thread): its arguments with the real words back in, and its
        result as it goes back to the cloud, through the privacy shield. Gemini's own notes are the exception both
        ways: kept as Gemini wrote them (NOTES_TOOLS)."""
        notes = name in NOTES_TOOLS
        args = dict(args or {}) if notes else restored(dict(args or {}))
        fn = getattr(self, f"t_{name}", None) if name in OWN_TOOLS else None  # its own tool first, by name
        if fn is None and name in REGULAR_TOOLS and self._regular is not None:
            def fn(**a):  # its own dispatcher, its own text back
                return {"result": self._regular(name, a)}
        if fn is None:
            return json.dumps({"error": f"no tool named {name!r}"})
        from thirties_core.joplin_writeback import current_turn
        from thirties_core.agent_mode.own_text import agent_turn
        token = current_turn.set(self.turn)  # the bridge's thread doesn't carry the turn's context
        own = agent_turn.set(self.own_turn())  # its writes to the person's own text are held (own_text.py)
        try:
            result = fn(**args)
        except ToolError as e:
            return json.dumps(shielded({"error": str(e)}), ensure_ascii=False)
        except TypeError as e:
            return json.dumps(shielded({"error": f"bad arguments for {name}: {e}"}), ensure_ascii=False)
        except Exception as e:  # never take the bridge down: say what broke
            logger.exception("Agent tool %s failed", name)
            return json.dumps(shielded({"error": f"{name} failed: {e}"}), ensure_ascii=False)
        finally:
            current_turn.reset(token)
            agent_turn.reset(own)
        if name in WRITE_TOOLS + REGULAR_WRITE:
            self.writes += 1
            if self._on_change is not None:
                try:
                    self._on_change()
                except Exception as e:
                    logger.warning("Refreshing after a write from Gemini failed: %s", e)
        return json.dumps(result if notes else shielded(result), ensure_ascii=False)

    # --- Gemini's notes ---

    def _notes_folder(self) -> Path:
        if self.notes_dir is None:
            raise ToolError("Your notes aren't available right now.")
        return Path(self.notes_dir)

    def t_open_notes(self, file: str) -> Dict[str, Any]:
        return read_note(self._notes_folder(), file)

    def t_save_notes(self, file: str, text: str) -> Dict[str, Any]:
        return write_note(self._notes_folder(), file, text)

    # --- the state database, read only ---

    def _db_path(self) -> Any:
        db = getattr(self.scheduler, "state_db", None) if self.scheduler is not None else None
        return getattr(db, "db_path", None)

    def t_describe_state(self) -> Dict[str, Any]:
        return describe_state(self._db_path())

    def t_query_state(self, sql: str) -> Dict[str, Any]:
        ignored = self._ignored()
        if ignored is None:
            raise ToolError(NO_RECORDS)
        return query_state(self._db_path(), sql, ignored=ignored)

    # --- lists ---

    def _notes(self) -> List[Dict[str, Any]]:
        """The person's notes as the app reads them: a note set to be ignored is never read, shown or written, as
        on the usual path (backlog.load_backlog)."""
        if self.joplin is None:
            raise ToolError("No lists are connected.")
        ignored = self._ignored()
        if ignored is None:  # which notes are off limits is unknown: none are shown (closed, never open)
            raise ToolError(NO_RECORDS)
        return [n for n in self.joplin.fetch_active_notes() or [] if n.get("id") not in ignored]

    def _ignored(self) -> Optional[set]:
        """The ids of the notes the person set to be ignored (lists.ListCatalog), or None when the app's records
        can't be read: then nothing from the lists or the data is handed over."""
        if self.scheduler is None:
            return None
        from thirties_core.lists import ListCatalog
        try:
            roles = ListCatalog(self.scheduler.state_db).roles()
        except Exception as e:
            logger.warning("Couldn't read the list roles: %s", e)
            return None
        return {nid for nid, row in roles.items() if row.get("role") == "ignore"}

    def _note(self, note: str) -> Dict[str, Any]:
        notes = self._notes()
        key = str(note or "").strip()
        found = [n for n in notes if n.get("id") == key]
        if not found:
            found = [n for n in notes if str(n.get("title", "")).strip().lower() == key.lower()]
        if not found:
            raise ToolError(f"No list called {note!r}. read_lists shows the notes and their ids.")
        if len(found) > 1:
            raise ToolError(f"More than one list is called {note!r}: use its id ("
                            + ", ".join(n["id"] for n in found) + ").")
        return found[0]

    def t_read_lists(self, note: Optional[str] = None) -> Dict[str, Any]:
        notes = [self._note(note)] if note else self._notes()
        self._learn_private(notes)
        roles = self._roles()
        out = []
        for n in notes:
            body = self._seen_body(n["id"], n.get("body", ""))
            entry = {"id": n["id"], "title": n.get("title", ""), "notebook": n.get("source_notebook", "")}
            if n["id"] in roles:  # what the app has on record for this note (lists.ROLES), never a guess made here
                entry["role"] = roles[n["id"]]
            entry["lines"] = [f"{i}: {line}" for i, line in enumerate(_lines(body)[0], 1)]
            out.append(entry)
        return {"notes": out}

    def _roles(self) -> Dict[str, str]:
        """Each note's role as the app's list catalog has it (lists.ListCatalog), with the app's own meaning of it."""
        from thirties_core.lists import ROLES, ListCatalog
        if self.scheduler is None:
            return {}
        try:
            return {nid: f"{row['role']}: {ROLES[row['role']]}"
                    for nid, row in ListCatalog(self.scheduler.state_db).roles().items()
                    if row.get("role") in ROLES and row.get("role") != "ignore"}
        except Exception as e:  # the lists are still worth reading without their roles
            logger.warning("Couldn't read the list roles: %s", e)
            return {}

    def _live_body(self, note_id: str, fallback: str) -> str:
        api = getattr(self.joplin, "api_client", None) if self.joplin is not None else None
        try:
            if api is not None and api.ping():
                live = api.get_note(note_id, fields="id,body")
                if live and "body" in live:
                    return live["body"]
        except Exception as e:
            logger.debug("Reading the note live failed: %s", e)
        return fallback

    def _learn_private(self, notes: List[Dict[str, Any]]) -> None:
        """The shield learns which notes are private from this read, as it does from every read of the lists."""
        from thirties_core.backlog import remember_private
        from thirties_core.privacy import SHIELD
        try:
            remember_private(self.scheduler, notes, SHIELD)
        except Exception as e:
            logger.warning("Couldn't note the private lists: %s", e)

    def _waiting(self, note_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Gemini's list writes still in the outbox (Joplin was closed), oldest first."""
        if self.scheduler is None:
            return []
        out = []
        for row in self.scheduler.state_db.outbox_pending():
            try:
                op = json.loads(row["op"])
            except (ValueError, TypeError):
                continue
            if isinstance(op, dict) and op.get("op") == "agent_edit" and note_id in (None, op.get("note_id")):
                out.append(op)
        return out

    def _seen_body(self, note_id: str, fallback: str) -> str:
        """A note as Gemini's next write will see it: the live Joplin text (the cached text while Joplin is closed),
        with its own writes still waiting in the outbox made on it, in order."""
        body = self._live_body(note_id, fallback)
        for op in self._waiting(note_id):
            new = apply_edit(op, body)
            if new is not None:
                body = new
        return body

    def _guard_note(self, note_id: str) -> None:
        if self.scheduler is None:
            return
        from thirties_core.lists import ListCatalog
        if ListCatalog(self.scheduler.state_db).role(note_id) == "routine":
            raise ToolError("That's a routine note: Thirties resets it each morning, so it isn't changed here.")

    def _edit(self, verb: str, note: str, fields: Dict[str, Any], place: Callable[[List[str], Dict], int],
              args: Dict[str, Any]) -> Dict[str, Any]:
        """One list write: worked out on the note as Gemini sees it (``place`` finds where, and records the line's
        words for later), then handed to the writer like any other write: written now, or queued while Joplin is
        closed."""
        target = self._note(note)
        note_id = target["id"]
        self._guard_note(note_id)
        writer = self._writer_factory()
        if writer is None or not getattr(writer, "allowed", False):
            raise ToolError("Thirties isn't allowed to change the lists on this device (Preferences › Tasks).")
        seen = self._seen_body(note_id, target.get("body", ""))
        lines = _lines(seen)[0]
        op = {"op": "agent_edit", "verb": verb, "note_id": note_id, "title": target.get("title", ""), **fields}
        i = place(lines, op)
        after = _join(_change(verb, list(lines), i, op))  # what Gemini meant; a refusal here writes nothing
        op = writer.stamp(op)
        state, msg = writer.submit(op)
        title = target.get("title", "")
        if state == "queued":
            self.journal.append({"kind": "note", "verb": verb, "args": args, "note_id": note_id, "title": title,
                                 "queued": op["_id"], "before": seen, "after": after})
            return {"ok": True, "note": title, "waiting": msg,
                    "lines": [f"{n}: {line}" for n, line in enumerate(_lines(after)[0], 1)]}
        if state != "done":
            raise ToolError(msg or "The change didn't go through.")
        edits = [e for e in getattr(writer, "last_edits", []) if e[0]]
        for nid, ntitle, before, written in edits:
            self.journal.append({"kind": "note", "verb": verb, "args": args, "note_id": nid, "title": ntitle or title,
                                 "before": before, "after": written})
        body = edits[-1][3] if edits else self._live_body(note_id, after)
        return {"ok": True, "note": title, "lines": [f"{n}: {line}" for n, line in enumerate(_lines(body)[0], 1)]}

    @staticmethod
    def _at_line(line: Any, expect: Optional[str]) -> Callable[[List[str], Dict], int]:
        def place(lines: List[str], op: Dict[str, Any]) -> int:
            i = _pick(lines, line, expect)
            op["line"], op["_expect"] = i + 1, lines[i]  # kept so delivery can match the same line later
            return i
        return place

    def t_add_line(self, note: str, text: str, after_line: Optional[int] = None, nested: bool = False,
                   checkbox: bool = True) -> Dict[str, Any]:
        def place(lines: List[str], op: Dict[str, Any]) -> int:
            if after_line is None:
                return _end(lines)
            if int(after_line) == 0:
                return -1
            i = _pick(lines, after_line, None)
            op["_anchor"] = lines[i]
            return i
        new_line(text)  # one line only: refused before anything else
        fields = {"text": str(text), "after_line": None if after_line is None else int(after_line),
                  "nested": bool(nested), "checkbox": bool(checkbox)}
        return self._edit("add_line", note, fields, place, {"text": text, "after_line": after_line,
                                                            "nested": nested})

    def _set_tick(self, verb: str, note: str, line: Any, expect: Optional[str]) -> Dict[str, Any]:
        return self._edit(verb, note, {}, self._at_line(line, expect), {"line": line, "expect": expect})

    def t_tick_line(self, note: str, line: Any, expect: Optional[str] = None) -> Dict[str, Any]:
        return self._set_tick("tick_line", note, line, expect)

    def t_untick_line(self, note: str, line: Any, expect: Optional[str] = None) -> Dict[str, Any]:
        return self._set_tick("untick_line", note, line, expect)

    def t_edit_line(self, note: str, line: Any, text: str, expect: Optional[str] = None) -> Dict[str, Any]:
        if "\n" in str(text):
            raise ToolError("One line at a time: the text has a line break.")
        at_line = self._at_line(line, expect)

        def place(lines: List[str], op: Dict[str, Any]) -> int:
            i = at_line(lines, op)
            if not _MARKUP_START_RE.match(str(text)):  # a private item Gemini saw shortened keeps its detail
                from thirties_core.privacy import SHIELD
                op["text"] = SHIELD.keep_hidden(_plain(lines[i]), str(text))
            return i
        return self._edit("edit_line", note, {"text": str(text)}, place,
                          {"line": line, "text": text, "expect": expect})

    def t_remove_line(self, note: str, line: Any, expect: Optional[str] = None) -> Dict[str, Any]:
        return self._edit("remove_line", note, {}, self._at_line(line, expect), {"line": line, "expect": expect})

    def t_confirm_change(self, id: str, quote: str = "") -> Dict[str, Any]:
        """Write a change to the user's own text that was held (own_text.py): in a later turn than the one that
        proposed it, or now with a quote of their words naming the line."""
        from thirties_core.agent_mode.own_text import CONFIRMED, NEXT_TURN, load_held, log, may_confirm, save_held
        turn = self.own_turn()
        held = load_held(turn)
        key = str(id or "").strip()
        entry = held.get(key)
        if entry is None:
            raise ToolError("No held change has that id: it was already written, or it lapsed (a held change is "
                            "confirmed in the turn after it was shown, or not at all). Propose it again if they want "
                            "it.")
        why = may_confirm(entry, turn, quote)
        if why:
            log(turn, "refused", key, why=why.split(":")[0])
            raise ToolError(why)
        writer = self._writer_factory()
        if writer is None or not getattr(writer, "allowed", False):
            raise ToolError("Thirties isn't allowed to change the lists on this device (Preferences › Tasks).")
        op = writer.stamp({**entry["op"], CONFIRMED: True, NEXT_TURN: entry.get("turn") != turn.id})
        note_id = str(op.get("note_id") or "")
        try:  # the note as it stands, for undoing a change that has to wait for Joplin
            seen = self._seen_body(note_id, self._note(note_id).get("body", "")) if note_id else ""
        except ToolError:
            seen = ""
        state, msg = writer.submit(op)
        if state not in ("done", "queued"):
            raise ToolError(msg or "The change didn't go through.")
        if state == "queued":  # journaled like _edit's waiting writes: undone from the outbox, or reverted later
            after = ""
            if op.get("op") == "agent_edit" and seen:
                try:
                    after = apply_edit(op, seen) or ""
                except Exception:
                    after = ""
            self.journal.append({"kind": "note", "verb": "confirm_change", "args": {"id": key}, "note_id": note_id,
                                 "title": entry.get("note", ""), "queued": op["_id"], "before": seen, "after": after})
        del held[key]
        save_held(turn, held)
        lines = "; ".join(str(x).strip() for x in entry.get("lines") or [])
        label = f"{entry.get('note') or 'a list'}: {lines}" + (f" → {entry['after']}" if entry.get("after") else "")
        turn.changed.append(label)
        log(turn, "written" if state == "done" else "queued", key, how="named" if entry.get("turn") == turn.id
            else "next turn", lines=entry.get("lines"))
        if state == "done":  # journaled like any Agent mode edit, so UNDO_COMMAND reverses it
            for nid, ntitle, before, written in [e for e in getattr(writer, "last_edits", []) if e[0]]:
                self.journal.append({"kind": "note", "verb": "confirm_change", "args": {"id": key},
                                     "note_id": nid, "title": ntitle or entry.get("note", ""), "before": before,
                                     "after": written})
        from thirties_core.agent_mode import UNDO_COMMAND
        return {"ok": True, "written" if state == "done" else "waiting": label,
                "say": f"Tell the user which of their lines changed; {UNDO_COMMAND} takes it back."}

    # --- the day ---

    def _plan(self, day: Optional[str] = None):
        if self.scheduler is None:
            raise ToolError("No day plan here.")
        target = self._day()
        if day:
            try:
                target = date.fromisoformat(str(day))
            except ValueError:
                raise ToolError(f"day must be YYYY-MM-DD, got {day!r}.")
        plan, pending = self.scheduler.build_day_plan(target)
        return plan, pending

    @staticmethod
    def _hhmm(dt: datetime) -> str:
        return dt.strftime("%H:%M")

    @staticmethod
    def _replaceable(s) -> bool:
        """What set_plan replaces: the planned tasks and activities the person (or Gemini) put on the day."""
        from thirties_core.models import SpanStatus
        return (s.source == "user" and s.status == SpanStatus.PLANNED
                and getattr(s.category, "value", s.category) in ("task", "activity"))

    @staticmethod
    def _stays_why(s) -> str:
        """Why set_plan keeps an item as it is, in a few words (only for items it keeps)."""
        kind = getattr(s.category, "value", str(s.category))
        status = getattr(s.status, "value", str(s.status))
        if status != "planned":
            return f"already {status}"
        if kind == "sleep":
            return "the app's own sleep"
        if kind == "work":
            return "work hours"
        if s.source == "routine":
            return "placed by the app from a routine"
        return f"placed by the app ({s.source or kind})"

    def _span_row(self, s) -> Dict[str, Any]:
        row = {"id": s.id, "title": s.title, "start": self._hhmm(s.start_dt), "end": self._hhmm(s.end_dt),
               "length": int((s.end_dt - s.start_dt).total_seconds() // 60),
               "kind": getattr(s.category, "value", str(s.category)), "source": s.source,
               "status": getattr(s.status, "value", str(s.status))}
        if s.start_dt.date() != s.end_dt.date():
            row["ends_next_day"] = True
        if not self._replaceable(s):  # set_plan keeps it as it is: it never goes in set_plan's items
            row["stays"] = self._stays_why(s)
        for key, value in (("note", s.notes), ("task_ref", s.task_id), ("firm", s.is_firm),
                           ("tentative", s.tentative), ("whose", s.whose)):
            if value:
                row[key] = value
        return row

    def t_read_plan(self, day: Optional[str] = None) -> Dict[str, Any]:
        plan, _ = self._plan(day)
        return {"day": plan.target_date.isoformat(), "day_starts": self._hhmm(plan.day_start),
                "items": [self._span_row(s) for s in plan.spans
                          if getattr(s.category, "value", s.category) != "calendar" and not s.shown_only]}

    def t_read_calendar(self, day: Optional[str] = None) -> Dict[str, Any]:
        plan, pending = self._plan(day)
        events = [self._span_row(s) for s in plan.spans if getattr(s.category, "value", s.category) == "calendar"
                  or s.shown_only]
        invites = [{"title": e.summary, "start": self._hhmm(e.start_dt), "end": self._hhmm(e.end_dt)}
                   for e in pending]
        return {"day": plan.target_date.isoformat(), "events": events, "invites_not_answered": invites,
                **({"calendars_not_read": plan.calendar_unread} if plan.calendar_unread else {})}

    def t_set_plan(self, items: List[Dict[str, Any]], day: Optional[str] = None) -> Dict[str, Any]:
        from thirties_core.clock import ClockError, parse_duration_minutes, resolve_clock
        from thirties_core.models import EventSpan, SpanCategory, new_span_id
        plan, _ = self._plan(day)
        if not isinstance(items, list):
            raise ToolError("items must be a list of {title, start, length, note?, task_ref?}.")
        new: List[EventSpan] = []
        for n, item in enumerate(items, 1):
            if not isinstance(item, dict) or not str(item.get("title", "")).strip():
                raise ToolError(f"Item {n} needs a title.")
            try:
                start = resolve_clock(_meridiem(str(item.get("start", ""))), plan.day_start)
                minutes = parse_duration_minutes(item.get("length", 30))
            except (ClockError, ValueError) as e:
                raise ToolError(f"Item {n} ({item.get('title')}): {e}")
            task_ref = str(item.get("task_ref") or "").strip() or None
            new.append(EventSpan(new_span_id(), str(item["title"]).strip(), start, start + timedelta(minutes=minutes),
                                 SpanCategory.TASK if task_ref else SpanCategory.ACTIVITY, source="user",
                                 task_id=task_ref, notes=str(item.get("note") or "")))
        replaced = [s for s in plan.spans if self._replaceable(s)]
        # an item that stays is already on the plan: the same title at the same start isn't added a second time
        kept = {(" ".join(s.title.lower().split()), s.start_dt) for s in plan.spans if not self._replaceable(s)}
        not_added = [s for s in new if (" ".join(s.title.lower().split()), s.start_dt) in kept]
        new = [s for s in new if s not in not_added]
        db = self.scheduler.state_db
        for s in replaced:
            db.delete_span(s.id)
        for s in new:
            db.upsert_span(s)
        self.journal.append({"kind": "plan", "verb": "set_plan", "day": plan.target_date.isoformat(),
                             "before": [s.to_dict() for s in replaced], "after": [s.id for s in new],
                             "args": {"items": items}})
        if self._on_plan_set is not None:
            try:
                self._on_plan_set(plan.target_date)
            except Exception as e:  # the plan is set; the bookkeeping after it never undoes that
                logger.warning("Recording the day's plan failed: %s", e)
        out = {"ok": True, "day": plan.target_date.isoformat(), "replaced": len(replaced),
               "items": [self._span_row(s) for s in sorted(new, key=lambda s: s.start_dt)]}
        if not_added:
            out["not_added"] = [f"not added: {s.title} ({self._hhmm(s.start_dt)}) is an item that stays, already on "
                                "the plan" for s in not_added]
        return out

    def t_now(self) -> Dict[str, Any]:
        from thirties_core.astronomy import get_current_time
        tz = getattr(self.scheduler, "tz", None) if self.scheduler is not None else None
        now = get_current_time(tz)
        out = {"now": now.isoformat(timespec="minutes"), "weekday": now.strftime("%A"),
               "day": self._day().isoformat()}
        try:
            plan, _ = self._plan()
            out.update({"sunrise": self._hhmm(plan.sunrise), "sunset": self._hhmm(plan.sunset)})
            block = plan.block_at(now)
            if block is not None:
                out["block"] = f"{self._hhmm(block.start_dt)}-{self._hhmm(block.end_dt)}"
        except Exception as e:
            logger.debug("now: no plan details (%s)", e)
        return out

    # --- undo ---

    def undo_last(self) -> Tuple[bool, str]:
        """Take the last journaled write back. (done, what happened, in plain words)."""
        entry = self.journal.last_write()
        if entry is None:
            return False, "There's no change of Gemini's to undo."
        if entry["kind"] == "note":
            writer = self._writer_factory()
            if writer is None or not getattr(writer, "allowed", False):
                return False, "Thirties isn't allowed to change the lists on this device."
            if entry.get("queued") and self._unqueue(entry["queued"]):  # never written: it just won't be
                self.journal.append({"undo": entry["id"], "kind": "undo"})
                self._changed()
                return True, (f"Undone: the agent's last change to \"{entry.get('title') or 'a list'}\" (it was "
                              "still waiting for Joplin, so it won't be made).")
            if not writer.api.ping():
                return False, "Joplin isn't reachable, so the change can't be undone right now."
            if not writer.revert(entry["note_id"], entry["after"], entry["before"]):
                return False, (f"\"{entry.get('title') or 'The note'}\" has changed since, so the agent's last "
                               "change wasn't undone.")
            self.journal.append({"undo": entry["id"], "kind": "undo"})
            self._changed()
            return True, f"Undone: the agent's last change to \"{entry.get('title') or 'a list'}\"."
        db = self.scheduler.state_db
        from thirties_core.models import EventSpan
        for span_id in entry.get("after", []):
            if db.get_span(span_id) is not None:
                db.delete_span(span_id)
        for data in entry.get("before", []):
            db.upsert_span(EventSpan.from_dict(data))
        self.journal.append({"undo": entry["id"], "kind": "undo"})
        self._changed()
        return True, "Undone: the agent's last change to the plan."

    def _unqueue(self, op_id: str) -> bool:
        """Take a waiting write out of the outbox. False when it isn't waiting any more (it was written)."""
        db = self.scheduler.state_db if self.scheduler is not None else None
        for row in (db.outbox_pending() if db is not None else []):
            try:
                op = json.loads(row["op"])
            except (ValueError, TypeError):
                continue
            if isinstance(op, dict) and op.get("_id") == op_id:
                db.outbox_done(row["id"])
                return True
        return False

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception as e:
                logger.warning("Refreshing after an undo failed: %s", e)
