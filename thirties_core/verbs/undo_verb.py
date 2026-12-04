"""The `undo` verb: restores DB rows and Joplin notes from one journaled verb call.

Guarantees:
- Checks for subsequent modifications (`changed_since`) unless `partial=true`.
- Restores `spans` through StateDatabase.upsert_span / delete_span (so plan_changes logs the undo).
- Stamps `updated_at = now` on all restored synced rows so LWW sync never resurrects undone changes.
- Restores Joplin notes via unqueue (if pending), exact `revert()`, or context-matched line-level inverse patch.
- Undoing an undo call re-applies the original call (redo).
- Writes `corrections` rows (kind='undo').
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.models import EventSpan
from thirties_core.verbs.envelope import (
    ERR_CHANGED_SINCE,
    ERR_UNKNOWN_ID,
    VerbContext,
    VerbError,
)
from thirties_core.verbs.journal import (
    ensure_schema,
    find_last_undoable,
    get_verb_call,
    inverse_line_patch,
)
from thirties_core.verbs.scope import active_scope

logger = logging.getLogger(__name__)


def _fetch_current_row(conn: Any, tbl: str, pk: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    where = " AND ".join(f'"{k}" = ?' for k in pk.keys())
    row = conn.execute(f'SELECT * FROM main."{tbl}" WHERE {where}', tuple(pk.values())).fetchone()
    return dict(row) if row else None


def _rows_equal(cur: Optional[Dict[str, Any]], expected: Optional[Dict[str, Any]]) -> bool:
    if cur is None and expected is None:
        return True
    if cur is None or expected is None:
        return False
    # Ignore updated_at drift on spans/settings if data matches
    keys = set(cur.keys()) | set(expected.keys())
    for k in keys:
        if k == "rowid":
            continue
        if cur.get(k) != expected.get(k):
            return False
    return True


def _restore_generic_row(
    conn: Any,
    tbl: str,
    pk: Dict[str, Any],
    op: str,
    before: Optional[Dict[str, Any]],
    now_iso: str,
) -> None:
    if op == "insert":
        where = " AND ".join(f'"{k}" = ?' for k in pk.keys())
        conn.execute(f'DELETE FROM main."{tbl}" WHERE {where}', tuple(pk.values()))
        return
    if before is None:
        return
    row = dict(before)
    row.pop("rowid", None)
    if "updated_at" in row and row["updated_at"]:
        row["updated_at"] = now_iso
    cols = list(row.keys())
    col_sql = ", ".join(f'"{c}"' for c in cols)
    ph = ", ".join("?" for _ in cols)
    conn.execute(f'INSERT OR REPLACE INTO main."{tbl}" ({col_sql}) VALUES ({ph})', tuple(row[c] for c in cols))


def _unqueue_outbox(conn: Any, op_ids: List[str]) -> List[str]:
    """Delete pending outbox rows matching op_ids; returns ids actually unqueued."""
    removed = []
    if not op_ids:
        return removed
    rows = conn.execute("SELECT id, op FROM joplin_outbox WHERE state = 'pending'").fetchall()
    wanted = set(op_ids)
    for r in rows:
        try:
            payload = json.loads(r["op"] or "{}")
        except ValueError:
            continue
        if payload.get("_id") in wanted:
            conn.execute("DELETE FROM joplin_outbox WHERE id = ?", (r["id"],))
            removed.append(str(payload["_id"]))
    return removed


def execute_undo(args: Dict[str, Any], ctx: VerbContext, *, undo_id: str, dry_run: bool) -> Dict[str, Any]:
    """Execute inside VerbScope; returns runner payload (not_done, notes, undoes)."""
    db = ctx.scheduler.state_db
    ensure_schema(db)
    scope = active_scope()
    assert scope is not None and scope.conn is not None
    conn = scope.conn
    now_iso = scope.now.astimezone(timezone.utc).isoformat()

    target_arg = str(args.get("id") or "last").strip()
    partial = bool(args.get("partial", False))

    if target_arg == "last":
        target = find_last_undoable(conn)
        if not target:
            raise VerbError(ERR_UNKNOWN_ID, "Nothing recent to undo.")
    else:
        target = get_verb_call(conn, target_arg)
        if not target:
            raise VerbError(ERR_UNKNOWN_ID, f"No recorded change with undo id {target_arg!r}.")
        if target.get("dry_run"):
            raise VerbError(ERR_UNKNOWN_ID, f"{target_arg} was a dry run and changed nothing.")

    target_id = str(target["undo_id"])
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT seq, tbl, pk, op, before, after FROM undo_rows WHERE undo_id = ? ORDER BY seq DESC",
            (target_id,),
        ).fetchall()
    ]
    note_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM undo_notes WHERE undo_id = ? ORDER BY id DESC",
            (target_id,),
        ).fetchall()
    ]

    # Phase 1: check conflicts on DB rows (reverse seq; coalesce per (tbl, pk) to check final 'after' state)
    checked_pks = set()
    conflicts: List[Dict[str, Any]] = []
    restorable_rows: List[Dict[str, Any]] = []
    skipped_pks = set()

    for r in rows:
        tbl = r["tbl"]
        pk_obj = json.loads(r["pk"])
        pk_key = (tbl, r["pk"])
        expected_after = json.loads(r["after"]) if r["after"] else None
        if pk_key not in checked_pks:
            checked_pks.add(pk_key)
            cur = _fetch_current_row(conn, tbl, pk_obj)
            if not _rows_equal(cur, expected_after):
                conflicts.append({
                    "id": f"{tbl}:{r['pk']}",
                    "why": "changed_since: row was modified after this change",
                })
                skipped_pks.add(pk_key)
                continue
        if pk_key not in skipped_pks:
            restorable_rows.append(r)

    # Check Joplin notes for conflicts (plan the revert/patch)
    note_actions: List[Tuple[Dict[str, Any], str, Optional[str]]] = []  # (nr, mode, patched_body)
    api = None
    real_writer = ctx.writer_factory() if ctx.writer_factory else None
    if real_writer is not None:
        api = getattr(real_writer, "api", None)

    for nr in note_rows:
        nid = str(nr["note_id"])
        queued_ids = json.loads(nr.get("queued_ids") or "[]")
        if nr["state"] == "queued" and queued_ids:
            # Check if still pending in outbox
            pending = conn.execute("SELECT id, op FROM joplin_outbox WHERE state = 'pending'").fetchall()
            pending_ids = {json.loads(p["op"]).get("_id") for p in pending if p["op"]}
            if all(qid in pending_ids for qid in queued_ids):
                note_actions.append((nr, "unqueue", None))
                continue
        # Live note check
        cur_body = None
        if api is not None and getattr(api, "up", True):
            try:
                if api.ping():
                    got = api.get_note(nid, fields="id,body")
                    if got and isinstance(got, dict):
                        cur_body = str(got.get("body") or "")
            except Exception:
                cur_body = None
        if cur_body is None and ctx.joplin_engine is not None:
            try:
                for n in ctx.joplin_engine.fetch_active_notes():
                    if str(n.get("id") or "") == nid:
                        cur_body = str(n.get("body") or "")
                        break
            except Exception:
                pass
        if cur_body is None:
            conflicts.append({"id": f"n:{nid}", "why": "changed_since: note unavailable"})
            continue
        if cur_body == nr["after_body"]:
            note_actions.append((nr, "exact", nr["before_body"]))
        else:
            patched = inverse_line_patch(nr["before_body"], nr["after_body"], cur_body)
            if patched is not None:
                note_actions.append((nr, "patch", patched))
            else:
                conflicts.append({
                    "id": f"n:{nid}",
                    "why": f"changed_since: note {nr.get('note_title') or nid} changed since this edit",
                })

    if conflicts and not partial:
        raise VerbError(
            ERR_CHANGED_SINCE,
            f"Cannot undo {target_id} cleanly because {len(conflicts)} item(s) changed since; "
            "pass partial=true to restore the rest.",
            details={"conflicts": conflicts},
        )

    # Phase 2: apply DB restores in reverse seq
    for r in restorable_rows:
        tbl = r["tbl"]
        pk_obj = json.loads(r["pk"])
        before_obj = json.loads(r["before"]) if r["before"] else None
        op = r["op"]
        if tbl == "spans":
            sid = str(pk_obj.get("id") or "")
            scope.tag_reason(f"p:{sid}", "named")
            if op == "insert" or (before_obj is not None and before_obj.get("deleted")):
                db.delete_span(sid, updated_at=now_iso)
            elif before_obj is not None and before_obj.get("data"):
                sp = EventSpan.from_dict(json.loads(before_obj["data"]))
                db.upsert_span(sp, updated_at=now_iso)
        else:
            _restore_generic_row(conn, tbl, pk_obj, op, before_obj, now_iso)

    # Phase 3: apply Joplin restores (via unqueue or staging/live revert)
    notes: List[str] = []
    deferred_note_reverts: List[Dict[str, Any]] = []
    for nr, mode, target_body in note_actions:
        nid = str(nr["note_id"])
        if mode == "unqueue":
            qids = json.loads(nr.get("queued_ids") or "[]")
            if not dry_run:
                _unqueue_outbox(conn, qids)
            notes.append(f"Removed queued edit for {nr.get('note_title') or nid}")
        else:
            assert target_body is not None
            deferred_note_reverts.append({
                "note_id": nid,
                "note_title": nr.get("note_title") or nid,
                "mode": mode,
                "expected": nr["after_body"] if mode == "exact" else None,
                "target_body": target_body,
            })

    # Mark original call undone_by and log corrections (skipped automatically on dry_run rollback)
    if not dry_run:
        conn.execute("UPDATE verb_calls SET undone_by = ? WHERE undo_id = ?", (undo_id, target_id))
        if target.get("origin") == "assistant" and target.get("verb") != "undo":
            orig_items = conn.execute(
                "SELECT item_id, after, before FROM change_items WHERE undo_id = ?",
                (target_id,),
            ).fetchall()
            via = "user_command" if ctx.origin == "user_command" else "undo_verb"
            for oi in orig_items:
                conn.execute(
                    "INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, "
                    "user_set, by_undo_id) "
                    "VALUES (?, ?, ?, 'undo', ?, '', ?, ?, ?)",
                    (now_iso, target_id, oi["item_id"], via, oi["after"], oi["before"], undo_id),
                )

    return {
        "undoes": target_id,
        "not_done": conflicts if partial else [],
        "notes": notes,
        "deferred_note_reverts": deferred_note_reverts,
    }
