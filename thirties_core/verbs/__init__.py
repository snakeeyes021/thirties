"""Consolidated verb registry and single execution entry point: `verbs.run(name, args, ctx)`.

Every verb call flows through `run()`:
1. Validate arguments against `specs.py` schema.
2. Freeze `now` for the entire call.
3. Open `VerbScope` (BEGIN DEFERRED for reads; BEGIN IMMEDIATE for writes).
4. Execute verb handler inside `plan_log.tool_call(name)` + `model_call()`.
5. Build structured report (`changed`, `conflicts_left`, `facts_broken`, `summary`) purely from capture.
6. Read / dry_run / refusal -> ROLLBACK (zero DB or Joplin mutation).
   Real write -> persist `verb_calls`, `undo_rows`, `change_items`, COMMIT, then submit staged Joplin ops
   and record `undo_notes`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from thirties_core.astronomy import get_current_time, get_diurnal_date
from thirties_core.plan_log import model_call, tool_call
from thirties_core.verbs.envelope import (
    ERR_BAD_ARGS,
    ERR_UNKNOWN_ID,
    VerbContext,
    VerbError,
    err_report,
    new_undo_id,
    ok_read,
    ok_write,
    validate_args,
)
from thirties_core.verbs.journal import (
    ensure_schema as ensure_journal_schema,
    record_undo_notes,
    record_verb_call,
)
from thirties_core.verbs.provenance import ensure_schema as ensure_provenance_schema
from thirties_core.verbs.report import (
    build_summary,
    detect_broken_facts,
    detect_conflicts,
    fold_capture,
)
from thirties_core.verbs.scope import VerbScope, submitting_verb_joplin
from thirties_core.verbs.specs import (
    CLAUDE_EXTRAS,
    READ_ONLY_VERBS,
    SPECS_BY_NAME,
    VERB_SPECS,
    cli_usage,
    gemini_declarations,
    render_verb_menu,
)

logger = logging.getLogger(__name__)

# Handler signature: (args: dict, ctx: VerbContext, *, undo_id: str, dry_run: bool) -> dict
VerbHandler = Callable[..., Dict[str, Any]]

_HANDLERS: Optional[Dict[str, VerbHandler]] = None


def _load_handlers() -> Dict[str, VerbHandler]:
    global _HANDLERS
    if _HANDLERS is not None:
        return _HANDLERS
    from thirties_core.verbs import lists as v_lists
    from thirties_core.verbs import plan as v_plan
    from thirties_core.verbs import read as v_read
    from thirties_core.verbs import record as v_record
    from thirties_core.verbs import rest as v_rest
    from thirties_core.verbs import undo_verb as v_undo

    _HANDLERS = {
        "look": v_read.v_look,
        "find": v_read.v_find,
        "history": v_read.v_history,
        "world": v_read.v_world,
        "place": v_plan.v_place,
        "change": v_plan.v_change,
        "take_off": v_plan.v_take_off,
        "replan": v_plan.v_replan,
        "undo": v_undo.execute_undo,
        "record": v_record.v_record,
        "record_day": v_record.v_record_day,
        "facts": v_record.v_facts,
        "lists": v_lists.v_lists,
        "period": v_rest.v_period,
        "routine": v_rest.v_routine,
        "time_off": v_rest.v_time_off,
        "remind": v_rest.v_remind,
        "quiet": v_rest.v_quiet,
        "memory": v_rest.v_memory,
        "calendar": v_rest.v_calendar,
        "settings": v_rest.v_settings,
    }
    return _HANDLERS


def _is_read_call(name: str, args: Dict[str, Any]) -> bool:
    if name in READ_ONLY_VERBS:
        return True
    if name == "period" and args.get("op") in ("show", "candidates"):
        return True
    if name == "routine" and args.get("op") == "list":
        return True
    return False


def _submit_staged_joplin(
    real_writer: Any,
    staging_ops: List[Dict[str, Any]],
    staged_notes: Dict[str, Any],
    undo_id: str,
    deferred_note_reverts: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Submit staged Joplin ops (or undo note reverts) AFTER DB commit."""
    undo_note_rows: List[Dict[str, Any]] = []
    not_done: List[Dict[str, Any]] = []
    notes: List[str] = []

    if real_writer is None:
        return undo_note_rows, not_done, notes

    # 1. Undo note reverts (exact revert or line-patched put)
    api = getattr(real_writer, "api", None)
    for rev in deferred_note_reverts:
        nid = rev["note_id"]
        try:
            if rev["mode"] == "exact" and rev["expected"] is not None:
                ok = real_writer.revert(nid, rev["expected"], rev["target_body"])
            elif api is not None and api.ping():
                cur = api.get_note(nid, fields="id,body")
                cur_body = str((cur or {}).get("body") or "")
                ok = real_writer._put(nid, cur_body, rev["target_body"]) == "landed"
            else:
                ok = False
            if not ok:
                not_done.append({"id": f"n:{nid}", "why": f"Could not restore note {rev['note_title']} in Joplin"})
        except Exception as e:
            not_done.append({"id": f"n:{nid}", "why": f"Joplin restore error: {e}"})

    # 2. Regular staged ops
    per_note_state: Dict[str, str] = {}
    per_note_queued: Dict[str, List[str]] = {}
    for op in staging_ops:
        stamped = dict(op)
        nid = str(stamped.get("note_id") or "")
        try:
            with submitting_verb_joplin():
                state, msg = real_writer.submit(stamped)
        except Exception as e:
            state, msg = "failed", str(e)
        if state == "done":
            if nid:
                per_note_state.setdefault(nid, "landed")
        elif state == "queued":
            if nid:
                per_note_state[nid] = "queued"
                if stamped.get("_id"):
                    per_note_queued.setdefault(nid, []).append(str(stamped["_id"]))
            notes.append(msg or "Joplin is closed: the list change is queued and lands when it opens.")
        else:
            not_done.append({"id": f"n:{nid}" if nid else "joplin", "why": msg or f"Joplin write {state}"})
            if nid:
                per_note_state[nid] = "failed"

    for nid, sn in staged_notes.items():
        if sn.before_body == sn.after_body:
            continue
        undo_note_rows.append({
            "note_id": nid,
            "note_title": sn.title,
            "before_body": sn.before_body,
            "after_body": sn.after_body,
            "state": per_note_state.get(nid, "landed"),
            "queued_ids": per_note_queued.get(nid, []),
        })
    return undo_note_rows, not_done, notes


def run(name: str, args: Optional[Dict[str, Any]], ctx: VerbContext) -> Dict[str, Any]:
    """Execute one consolidated verb by name and return the canonical JSON-serializable report dict."""
    spec = SPECS_BY_NAME.get(name)
    if spec is None:
        return err_report(
            name,
            VerbError(ERR_UNKNOWN_ID, f"Unknown verb {name!r}. Available: {', '.join(SPECS_BY_NAME)}."),
        )

    dry_run = bool((args or {}).get("dry_run", False))
    try:
        clean_args = validate_args(args, spec["schema"])
    except VerbError as e:
        return err_report(name, e, dry_run=dry_run)

    is_read = _is_read_call(name, clean_args)
    if is_read:
        dry_run = False

    db = ctx.scheduler.state_db
    ensure_journal_schema(db)
    ensure_provenance_schema(db)

    tz = getattr(ctx.scheduler, "tz", None) or timezone.utc
    now = get_current_time(tz)
    now_utc_iso = now.astimezone(timezone.utc).isoformat()
    gen = getattr(ctx.scheduler.config, "general", None)
    lat = getattr(gen, "latitude", 40.7128)
    lon = getattr(gen, "longitude", -74.0060)
    plan_date = get_diurnal_date(now, lat=lat, lon=lon, tz_name=tz)
    undo_id = new_undo_id(dry_run=dry_run) if not is_read else ""
    corrects = clean_args.get("corrects")

    handlers = _load_handlers()
    handler = handlers[name]
    real_writer = ctx.writer_factory() if ctx.writer_factory else None

    try:
        with VerbScope(
            db.db_path,
            is_write=not is_read,
            dry_run=dry_run,
            now=now,
            real_writer=real_writer,
            joplin_engine=ctx.joplin_engine,
            db=db,
        ) as scope:
            with tool_call(name, ctx.message), model_call():
                out = handler(clean_args, ctx, undo_id=undo_id, dry_run=dry_run) or {}

            if is_read:
                # Reads always roll back -> pure by construction.
                scope.rollback()
                data = out.get("data", out)
                return ok_read(name, data)

            captured = scope.captured_rows()
            staged_notes = scope.staging_writer.notes if scope.staging_writer else {}
            staged_ops = list(scope.staging_writer.ops) if scope.staging_writer else []

            changed = fold_capture(captured, staged_notes, scope.reasons, db, dry_run=dry_run)

            # Determine touched days and changed span ids for conflicts & broken facts
            changed_span_ids = set()
            touched_day_isos = set()
            for ch in changed:
                if ch.get("kind") == "plan":
                    raw_sid = str(ch.get("id") or "")
                    if raw_sid.startswith("p:"):
                        changed_span_ids.add(raw_sid[2:])
                    for side in (ch.get("after"), ch.get("before")):
                        if isinstance(side, dict) and side.get("day"):
                            touched_day_isos.add(side["day"])
            for r in captured:
                if r["tbl"] == "spans":
                    pk = json.loads(r["pk"])
                    if pk.get("id"):
                        changed_span_ids.add(str(pk["id"]))

            from datetime import date as _date
            touched_days = []
            for d_iso in sorted(touched_day_isos):
                try:
                    touched_days.append(_date.fromisoformat(d_iso))
                except ValueError:
                    pass
            if not touched_days and changed_span_ids:
                touched_days = [plan_date]

            conflicts = detect_conflicts(ctx.scheduler, touched_days, changed_span_ids)
            if out.get("extra_conflicts"):
                conflicts.extend(out["extra_conflicts"])
            facts_broken = detect_broken_facts(ctx.scheduler, touched_days, changed_span_ids)
            extra_notes = list(out.get("notes") or [])
            extra_not_done = list(out.get("not_done") or [])
            summary = out.get("summary") or build_summary(name, changed, dry_run=dry_run)

            report = ok_write(
                name,
                summary=summary,
                changed=changed,
                conflicts_left=conflicts,
                facts_broken=facts_broken,
                not_done=extra_not_done,
                notes=extra_notes,
                undo_id=undo_id,
                dry_run=dry_run,
            )

            if dry_run:
                scope.rollback()
            else:
                record_verb_call(
                    scope.conn,
                    undo_id=undo_id,
                    at_iso=now_utc_iso,
                    verb=name,
                    args=clean_args,
                    origin=ctx.origin,
                    brain=ctx.brain,
                    turn_id=ctx.turn_id,
                    plan_date=plan_date.isoformat(),
                    message=ctx.message,
                    dry_run=False,
                    ok=True,
                    summary=summary,
                    report=report,
                    captured_rows=captured,
                    change_items=changed,
                    corrects=corrects,
                    undoes=out.get("undoes"),
                )
                scope.commit()

        # --- a replan of today, noted so evening suggestions don't follow it (replanned.py) ---
        if name == "replan" and not dry_run and clean_args.get("day") in (None, "", "today", plan_date.isoformat()):
            from thirties_core.replanned import mark
            mark(db, now)
        # Post-scope actions (after DB transaction closed)
        if dry_run:
            # Record dry-run metadata in its own tiny transaction after ROLLBACK
            with db._get_connection() as conn:
                record_verb_call(
                    conn,
                    undo_id=undo_id,
                    at_iso=now_utc_iso,
                    verb=name,
                    args=clean_args,
                    origin=ctx.origin,
                    brain=ctx.brain,
                    turn_id=ctx.turn_id,
                    plan_date=plan_date.isoformat(),
                    message=ctx.message,
                    dry_run=True,
                    ok=True,
                    summary=summary,
                    report=report,
                    captured_rows=[],
                    change_items=[],
                    corrects=None,
                    undoes=None,
                )
            return report

        # Submit staged Joplin ops / undo note reverts now that DB committed
        deferred_reverts = list(out.get("deferred_note_reverts") or [])
        if staged_ops or deferred_reverts:
            undo_note_rows, j_not_done, j_notes = _submit_staged_joplin(
                real_writer, staged_ops, staged_notes, undo_id, deferred_reverts
            )
            if undo_note_rows:
                record_undo_notes(db, undo_id, undo_note_rows)
            if j_not_done:
                report["not_done"].extend(j_not_done)
            if j_notes:
                report["notes"].extend(j_notes)

        if ctx.on_change and report["changed"]:
            try:
                ctx.on_change()
            except Exception as e:
                logger.warning("Verb on_change callback failed: %s", e)
        return report

    except VerbError as e:
        return err_report(name, e, dry_run=dry_run)
    except Exception as e:
        logger.exception("Verb %s failed unexpectedly", name)
        return err_report(
            name,
            VerbError(ERR_BAD_ARGS, f"{name} failed ({type(e).__name__}): {e}"),
            dry_run=dry_run,
        )


__all__ = [
    "CLAUDE_EXTRAS",
    "READ_ONLY_VERBS",
    "SPECS_BY_NAME",
    "VERB_SPECS",
    "VerbContext",
    "VerbError",
    "cli_usage",
    "gemini_declarations",
    "render_verb_menu",
    "run",
]
