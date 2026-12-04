"""Line provenance: distinguishes app-written list lines from user-written lines.

A line is app-written if:
- It is a Today-note copy linked in `today_links`, OR
- A `line_origin` row exists for its stable `item_ids` id AND `norm(current_text) == text_at_add`.
If the user rewords an app-written line, its origin becomes "user".
Absence of a record defaults to "user" (safe default).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_BOX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_APP_ADD_OPS = frozenset({"add_task", "break_down"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS line_origin (
    item_id     TEXT PRIMARY KEY,
    origin      TEXT NOT NULL,
    note_id     TEXT NOT NULL,
    text_at_add TEXT NOT NULL,
    undo_id     TEXT,
    at          TEXT NOT NULL
);
"""


def norm(text: Any) -> str:
    """Line words without bullet/checkbox markup, whitespace collapsed, lowercased."""
    return " ".join(_BOX.sub("", str(text or "")).split()).lower()


def ensure_schema(db: Any) -> None:
    with db._get_connection() as conn:
        conn.executescript(_SCHEMA)


def mark_app_written(
    db: Any,
    item_id: str,
    note_id: str,
    text: str,
    undo_id: Optional[str] = None,
    at: Optional[str] = None,
) -> None:
    if not item_id:
        return
    ensure_schema(db)
    now_iso = at or datetime.now(timezone.utc).isoformat()
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO line_origin (item_id, origin, note_id, text_at_add, undo_id, at) "
            "VALUES (?, 'app', ?, ?, ?, ?)",
            (item_id, str(note_id or ""), norm(text), undo_id, now_iso),
        )


def _today_note_id(db: Any) -> str:
    try:
        from thirties_core.lists import ListCatalog
        roles = ListCatalog(db).roles()
        return next((nid for nid, row in roles.items() if row.get("role") == "today"), "")
    except Exception:
        return ""


def _is_today_link(db: Any, note_id: str, current_text: str) -> bool:
    if not note_id or note_id != _today_note_id(db):
        return False
    try:
        from thirties_core.today import TodayLinks
        target = norm(current_text)
        return any(norm(link.get("today_title")) == target for link in TodayLinks(db).all())
    except Exception:
        return False


def origin_of(db: Any, item_id: str, note_id: str, current_text: str) -> str:
    """Return 'app' or 'user'."""
    if _is_today_link(db, note_id, current_text):
        return "app"
    if not item_id:
        return "user"
    try:
        ensure_schema(db)
        with db._get_connection() as conn:
            row = conn.execute(
                "SELECT origin, text_at_add FROM line_origin WHERE item_id = ?",
                (item_id,),
            ).fetchone()
        if row and row["origin"] == "app" and row["text_at_add"] == norm(current_text):
            return "app"
    except Exception as e:
        logger.debug("line_origin lookup failed: %s", e)
    return "user"


def is_app_written(db: Any, item_id: str, note_id: str, current_text: str) -> bool:
    return origin_of(db, item_id, note_id, current_text) == "app"


def backfill_from_writes(db: Any) -> int:
    """One-time safe backfill from joplin_writes into line_origin.

    Only inserts when a unique matching item_ids row exists on the note with equal norm() text.
    """
    ensure_schema(db)
    inserted = 0
    with db._get_connection() as conn:
        if conn.execute("SELECT value FROM sync_meta WHERE key = 'line_origin_backfilled'").fetchone():
            return 0
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "joplin_writes" not in tables or "item_ids" not in tables:
            conn.execute("INSERT OR REPLACE INTO sync_meta (key, value) VALUES ('line_origin_backfilled', '1')")
            return 0
        rows = conn.execute(
            "SELECT note_id, op, added, at FROM joplin_writes WHERE ok = 1 AND note_id IS NOT NULL"
        ).fetchall()
        id_rows = conn.execute("SELECT id, note_id, title FROM item_ids").fetchall()
        by_note_norm: Dict[tuple, list] = {}
        for r in id_rows:
            k = (str(r["note_id"] or ""), norm(r["title"]))
            by_note_norm.setdefault(k, []).append(str(r["id"]))

        for r in rows:
            try:
                op = json.loads(r["op"] or "{}")
                added = json.loads(r["added"] or "[]")
            except ValueError:
                continue
            kind = op.get("op")
            if kind not in _APP_ADD_OPS and not (kind == "agent_edit" and op.get("verb") == "add_line"):
                continue
            nid = str(r["note_id"] or "")
            for line in added:
                nt = norm(line)
                if not nt:
                    continue
                matches = by_note_norm.get((nid, nt), [])
                if len(matches) == 1:
                    conn.execute(
                        "INSERT OR IGNORE INTO line_origin (item_id, origin, note_id, text_at_add, undo_id, at) "
                        "VALUES (?, 'app', ?, ?, NULL, ?)",
                        (matches[0], nid, nt, str(r["at"] or datetime.now(timezone.utc).isoformat())),
                    )
                    inserted += 1
        conn.execute("INSERT OR REPLACE INTO sync_meta (key, value) VALUES ('line_origin_backfilled', '1')")
    return inserted
