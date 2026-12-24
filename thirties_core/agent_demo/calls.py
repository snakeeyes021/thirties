"""What the agent's command (bin/thirties-tool) reaches inside the app while a turn runs (bridge.py serves the socket).

Every verb of the app (thirties_core/verbs, the same twenty-one the other assistants have) runs through
``verbs.run``, so each change is journaled and can be taken back with ``undo`` or the person's /agent-undo. Two read
tools sit beside them (``describe_state`` and ``query_state``, specs.CLAUDE_EXTRAS): the state database, read only.
With the privacy shield setting on, what goes back and forth is shielded as in the other modes; off (the default),
it isn't (a query's cells always go through the shield, as before). A note the person set to be ignored never shows
in a query.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from thirties_core import verbs
from thirties_core.verbs import specs

logger = logging.getLogger(__name__)

BRAIN = "claude"  # what the journal records as the brain behind these calls
DATA_TOOLS = tuple(s["name"] for s in specs.CLAUDE_EXTRAS)  # describe_state, query_state


class ToolError(Exception):
    """Read failure returned verbatim to the caller."""


# --- the privacy shield on what goes to the agent and what comes back (privacy.py) ---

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




# --- the state database, read only ---

QUERY_ROWS = 200  # rows back at most: a narrower query (WHERE, LIMIT) shows the rest
QUERY_CELL = 2000  # characters of one cell at most
QUERY_SECONDS = 5.0  # a query running longer is stopped (the bridge waits on it)
QUERY_VALUE_BYTES = 8_000_000  # sqlite's own cap on one value, so a made-up giant value can't fill the memory
# Never read by these tools: this device's own settings, where a password kept off the keyring falls back to
# (settings.py "secret:" keys) and where the shield keeps its list of private lines (backlog.PRIVATE_KEY)
# Closed to query_state: the device's own settings, and the tables that keep old copies of list text by no note id
# (the write queue's operations, item facts, the plan's change log), which a filter by note couldn't clean
HIDDEN_TABLES = frozenset({"local_settings", "joplin_outbox", "item_facts", "plan_changes",
                           "daily_anchors"})  # daily_anchors: read once into routine_plans, out of date since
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
            keep.append("COALESCE(role, '') != 'ignore'")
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


def query_state(db_path: Any, sql: Any, ignored: Iterable[str] = (), params: Iterable[Any] = ()) -> Dict[str, Any]:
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
            cur = conn.execute(sql, tuple(params or ()))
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



# --- the agent's calls ---

class Calls:
    """The calls of one turn: the verbs and the two data reads, for one person, with the turn's own record (its id and
    the person's words) in the journal. ``writes`` counts the calls that changed something; ``plan_set`` says whether
    any of them changed the plan."""

    def __init__(self, manager: Any, message: str = "", turn_id: str = "", origin: str = "assistant") -> None:
        from thirties_core.joplin_writeback import JoplinWriter
        from thirties_core.verbs import VerbContext
        self.manager = manager
        self.writes = 0
        self.plan_set = False
        scheduler, joplin = manager.scheduler, manager.joplin_engine

        def writer():
            api = getattr(joplin, "api_client", None) if joplin is not None else None
            return None if scheduler is None or api is None else JoplinWriter(scheduler.config, scheduler.state_db, api)

        plan_tools = getattr(manager, "tools", None)  # what the brains hand the verbs (period, history, weather…)
        self.ctx = VerbContext(scheduler=scheduler, joplin_engine=joplin, writer_factory=writer, brain=BRAIN,
                               turn_id=turn_id or uuid.uuid4().hex, message=message, origin=origin,
                               plan_tools=plan_tools, assistant_tools=getattr(plan_tools, "assistant", None))

    def _db_path(self) -> Any:
        return getattr(self.manager.scheduler.state_db, "db_path", None)

    def _ignored(self) -> Optional[set]:
        from thirties_core.agent_demo.route import ignored_notes
        found = ignored_notes(self.manager)
        return None if found is None else set(found)

    def verb(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        report = verbs.run(name, args, self.ctx)
        if report.get("ok") and not report.get("dry_run") and report.get("changed"):
            self.writes += 1
            if any(c.get("kind") == "plan" for c in report["changed"]):
                self.plan_set = True
        return report

    def data(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "describe_state":
            return describe_state(self._db_path())
        sql = args.get("sql")
        ignored = self._ignored()
        if ignored is None:
            raise ToolError(NO_RECORDS)
        return query_state(self._db_path(), sql, ignored=ignored, params=args.get("params") or ())


def make_calls(manager: Any, message: str = "", turn_id: str = "", origin: str = "assistant") -> Calls:
    return Calls(manager, message, turn_id, origin)


def usage() -> str:
    """What `bin/thirties-tool` says when it's run bare."""
    return specs.cli_usage()


def call(calls: Calls, shield: bool, name: str, args: Dict[str, Any]) -> str:
    """One call from the agent's command: the reply as JSON text ("error" in it when it didn't work)."""
    args = restored(dict(args or {})) if shield else dict(args or {})
    try:
        if name in ("", "tools"):
            result: Any = {"tools": usage()}
        elif name in specs.SPECS_BY_NAME:
            result = calls.verb(name, args)
        elif name in DATA_TOOLS:
            result = calls.data(name, args)
        else:
            return json.dumps({"error": f"no tool named {name!r}; thirties-tool lists them"})
    except ToolError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    except TypeError as e:
        return json.dumps({"error": f"bad arguments for {name}: {e}"}, ensure_ascii=False)
    except Exception as e:  # say what broke; never take the socket down
        logger.exception("Agent call %s failed", name)
        return json.dumps({"error": f"{name} failed: {e}"}, ensure_ascii=False)
    return json.dumps(shielded(result) if shield else result, ensure_ascii=False)
