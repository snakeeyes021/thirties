"""Unified undo journal, structured change log, and mechanical correction detection (Step 2).

Tables (device-local in state.sqlite, never synced):
- verb_calls: one row per write/dry-run verb call (undo_id, args, origin, report, undone_by, undoes)
- undo_rows: DB before/after images captured by VerbScope TEMP triggers
- undo_notes: Joplin before/after note bodies & queued op ids
- change_items: human-level touched set (source of report.changed)
- corrections: mechanical correction signal (undo | revert | re_edit | declared)
"""

from __future__ import annotations

import difflib
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

KEEP_DAYS = 60
KEEP_CORRECTIONS_DAYS = 120
CORRECTION_WINDOW_HOURS = 36

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verb_calls (
    undo_id    TEXT PRIMARY KEY,
    at         TEXT NOT NULL,
    verb       TEXT NOT NULL,
    args       TEXT NOT NULL,
    origin     TEXT NOT NULL,
    brain      TEXT NOT NULL DEFAULT '',
    turn_id    TEXT NOT NULL DEFAULT '',
    plan_date  TEXT NOT NULL DEFAULT '',
    message    TEXT NOT NULL DEFAULT '',
    dry_run    INTEGER NOT NULL DEFAULT 0,
    ok         INTEGER NOT NULL,
    summary    TEXT NOT NULL DEFAULT '',
    report     TEXT NOT NULL DEFAULT '{}',
    corrects   TEXT,
    undone_by  TEXT,
    undoes     TEXT
);
CREATE INDEX IF NOT EXISTS verb_calls_by_at ON verb_calls (at);

CREATE TABLE IF NOT EXISTS undo_rows (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    undo_id TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    tbl     TEXT NOT NULL,
    pk      TEXT NOT NULL,
    op      TEXT NOT NULL,
    before  TEXT,
    after   TEXT
);
CREATE INDEX IF NOT EXISTS undo_rows_by_call ON undo_rows (undo_id, seq);

CREATE TABLE IF NOT EXISTS undo_notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    undo_id     TEXT NOT NULL,
    note_id     TEXT NOT NULL,
    note_title  TEXT NOT NULL DEFAULT '',
    before_body TEXT NOT NULL,
    after_body  TEXT NOT NULL,
    state       TEXT NOT NULL,
    queued_ids  TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS undo_notes_by_call ON undo_notes (undo_id);

CREATE TABLE IF NOT EXISTS change_items (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    undo_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    kind    TEXT NOT NULL,
    title   TEXT NOT NULL DEFAULT '',
    because TEXT NOT NULL,
    change  TEXT NOT NULL,
    fields  TEXT NOT NULL DEFAULT '[]',
    before  TEXT NOT NULL DEFAULT '{}',
    after   TEXT NOT NULL DEFAULT '{}',
    at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS change_items_by_item ON change_items (item_id, at);

CREATE TABLE IF NOT EXISTS corrections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    at            TEXT NOT NULL,
    undo_id       TEXT NOT NULL,
    item_id       TEXT NOT NULL,
    kind          TEXT NOT NULL,
    via           TEXT NOT NULL,
    field         TEXT NOT NULL DEFAULT '',
    assistant_set TEXT NOT NULL DEFAULT '',
    user_set      TEXT NOT NULL DEFAULT '',
    by_undo_id    TEXT
);
CREATE INDEX IF NOT EXISTS corrections_by_at ON corrections (at);
"""

_pruned_dbs: set = set()


def ensure_schema(db: Any) -> None:
    """Ensure journal tables exist; trim expired records once per process per DB."""
    key = str(getattr(db, "db_path", id(db)))
    with db._get_connection() as conn:
        conn.executescript(_SCHEMA)
        if key not in _pruned_dbs:
            now = datetime.now(timezone.utc)
            cut = (now - timedelta(days=KEEP_DAYS)).isoformat()
            cut_corr = (now - timedelta(days=KEEP_CORRECTIONS_DAYS)).isoformat()
            old_ids = [r[0] for r in conn.execute("SELECT undo_id FROM verb_calls WHERE at < ?", (cut,)).fetchall()]
            if old_ids:
                placeholders = ",".join("?" for _ in old_ids)
                conn.execute(f"DELETE FROM undo_rows WHERE undo_id IN ({placeholders})", old_ids)
                conn.execute(f"DELETE FROM undo_notes WHERE undo_id IN ({placeholders})", old_ids)
                conn.execute(f"DELETE FROM change_items WHERE undo_id IN ({placeholders})", old_ids)
                conn.execute(f"DELETE FROM verb_calls WHERE undo_id IN ({placeholders})", old_ids)
            conn.execute("DELETE FROM corrections WHERE at < ?", (cut_corr,))
            _pruned_dbs.add(key)


def record_verb_call(
    conn: Any,
    *,
    undo_id: str,
    at_iso: str,
    verb: str,
    args: Dict[str, Any],
    origin: str,
    brain: str,
    turn_id: str,
    plan_date: str,
    message: str,
    dry_run: bool,
    ok: bool,
    summary: str,
    report: Dict[str, Any],
    captured_rows: List[Dict[str, Any]],
    change_items: List[Dict[str, Any]],
    corrects: Optional[str] = None,
    undoes: Optional[str] = None,
) -> None:
    """Insert verb_calls + undo_rows + change_items inside the caller's transaction."""
    conn.execute(
        "INSERT INTO verb_calls (undo_id, at, verb, args, origin, brain, turn_id, plan_date, message, "
        "dry_run, ok, summary, report, corrects, undone_by, undoes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
        (
            undo_id,
            at_iso,
            verb,
            json.dumps(args, ensure_ascii=False, default=str),
            origin,
            brain,
            turn_id,
            plan_date,
            (message or "")[:500],
            1 if dry_run else 0,
            1 if ok else 0,
            summary,
            json.dumps(report, ensure_ascii=False, default=str),
            corrects,
            undoes,
        ),
    )
    if not dry_run and ok:
        for row in captured_rows:
            conn.execute(
                "INSERT INTO undo_rows (undo_id, seq, tbl, pk, op, before, after) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (undo_id, int(row["seq"]), row["tbl"], row["pk"], row["op"], row["before"], row["after"]),
            )
        for item in change_items:
            conn.execute(
                "INSERT INTO change_items (undo_id, item_id, kind, title, because, change, fields, before, after, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    undo_id,
                    str(item.get("id") or ""),
                    str(item.get("kind") or "other"),
                    str(item.get("title") or ""),
                    str(item.get("because") or "named"),
                    str(item.get("change") or ""),
                    json.dumps(item.get("fields") or []),
                    json.dumps(item.get("before") or {}, ensure_ascii=False, default=str),
                    json.dumps(item.get("after") or {}, ensure_ascii=False, default=str),
                    at_iso,
                ),
            )
        if corrects:
            for item in change_items:
                conn.execute(
                    "INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, "
                    "user_set, by_undo_id) "
                    "VALUES (?, ?, ?, 'declared', 'assistant_on_request', '', '', ?, ?)",
                    (
                        at_iso,
                        corrects,
                        str(item.get("id") or ""),
                        json.dumps(item.get("after") or {}, ensure_ascii=False, default=str),
                        undo_id,
                    ),
                )


def record_undo_notes(
    db: Any,
    undo_id: str,
    note_rows: List[Dict[str, Any]],
) -> None:
    if not note_rows:
        return
    ensure_schema(db)
    with db._get_connection() as conn:
        for nr in note_rows:
            conn.execute(
                "INSERT INTO undo_notes (undo_id, note_id, note_title, before_body, after_body, state, queued_ids) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    undo_id,
                    str(nr["note_id"]),
                    str(nr.get("note_title") or ""),
                    str(nr.get("before_body") or ""),
                    str(nr.get("after_body") or ""),
                    str(nr.get("state") or "landed"),
                    json.dumps(nr.get("queued_ids") or []),
                ),
            )


def find_last_undoable(conn: Any, turn_prefix: str = "") -> Optional[Dict[str, Any]]:
    """Newest ok, non-dry-run, not-yet-undone assistant/user_command non-undo verb call."""
    if turn_prefix:
        row = conn.execute(
            "SELECT * FROM verb_calls WHERE ok = 1 AND dry_run = 0 AND undone_by IS NULL "
            "AND verb != 'undo' AND origin IN ('assistant', 'user_command') AND turn_id LIKE ? "
            "ORDER BY at DESC, rowid DESC LIMIT 1",
            (turn_prefix + "%",),
        ).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        "SELECT * FROM verb_calls WHERE ok = 1 AND dry_run = 0 AND undone_by IS NULL "
        "AND verb != 'undo' AND origin IN ('assistant', 'user_command') "
        "ORDER BY at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def get_verb_call(conn: Any, undo_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM verb_calls WHERE undo_id = ?", (undo_id,)).fetchone()
    return dict(row) if row else None


def inverse_line_patch(before_body: str, after_body: str, current_body: str) -> Optional[str]:
    """Attempt a strict context-matched line-level inverse patch from after_body -> before_body on current_body.

    Returns patched body, or None if any hunk cannot be matched unambiguously.
    """
    b_lines = before_body.splitlines(keepends=True)
    a_lines = after_body.splitlines(keepends=True)
    c_lines = current_body.splitlines(keepends=True)
    if a_lines == b_lines:
        return current_body

    # Compute hunks from after -> before
    sm = difflib.SequenceMatcher(None, a_lines, b_lines)
    opcodes = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not opcodes:
        return current_body

    # Apply hunks from bottom to top so line indices don't shift earlier hunks
    result = list(c_lines)
    for tag, a0, a1, b0, b1 in reversed(opcodes):
        ctx_before = a_lines[max(0, a0 - 1) : a0]
        ctx_after = a_lines[a1 : min(len(a_lines), a1 + 1)]
        target_slice = ctx_before + a_lines[a0:a1] + ctx_after
        replacement_slice = ctx_before + b_lines[b0:b1] + ctx_after

        if not target_slice:
            return None
        matches = []
        n = len(target_slice)
        for i in range(len(result) - n + 1):
            if result[i : i + n] == target_slice:
                matches.append(i)
        if len(matches) != 1:
            return None
        pos = matches[0]
        result[pos : pos + n] = replacement_slice

    return "".join(result)


def detect_span_correction(
    conn: Any,
    span_id: str,
    before: Dict[str, Any],
    after: Dict[str, Any],
    via: str,
    tool: str,
) -> None:
    """Hook called from plan_log.record_span_change. Records revert/re_edit when a user hand-edit
    within 36h reverses or modifies a field the assistant recently changed."""
    if via not in ("Day page", "") or (via == "" and tool):
        return
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "change_items" not in tables or "verb_calls" not in tables or "corrections" not in tables:
            return
        from thirties_core.astronomy import get_current_time
        now = get_current_time(timezone.utc)
        cutoff = (now - timedelta(hours=CORRECTION_WINDOW_HOURS)).isoformat()
        item_id = f"p:{span_id}"
        row = conn.execute(
            "SELECT ci.undo_id, ci.before, ci.after FROM change_items ci "
            "JOIN verb_calls vc ON vc.undo_id = ci.undo_id "
            "WHERE ci.item_id = ? AND ci.at >= ? AND vc.origin = 'assistant' AND vc.dry_run = 0 "
            "ORDER BY ci.id DESC LIMIT 1",
            (item_id, cutoff),
        ).fetchone()
        if not row:
            return
        asst_before = json.loads(row["before"] or "{}")
        asst_after = json.loads(row["after"] or "{}")
        src_via = "day_page" if via == "Day page" else "joplin_hand"
        for field_name in ("start_dt", "end_dt", "status", "title"):
            b_val = before.get(field_name)
            a_val = after.get(field_name)
            if b_val == a_val:
                continue
            # Compare against assistant's before/after (map start_dt/end_dt or HH:MM)
            asst_set = asst_after.get(field_name)
            asst_prev = asst_before.get(field_name)
            if asst_set is None and field_name == "start_dt":
                asst_set = asst_after.get("start")
                asst_prev = asst_before.get("start")
            elif asst_set is None and field_name == "end_dt":
                asst_set = asst_after.get("end")
                asst_prev = asst_before.get("end")
            if asst_set is None:
                continue
            kind = "revert" if (a_val == asst_prev or str(a_val or "")[11:16] == str(asst_prev or "")) else "re_edit"
            conn.execute(
                "INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, "
                "user_set, by_undo_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    now.isoformat(),
                    row["undo_id"],
                    item_id,
                    kind,
                    src_via, str(field_name),
                    json.dumps(asst_set, default=str),
                    json.dumps(a_val, default=str),
                ),
            )
    except Exception:
        logger.debug("correction detection skipped", exc_info=True)


def recent_corrections(db: Any, days: int = 14, limit: int = 20) -> List[Dict[str, Any]]:
    """Return recent user corrections joined with the original verb call for prompt context."""
    from thirties_core.astronomy import get_current_time
    ensure_schema(db)
    cutoff = (get_current_time(timezone.utc) - timedelta(days=days)).isoformat()
    with db._get_connection() as conn:
        rows = conn.execute(
            "SELECT c.at, c.undo_id, c.item_id, c.kind, c.via, c.field, c.assistant_set, "
            "c.user_set, vc.at AS call_at, vc.verb, vc.message, vc.summary "
            "FROM corrections c LEFT JOIN verb_calls vc ON vc.undo_id = c.undo_id "
            "WHERE c.at >= ? ORDER BY c.at DESC LIMIT ?",
            (cutoff, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def local_iso(raw: Any, tz: Any) -> str:
    """Convert a stored ISO timestamp to local timezone offset; pass through non-ISO or naive values."""
    text = str(raw or "").strip()
    if not text or tz is None:
        return text
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if dt.tzinfo is None:
        return text
    return dt.astimezone(tz).isoformat(timespec="seconds")


def format_corrections_for_context(db: Any, days: int = 14, limit: int = 12, tz: Any = None) -> str:
    """Format recent corrections as concise lines for the assistant context (<= 1k tokens)."""
    rows = recent_corrections(db, days=days, limit=limit)
    if not rows:
        return ""
    lines = []
    seen = set()
    for r in rows:
        key = (r.get("undo_id"), r.get("item_id"), r.get("kind"))
        if key in seen:
            continue
        seen.add(key)
        when = local_iso(r.get("call_at") or r.get("at") or "", tz)[:16]
        msg = str(r.get("message") or "").replace("\n", " ").strip()[:100]
        did = str(r.get("summary") or r.get("verb") or "")[:120]
        if r["kind"] == "undo":
            wanted = "undid it"
        elif r["kind"] == "revert":
            wanted = f"reverted {r['field'] or 'change'} to {r['user_set']}"
        elif r["kind"] == "declared":
            wanted = f"corrected to {r['user_set']}"
        else:
            wanted = f"changed {r['field'] or 'item'} to {r['user_set']}"
        lines.append(f"- {when} \"{msg}\" -> assistant: {did} -> user: {wanted}")
    return "\n".join(lines)
