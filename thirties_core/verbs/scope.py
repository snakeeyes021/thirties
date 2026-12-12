"""VerbScope: single-connection transaction sandbox, TEMP capture triggers, and staged Joplin writes.

Every verb call runs inside a VerbScope:
- Reads run in BEGIN DEFERRED and always ROLLBACK -> pure by construction.
- Writes run in BEGIN IMMEDIATE -> atomic commit or rollback, TEMP triggers capture every DB row change.
- Dry runs follow the same execution path and ROLLBACK all plan/list changes, logging one `verb_calls` audit row (`dry_run=1`).
- Joplin writes are staged in memory (validated via apply_edit on seen_body), then submitted only after DB COMMIT.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from thirties_core.verbs.envelope import ERR_NOT_ALLOWED, ERR_WOULD_CORRUPT_NOTE, VerbError

logger = logging.getLogger(__name__)

# Tables excluded from TEMP capture (logs, identity bookkeeping, chat, sqlite internals).
EXCLUDED_TABLES = frozenset({
    "verb_calls",
    "undo_rows",
    "undo_notes",
    "change_items",
    "corrections",
    "plan_changes",
    "joplin_writes",
    "joplin_outbox",
    "conversations",
    "item_ids",
    "item_id_notes",
    "item_id_expected",
    "sqlite_sequence",
})

_DDL_ONLY_RE = re.compile(
    r"^\s*(?:(?:--[^\n]*\n|\s)*(?:CREATE|ALTER)\s+(?:TABLE|INDEX|TRIGGER|VIEW)\b[^;]*;\s*)+$",
    re.IGNORECASE,
)
_ALTER_TABLE_RE = re.compile(r'^\s*ALTER\s+TABLE\s+(?:main\.)?"?([A-Za-z_]\w*)"?\b', re.IGNORECASE)


@dataclass
class StagedNote:
    note_id: str
    title: str
    before_body: str
    after_body: str
    ops: List[Dict[str, Any]] = field(default_factory=list)


class _ScopedConnection:
    """Proxy around a live sqlite3.Connection inside a VerbScope.

    - Nested `with conn:` uses SAVEPOINT instead of committing the outer transaction.
    - `commit()` and `close()` are no-ops.
    - `executescript()` validates DDL-only statements and runs them on a separate short-lived connection
      so Python's sqlite3.executescript cannot implicitly COMMIT the active VerbScope transaction.
    """

    def __init__(self, raw: sqlite3.Connection, db_path: Path, scope: "VerbScope") -> None:
        self._raw = raw
        self._db_path = db_path
        self._scope = scope
        self._sp_counter = 0

    @property
    def row_factory(self):
        return self._raw.row_factory

    @row_factory.setter
    def row_factory(self, val):
        self._raw.row_factory = val

    def execute(self, sql: str, parameters: Any = ()):
        stripped = sql.strip().upper()
        if stripped in ("BEGIN", "BEGIN IMMEDIATE", "BEGIN DEFERRED", "BEGIN EXCLUSIVE", "COMMIT", "END", "END TRANSACTION"):
            return self._raw.cursor()
        cur = self._raw.execute(sql, parameters)
        m = _ALTER_TABLE_RE.match(sql)
        if m:
            self._scope.refresh_triggers(force_tables={m.group(1)})
        return cur

    def executemany(self, sql: str, seq_of_parameters: Any):
        return self._raw.executemany(sql, seq_of_parameters)

    def cursor(self):
        return self._raw.cursor()

    def commit(self) -> None:
        # Outer VerbScope owns COMMIT/ROLLBACK.
        return None

    def rollback(self) -> None:
        # Outer VerbScope owns ROLLBACK.
        return None

    def close(self) -> None:
        # Outer VerbScope owns connection lifecycle.
        return None

    def executescript(self, sql_script: str):
        """Run schema DDL safely on a separate connection so the active transaction is never auto-committed."""
        cleaned = "\n".join(line for line in sql_script.splitlines() if not line.strip().startswith("--")).strip()
        if not cleaned:
            return None
        # Ensure trailing semicolon for pattern match
        check_sql = cleaned if cleaned.endswith(";") else cleaned + ";"
        if not _DDL_ONLY_RE.match(check_sql):
            raise RuntimeError(f"Non-DDL executescript attempted inside VerbScope: {cleaned[:120]!r}")
        # Check if all referenced tables already exist so we avoid lock contention during BEGIN IMMEDIATE
        created_tables = re.findall(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_]\w*)", cleaned, re.I)
        if created_tables:
            existing = {
                r[0] for r in self._raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if all(t in existing for t in created_tables):
                return None
        # Run DDL on the active connection statement-by-statement (SQLite DDL inside a transaction does NOT commit!)
        for stmt in [s.strip() for s in cleaned.split(";") if s.strip()]:
            self._raw.execute(stmt)
        # Attach capture triggers for any newly created non-excluded table
        self._scope.refresh_triggers()
        return None

    @contextlib.contextmanager
    def savepoint(self) -> Iterator["_ScopedConnection"]:
        self._sp_counter += 1
        name = f"verb_sp_{self._sp_counter}"
        self._raw.execute(f"SAVEPOINT {name}")
        try:
            yield self
        except BaseException:
            self._raw.execute(f"ROLLBACK TO SAVEPOINT {name}")
            self._raw.execute(f"RELEASE SAVEPOINT {name}")
            raise
        else:
            self._raw.execute(f"RELEASE SAVEPOINT {name}")

    def __enter__(self) -> "_ScopedConnection":
        self._sp_counter += 1
        self._raw.execute(f"SAVEPOINT verb_ctx_{self._sp_counter}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        name = f"verb_ctx_{self._sp_counter}"
        self._sp_counter -= 1
        if exc_type is not None:
            self._raw.execute(f"ROLLBACK TO SAVEPOINT {name}")
            self._raw.execute(f"RELEASE SAVEPOINT {name}")
        else:
            self._raw.execute(f"RELEASE SAVEPOINT {name}")


class _ShadowJoplinAPI:
    """In-memory shadow of Joplin API used by StagingWriter so EVERY JoplinWriter op
    (including STRUCTURE_OPS like split, move, move_many, create_list, file_dropped)
    validates and computes exact before/after note bodies without touching live Joplin."""

    def __init__(self, real_api: Any, joplin_engine: Any) -> None:
        self._real_api = real_api
        self._je = joplin_engine
        self.notes: Dict[str, Dict[str, Any]] = {}
        self.originals: Dict[str, Tuple[str, str]] = {}  # note_id -> (title, original_body)
        self.folders: List[Dict[str, Any]] = []
        self._created_seq = 0
        self._loaded_all = False

    def ping(self) -> bool:
        return True

    def _ensure_loaded(self) -> None:
        if self._loaded_all:
            return
        self._loaded_all = True
        if self._je is not None:
            try:
                for n in self._je.fetch_active_notes():
                    nid = str(n.get("id") or "")
                    if nid and nid not in self.notes:
                        copy_n = dict(n)
                        self.notes[nid] = copy_n
                        self.originals.setdefault(nid, (str(copy_n.get("title") or ""), str(copy_n.get("body") or "")))
            except Exception:
                pass
        if self._real_api is not None and hasattr(self._real_api, "notes") and isinstance(self._real_api.notes, dict):
            for nid, n in self._real_api.notes.items():
                if nid not in self.notes:
                    copy_n = dict(n)
                    self.notes[nid] = copy_n
                    self.originals.setdefault(nid, (str(copy_n.get("title") or ""), str(copy_n.get("body") or "")))
        if self._real_api is not None and hasattr(self._real_api, "folders"):
            f = self._real_api.folders
            if isinstance(f, dict):
                self.folders = [dict(v, id=k) for k, v in f.items()]
            elif isinstance(f, list):
                self.folders = [dict(v) for v in f]

    def get_note(self, note_id: str, fields: str = "") -> Optional[Dict[str, Any]]:
        nid = str(note_id or "")
        if nid in self.notes:
            return dict(self.notes[nid])
        if self._real_api is not None:
            try:
                if getattr(self._real_api, "up", True) and self._real_api.ping():
                    got = self._real_api.get_note(nid, fields="id,title,body,parent_id,updated_time")
                    if got and isinstance(got, dict):
                        self.notes[nid] = dict(got)
                        self.originals.setdefault(nid, (str(got.get("title") or ""), str(got.get("body") or "")))
                        return dict(self.notes[nid])
            except Exception:
                pass
        self._ensure_loaded()
        return dict(self.notes[nid]) if nid in self.notes else None

    def update_note(self, note_id: str, data: Dict[str, Any]) -> bool:
        nid = str(note_id or "")
        cur = self.get_note(nid)
        if cur is None:
            return False
        self.originals.setdefault(nid, (str(cur.get("title") or ""), str(cur.get("body") or "")))
        cur.update(data)
        self.notes[nid] = cur
        return True

    def create_note(self, title: str, body: str = "", parent_id: str = "", **extra: Any) -> Optional[Dict[str, Any]]:
        self._created_seq += 1
        nid = f"new_note:{self._created_seq}"
        note = {"id": nid, "title": title, "body": body, "parent_id": parent_id, **extra}
        self.notes[nid] = note
        self.originals[nid] = (title, "")
        return dict(note)

    def search_notes(self, query: str, fields: str = "") -> List[Dict[str, Any]]:
        self._ensure_loaded()
        q = str(query or "").lower()
        return [
            {"id": nid, "title": str(n.get("title") or ""), "parent_id": str(n.get("parent_id") or "")}
            for nid, n in self.notes.items()
            if q in str(n.get("title") or "").lower()
        ]

    def list_folders(self) -> List[Dict[str, Any]]:
        self._ensure_loaded()
        return list(self.folders)

    def get_folders(self) -> List[Dict[str, Any]]:
        return self.list_folders()

    def create_folder(self, title: str, parent_id: str = "") -> Dict[str, Any]:
        self._created_seq += 1
        fid = f"new_folder:{self._created_seq}"
        folder = {"id": fid, "title": title, "parent_id": parent_id}
        self.folders.append(folder)
        return dict(folder)


class StagingWriter:
    """In-memory Joplin write staging inside a VerbScope.

    Runs every op through JoplinWriter._apply_op against an in-memory shadow API so all
    ops (agent_edit, complete, add_task, remove, break_down, rename, split, move, move_many,
    create_list, file_dropped) validate cleanly and produce exact before/after note diffs
    with zero live Joplin or outbox mutation until commit.
    """

    def __init__(self, real_writer: Any, joplin_engine: Any, db: Any) -> None:
        self.real_writer = real_writer
        self.joplin_engine = joplin_engine
        self.db = db
        self.allowed = bool(real_writer is not None and getattr(real_writer, "allowed", False))
        self.ops: List[Dict[str, Any]] = []
        self.notes: Dict[str, StagedNote] = {}
        self.last_edits: List[Tuple[Optional[str], str, str, str]] = []
        real_api = getattr(real_writer, "api", None) if real_writer is not None else None
        self._shadow_api = _ShadowJoplinAPI(real_api, joplin_engine)

    def _load_note(self, note_id: str) -> Tuple[str, str]:
        got = self._shadow_api.get_note(note_id)
        if got:
            return str(got.get("title") or ""), str(got.get("body") or "")
        return "", ""

    def stamp(self, op: Dict[str, Any]) -> Dict[str, Any]:
        if self.real_writer is not None and hasattr(self.real_writer, "stamp"):
            return self.real_writer.stamp(op)
        return dict(op)

    def submit(self, op: Dict[str, Any]) -> Tuple[str, str]:
        from types import SimpleNamespace
        from thirties_core.joplin_writeback import JoplinWriter

        self.last_edits = []
        if not self.allowed:
            return "not_allowed", "Thirties isn't allowed to change Joplin (Preferences -> Tasks)."
        op = self.stamp(op)
        jcfg = getattr(self.real_writer, "cfg", None)
        app_cfg = jcfg if hasattr(jcfg, "joplin") else SimpleNamespace(joplin=jcfg)
        shadow_writer = JoplinWriter(app_cfg, self.db, self._shadow_api)
        shadow_writer._edits = []
        shadow_writer._op = op
        ok, msg = shadow_writer._apply_op(op)
        if not ok:
            clean_msg = msg[5:] if msg.startswith("gone:") else (msg or f"Edit {op.get('op')!r} failed")
            raise VerbError(ERR_WOULD_CORRUPT_NOTE, clean_msg)

        edits = list(getattr(shadow_writer, "_edits", []) or [])
        # Also detect created/updated shadow notes if _edits wasn't populated (e.g. create_note)
        if not edits and op.get("note_id") and str(op["note_id"]) in self._shadow_api.notes:
            nid = str(op["note_id"])
            orig_t, orig_b = self._shadow_api.originals.get(nid, ("", ""))
            cur = self._shadow_api.notes[nid]
            edits = [(nid, str(cur.get("title") or orig_t), orig_b, str(cur.get("body") or ""))]

        for nid, title, before, after in edits:
            if not nid:
                continue
            orig_t, orig_b = self._shadow_api.originals.get(nid, (title, before))
            if nid not in self.notes:
                self.notes[nid] = StagedNote(
                    note_id=nid,
                    title=title or orig_t,
                    before_body=orig_b,
                    after_body=after,
                    ops=[op],
                )
            else:
                self.notes[nid].after_body = after
                self.notes[nid].ops.append(op)
        self.ops.append(op)
        self.last_edits = edits
        return "done", msg or "staged"


def _apply_agent_edit(op: Dict[str, Any], body: str) -> Tuple[str, Optional[str]]:
    """Pure line edit for agent_edit ops (add_line, tick_line, untick_line, edit_line, remove_line)."""
    lines = body.split("\n") if body else []
    verb = op.get("verb")
    if verb == "add_line":
        text = str(op.get("text") or "")
        if "\n" in text or "\r" in text:
            return body, "New entry must be single-line (no newlines)."
        after_idx = op.get("after_index")
        if after_idx is None:
            lines.append(text)
        else:
            pos = max(0, min(len(lines), int(after_idx) + 1))
            lines.insert(pos, text)
        return "\n".join(lines), None

    idx = op.get("line_index")
    if idx is None or not (0 <= int(idx) < len(lines)):
        return body, f"Line index {idx} out of range for note ({len(lines)} lines)."
    idx = int(idx)
    if verb == "remove_line":
        lines.pop(idx)
    elif verb == "edit_line":
        text = str(op.get("text") or "")
        if "\n" in text or "\r" in text:
            return body, "Updated entry must be single-line (no newlines)."
        lines[idx] = text
    elif verb in ("tick_line", "untick_line"):
        target = lines[idx]
        m = re.match(r"^(\s*(?:[-*+]|\d+[.)])\s+)\[([ xX])\](\s+.*)$", target)
        if not m:
            return body, f"Line {idx + 1} is not a checkbox line."
        mark = "x" if verb == "tick_line" else " "
        lines[idx] = f"{m.group(1)}[{mark}]{m.group(3)}"
    else:
        return body, f"Unknown agent_edit verb {verb!r}."
    return "\n".join(lines), None


# ContextVar holding active VerbScope
_active_scope: contextvars.ContextVar[Optional["VerbScope"]] = contextvars.ContextVar(
    "thirties_verb_scope", default=None
)


def active_scope() -> Optional["VerbScope"]:
    return _active_scope.get()


def active_connection(db_path: Path) -> Optional[_ScopedConnection]:
    scope = _active_scope.get()
    if scope is None:
        return None
    try:
        if Path(db_path).resolve() == scope.db_path.resolve():
            return scope.conn
    except OSError:
        if str(db_path) == str(scope.db_path):
            return scope.conn
    return None


_submitting_verb_joplin: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_submitting_verb_joplin", default=False
)


def active_staging_writer() -> Optional[StagingWriter]:
    scope = _active_scope.get()
    return scope.staging_writer if scope is not None else None


def is_submitting_verb_joplin() -> bool:
    return bool(_submitting_verb_joplin.get())


@contextlib.contextmanager
def submitting_verb_joplin():
    token = _submitting_verb_joplin.set(True)
    try:
        yield
    finally:
        _submitting_verb_joplin.reset(token)


class VerbScope:
    """Transaction & capture scope for one verb call."""

    def __init__(
        self,
        db_path: Path,
        *,
        is_write: bool,
        dry_run: bool = False,
        now: datetime,
        real_writer: Any = None,
        joplin_engine: Any = None,
        db: Any = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.is_write = bool(is_write)
        self.dry_run = bool(dry_run)
        self.now = now
        self.real_writer = real_writer
        self.joplin_engine = joplin_engine
        self.db = db
        self._raw: Optional[sqlite3.Connection] = None
        self.conn: Optional[_ScopedConnection] = None
        self.staging_writer: Optional[StagingWriter] = None
        self._token: Optional[contextvars.Token] = None
        self._attached_tables: set = set()
        self.reasons: Dict[str, str] = {}  # item_id -> 'because' tag set by verb/ops
        self._committed = False

    def tag_reason(self, item_id: str, because: str) -> None:
        """Record why item_id was touched (first non-default tag wins)."""
        if item_id and item_id not in self.reasons:
            self.reasons[item_id] = because

    def __enter__(self) -> "VerbScope":
        self._raw = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        self._raw.row_factory = sqlite3.Row
        self._raw.execute("CREATE TEMP TABLE IF NOT EXISTS cap ("
                          "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                          "tbl TEXT NOT NULL, "
                          "op TEXT NOT NULL, "
                          "pk TEXT NOT NULL, "
                          "before TEXT, after TEXT)")
        self._raw.execute("BEGIN IMMEDIATE" if self.is_write else "BEGIN DEFERRED")
        self.conn = _ScopedConnection(self._raw, self.db_path, self)
        self.refresh_triggers()
        self.staging_writer = StagingWriter(self.real_writer, self.joplin_engine, self.db)
        self._token = _active_scope.set(self)
        return self

    def refresh_triggers(self, force_tables: Optional[set] = None) -> None:
        assert self._raw is not None
        force = set(force_tables or ())
        rows = self._raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for r in rows:
            tbl = str(r[0])
            if tbl in EXCLUDED_TABLES:
                continue
            if tbl in force:
                for suf in ("i", "u", "d"):
                    self._raw.execute(f'DROP TRIGGER IF EXISTS temp."cap_{tbl}_{suf}"')
                self._attached_tables.discard(tbl)
            elif tbl in self._attached_tables:
                continue
            cols_info = self._raw.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            if not cols_info:
                continue
            col_names = [str(c["name"]) for c in cols_info]
            pk_cols = [str(c["name"]) for c in sorted(cols_info, key=lambda x: x["pk"]) if c["pk"] > 0]
            if pk_cols:
                pk_new = ", ".join(f"'{c}', NEW.\"{c}\"" for c in pk_cols)
                pk_old = ", ".join(f"'{c}', OLD.\"{c}\"" for c in pk_cols)
            else:
                pk_new = "'rowid', NEW.rowid"
                pk_old = "'rowid', OLD.rowid"
            all_new = ", ".join(f"'{c}', NEW.\"{c}\"" for c in col_names)
            all_old = ", ".join(f"'{c}', OLD.\"{c}\"" for c in col_names)

            self._raw.execute(
                f'CREATE TEMP TRIGGER IF NOT EXISTS "cap_{tbl}_i" AFTER INSERT ON main."{tbl}" BEGIN '
                f"INSERT INTO cap(tbl, op, pk, before, after) VALUES "
                f"('{tbl}', 'insert', json_object({pk_new}), NULL, json_object({all_new})); END"
            )
            self._raw.execute(
                f'CREATE TEMP TRIGGER IF NOT EXISTS "cap_{tbl}_u" AFTER UPDATE ON main."{tbl}" BEGIN '
                f"INSERT INTO cap(tbl, op, pk, before, after) VALUES "
                f"('{tbl}', 'update', json_object({pk_old}), json_object({all_old}), json_object({all_new})); END"
            )
            self._raw.execute(
                f'CREATE TEMP TRIGGER IF NOT EXISTS "cap_{tbl}_d" AFTER DELETE ON main."{tbl}" BEGIN '
                f"INSERT INTO cap(tbl, op, pk, before, after) VALUES "
                f"('{tbl}', 'delete', json_object({pk_old}), json_object({all_old}), NULL); END"
            )
            self._attached_tables.add(tbl)

    def captured_rows(self) -> List[Dict[str, Any]]:
        assert self._raw is not None
        rows = self._raw.execute("SELECT seq, tbl, op, pk, before, after FROM temp.cap ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def commit(self) -> None:
        assert self._raw is not None
        if not self.is_write or self.dry_run:
            self.rollback()
            return
        self._raw.execute("COMMIT")
        self._committed = True

    def rollback(self) -> None:
        if self._raw is not None and self._raw.in_transaction:
            self._raw.execute("ROLLBACK")
        self._committed = False

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is not None or not self._committed:
                self.rollback()
        finally:
            if self._token is not None:
                _active_scope.reset(self._token)
                self._token = None
            if self._raw is not None:
                self._raw.close()
                self._raw = None
            self.conn = None
