"""Build structured verb reports (changed, conflicts_left, facts_broken, summary) from capture.

`changed[]` is ALWAYS derived from VerbScope's TEMP-trigger capture + StagingWriter diffs,
never hand-written by verb code, so no write can go unreported.
"""

from __future__ import annotations

import difflib
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.models import EventSpan, SpanCategory, SpanStatus
from thirties_core.verbs.envelope import fmt_hhmm
from thirties_core.verbs.provenance import norm as norm_line, origin_of

logger = logging.getLogger(__name__)

# Bookkeeping tables whose rows fold into the main item or are whitelisted as bookkeeping.
BOOKKEEPING_TABLES = frozenset({
    "task_history",
    "outcome_context",
    "done_filed",
    "today_links",
    "if_time_days",
    "day_meta",
    "put_offs",
    "sync_meta",
    "line_origin",
})


def _span_view(raw_data: Optional[str]) -> Dict[str, Any]:
    if not raw_data:
        return {}
    try:
        d = json.loads(raw_data)
    except ValueError:
        return {}
    if not isinstance(d, dict):
        return {}
    start = str(d.get("start_dt") or "")
    end = str(d.get("end_dt") or "")
    out: Dict[str, Any] = {
        "day": start[:10] if len(start) >= 10 else "",
        "start": start[11:16] if len(start) >= 16 else "",
        "end": end[11:16] if len(end) >= 16 else "",
        "status": str(d.get("status") or "planned"),
        "title": str(d.get("title") or ""),
    }
    if d.get("actual_start"):
        out["actual_start"] = str(d["actual_start"])[11:16]
    if d.get("actual_end"):
        out["actual_end"] = str(d["actual_end"])[11:16]
    if d.get("last_going"):
        out["last_going"] = str(d["last_going"])[11:16]
    if d.get("expected_end"):
        out["expected_end"] = str(d["expected_end"])[11:16]
    return out


def _describe_span_change(before: Dict[str, Any], after: Dict[str, Any]) -> Tuple[str, List[str]]:
    if not before and after:
        return "added", ["start", "end", "title"]
    if before and not after:
        return "removed", ["deleted"]
    kinds = []
    fields = []
    if before.get("title") != after.get("title"):
        kinds.append("renamed")
        fields.append("title")
    if (before.get("day"), before.get("start"), before.get("end")) != (
        after.get("day"),
        after.get("start"),
        after.get("end"),
    ):
        kinds.append("moved" if before.get("start") != after.get("start") or before.get("day") != after.get("day") else "resized")
        if before.get("start") != after.get("start"):
            fields.append("start")
        if before.get("end") != after.get("end"):
            fields.append("end")
        if before.get("day") != after.get("day"):
            fields.append("day")
    if before.get("status") != after.get("status"):
        kinds.append(f"marked {after.get('status')}")
        fields.append("status")
    if before.get("actual_start") != after.get("actual_start") or before.get("actual_end") != after.get("actual_end"):
        kinds.append("actual time recorded")
        fields.append("actual_time")
    if before.get("last_going") != after.get("last_going") or before.get("expected_end") != after.get("expected_end"):
        kinds.append("still going noted")
        fields.append("last_going")
    return (", ".join(kinds) or "updated"), fields


def _table_kind(tbl: str, pk_obj: Dict[str, Any], row_obj: Dict[str, Any]) -> Tuple[str, str, str]:
    """Return (kind, item_id, title)."""
    if tbl == "spans":
        sid = str(pk_obj.get("id") or row_obj.get("id") or "")
        data = json.loads(row_obj.get("data") or "{}") if row_obj.get("data") else {}
        return "plan", f"p:{sid}", str(data.get("title") or sid)
    if tbl in ("item_facts", "span_facts", "sharing_rules"):
        key = str(
            pk_obj.get("item") or pk_obj.get("name") or pk_obj.get("title")
            or pk_obj.get("span_id") or pk_obj.get("id") or pk_obj.get("key")
            or row_obj.get("title") or row_obj.get("name") or ""
        )
        return "fact", f"fact:{tbl}:{key}", key or tbl
    if tbl == "energy_log":
        eid = str(pk_obj.get("id") or pk_obj.get("plan_date") or pk_obj.get("rowid") or "")
        return "fact", f"energy:{eid}", f"energy ({row_obj.get('level', '')}/5)"
    if tbl in ("day_list_ahead", "open_pool"):
        key = str(pk_obj.get("id") or pk_obj.get("task_id") or pk_obj.get("title") or json.dumps(pk_obj))
        return "plan", f"{tbl}:{key}", str(row_obj.get("title") or key)
    if tbl == "routine_plans":
        name = str(row_obj.get("title") or pk_obj.get("note_id") or "")
        return "routine", f"routine:{name}", name
    if tbl == "daily_anchors":
        name = str(pk_obj.get("name") or pk_obj.get("id") or "")
        return "anchor", f"anchor:{name}", name
    if tbl == "reminders":
        rid = str(pk_obj.get("id") or "")
        return "reminder", f"r:{rid}", str(row_obj.get("text") or rid)
    if tbl == "checkin_mutes":
        mid = str(pk_obj.get("id") or pk_obj.get("scope") or "")
        return "mute", f"mute:{mid}", mid
    if tbl == "memory_notes":
        mid = str(pk_obj.get("id") or "")
        return "memory", f"m:{mid}", str(row_obj.get("text") or mid)[:80]
    if tbl == "profile_sections":
        sec = str(pk_obj.get("section") or pk_obj.get("name") or "")
        kind = "rule" if sec.lower() == "approved rules" else "profile"
        return kind, f"profile:{sec}", sec
    if tbl in ("horizon_plan", "horizon_marks", "item_urgency"):
        key = str(pk_obj.get("task_id") or pk_obj.get("id") or pk_obj.get("period") or json.dumps(pk_obj))
        return ("period" if tbl == "horizon_plan" else "fact"), f"{tbl}:{key}", key
    if tbl in ("shared_settings", "local_settings"):
        key = str(pk_obj.get("key") or "")
        kind = "hold" if "hold" in key.lower() else ("time_off" if any(w in key.lower() for w in ("on_site", "days_off", "away")) else "setting")
        return kind, f"setting:{key}", key
    if tbl == "event_decisions":
        eid = str(pk_obj.get("event_id") or "")
        return "calendar", f"p:{eid}", eid
    if tbl in ("people", "people_contacts"):
        pid = str(pk_obj.get("id") or pk_obj.get("name") or "")
        return "contact", f"person:{pid}", str(row_obj.get("name") or pid)
    if tbl == "engineer_notes":
        nid = str(pk_obj.get("id") or pk_obj.get("rowid") or "")
        return "memory", f"dev_note:{nid}", str(row_obj.get("text") or "developer note")[:80]
    if tbl in ("list_roles", "dropbox_scope"):
        nid = str(pk_obj.get("note_id") or "")
        return "setting", f"list_role:{nid}", str(row_obj.get("title") or nid)
    return "other", f"{tbl}:{json.dumps(pk_obj, sort_keys=True)}", tbl


def _lookup_line_id(db: Any, note_id: str, line_text: str) -> str:
    """Look up a unique item_ids row for (note_id, norm(line_text)) so provenance resolves accurately."""
    if db is None or not note_id:
        return ""
    want = norm_line(line_text)
    if not want:
        return ""
    try:
        with db._get_connection() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "item_ids" not in tables:
                return ""
            rows = conn.execute("SELECT id, text FROM item_ids WHERE note_id = ?", (note_id,)).fetchall()
            matches = [str(r["id"]) for r in rows if norm_line(r["text"]) == want]
            if len(matches) == 1:
                return matches[0]
    except Exception:
        pass
    return ""


def fold_capture(
    captured_rows: List[Dict[str, Any]],
    staged_notes: Dict[str, Any],
    reasons: Dict[str, str],
    db: Any,
    *,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """Fold raw SQLite row captures + staged Joplin note diffs into human-level `changed[]` items."""
    # Coalesce multiple row writes to the same (tbl, pk) -> first before, last after
    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str]] = []
    for r in captured_rows:
        tbl = str(r["tbl"])
        if tbl == "sync_meta":
            pk_chk = json.loads(r["pk"]) if r["pk"] else {}
            if pk_chk.get("key") != "open_pool":
                continue
        elif tbl in BOOKKEEPING_TABLES:
            continue
        k = (tbl, str(r["pk"]))
        if k not in by_key:
            by_key[k] = {
                "tbl": tbl,
                "pk": r["pk"],
                "first_op": r["op"],
                "last_op": r["op"],
                "before": r["before"],
                "after": r["after"],
            }
            order.append(k)
        else:
            by_key[k]["last_op"] = r["op"]
            by_key[k]["after"] = r["after"]

    changed: List[Dict[str, Any]] = []
    new_counter = 0
    for k in order:
        rec = by_key[k]
        tbl = rec["tbl"]
        pk_obj = json.loads(rec["pk"]) if rec["pk"] else {}
        b_row = json.loads(rec["before"]) if rec["before"] else None
        a_row = json.loads(rec["after"]) if rec["after"] else None

        if tbl == "sync_meta" and pk_obj.get("key") == "open_pool":
            def _pool_map(row_obj):
                if not row_obj or not row_obj.get("value"):
                    return {}
                try:
                    data = json.loads(row_obj["value"])
                    return data if isinstance(data, dict) else {}
                except ValueError:
                    return {}
            b_pool = _pool_map(b_row)
            a_pool = _pool_map(a_row)
            for item_key in sorted(set(b_pool) | set(a_pool)):
                bi = b_pool.get(item_key)
                ai = a_pool.get(item_key)
                if bi == ai:
                    continue
                title = (ai or bi or {}).get("title") or item_key
                change_txt = "added" if bi is None else ("removed" if ai is None else "updated")
                changed.append({
                    "id": f"bt:{item_key}",
                    "kind": "before_today",
                    "title": title,
                    "because": reasons.get(f"bt:{item_key}") or "named",
                    "change": change_txt,
                    "fields": sorted(set((bi or {}).keys()) | set((ai or {}).keys())),
                    "before": bi,
                    "after": ai,
                })
            continue

        if tbl == "spans":
            b_deleted = bool(b_row and b_row.get("deleted"))
            a_deleted = bool(a_row and a_row.get("deleted"))
            b_view = {} if (b_row is None or b_deleted) else _span_view(b_row.get("data"))
            a_view = {} if (a_row is None or a_deleted) else _span_view(a_row.get("data"))
            if b_view == a_view:
                continue
            sid = str(pk_obj.get("id") or "")
            raw_id = f"p:{sid}"
            display_id = raw_id
            if dry_run and not b_view and a_view:
                new_counter += 1
                display_id = f"new:{new_counter}"
            title = a_view.get("title") or b_view.get("title") or sid
            change_txt, fields = _describe_span_change(b_view, a_view)
            because = reasons.get(raw_id) or reasons.get(sid) or "named"
            changed.append({
                "id": display_id,
                "kind": "plan",
                "title": title,
                "because": because,
                "change": change_txt,
                "fields": fields,
                "before": b_view,
                "after": a_view,
            })
            continue

        if b_row == a_row:
            continue
        ref_row = a_row or b_row or {}
        kind, item_id, title = _table_kind(tbl, pk_obj, ref_row)
        op_word = "added" if b_row is None else ("removed" if a_row is None else "updated")
        because = reasons.get(item_id) or "named"
        changed.append({
            "id": item_id,
            "kind": kind,
            "title": title,
            "because": because,
            "change": op_word,
            "fields": [tbl],
            "before": b_row or {},
            "after": a_row or {},
        })

    # Staged Joplin note diffs -> line-level entries with provenance (`origin`: 'app' | 'user')
    for nid, sn in staged_notes.items():
        if sn.before_body == sn.after_body:
            continue
        b_lines = sn.before_body.splitlines()
        a_lines = sn.after_body.splitlines()
        sm = difflib.SequenceMatcher(None, b_lines, a_lines)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            if tag == "insert":
                for line in a_lines[j1:j2]:
                    if not line.strip():
                        continue
                    item_id = f"n:{nid}"
                    because = reasons.get(item_id) or reasons.get(f"note:{nid}") or "named"
                    changed.append({
                        "id": item_id,
                        "kind": "line",
                        "title": line.strip()[:120],
                        "note": sn.title or nid,
                        "origin": "app",
                        "because": because,
                        "change": "added",
                        "fields": ["line"],
                        "before": {},
                        "after": {"text": line.strip(), "note": sn.title or nid},
                    })
            elif tag == "delete":
                for line in b_lines[i1:i2]:
                    if not line.strip():
                        continue
                    lid = _lookup_line_id(db, nid, line)
                    orig = origin_of(db, lid, nid, line)
                    item_id = f"l:{lid}" if lid else f"n:{nid}"
                    because = reasons.get(item_id) or reasons.get(f"note:{nid}") or "named"
                    changed.append({
                        "id": item_id,
                        "kind": "line",
                        "title": line.strip()[:120],
                        "note": sn.title or nid,
                        "origin": orig,
                        "because": because,
                        "change": "removed",
                        "fields": ["line"],
                        "before": {"text": line.strip(), "note": sn.title or nid},
                        "after": {},
                    })
            elif tag == "replace":
                old_seg = [l for l in b_lines[i1:i2] if l.strip()]
                new_seg = [l for l in a_lines[j1:j2] if l.strip()]
                for idx in range(max(len(old_seg), len(new_seg))):
                    ol = old_seg[idx] if idx < len(old_seg) else ""
                    nl = new_seg[idx] if idx < len(new_seg) else ""
                    lid = _lookup_line_id(db, nid, ol) if ol else ""
                    orig = origin_of(db, lid, nid, ol) if ol else "app"
                    if ol and nl and norm_line(ol) == norm_line(nl):
                        chg = "ticked" if "[x]" in nl.lower() and "[x]" not in ol.lower() else (
                            "unticked" if "[ ]" in nl and "[x]" in ol.lower() else "edited"
                        )
                    elif ol and nl:
                        chg = "edited"
                    elif nl:
                        chg = "added"
                    else:
                        chg = "removed"
                    item_id = f"l:{lid}" if lid else f"n:{nid}"
                    because = reasons.get(item_id) or reasons.get(f"note:{nid}") or "named"
                    changed.append({
                        "id": item_id,
                        "kind": "line",
                        "title": (nl or ol).strip()[:120],
                        "note": sn.title or nid,
                        "origin": orig,
                        "because": because,
                        "change": chg,
                        "fields": ["line"],
                        "before": {"text": ol.strip()} if ol else {},
                        "after": {"text": nl.strip()} if nl else {},
                    })

    return changed


def detect_conflicts(
    scheduler: Any,
    touched_days: List[Any],
    changed_span_ids: set,
) -> List[Dict[str, Any]]:
    """Report overlaps on touched days involving any changed span, skipping allowed pairs."""
    if not scheduler or not touched_days or not changed_span_ids:
        return []
    conflicts: List[Dict[str, Any]] = []
    seen_pairs = set()
    db = scheduler.state_db
    for day in touched_days:
        plan, _ = scheduler.build_day_plan(day)
        active = [
            s for s in plan.spans
            if not s.shown_only and s.status not in (SpanStatus.SKIPPED, SpanStatus.DONE)
        ]
        # Read day-scoped shares_with facts if any
        shared_pairs = _load_day_shares(db, day.isoformat())
        for i, a in enumerate(active):
            for b in active[i + 1 :]:
                if a.id not in changed_span_ids and b.id not in changed_span_ids:
                    continue
                if a.end_dt <= b.start_dt or b.end_dt <= a.start_dt:
                    continue
                # Envelopes (Work/Sleep) don't conflict unless exclusive
                if a.category in (SpanCategory.WORK, SpanCategory.SLEEP) or b.category in (SpanCategory.WORK, SpanCategory.SLEEP):
                    continue
                pair_key = tuple(sorted((a.id, b.id)))
                if pair_key in seen_pairs or pair_key in shared_pairs:
                    continue
                seen_pairs.add(pair_key)
                ov_start = max(a.start_dt, b.start_dt)
                ov_end = min(a.end_dt, b.end_dt)
                reasons = []
                for s in (a, b):
                    if getattr(s, "source", "") == "calendar" or s.category == SpanCategory.CALENDAR:
                        reasons.append(f"{s.title} is a calendar event")
                    elif s.is_firm:
                        reasons.append(f"{s.title} is fixed")
                why = "overlap" + ("; " + ", ".join(reasons) if reasons else "")
                conflicts.append({
                    "ids": [f"p:{a.id}", f"p:{b.id}"],
                    "at": f"{fmt_hhmm(ov_start)}–{fmt_hhmm(ov_end)}",
                    "titles": [a.title, b.title],
                    "why": why,
                })
    return conflicts


def _load_day_shares(db: Any, day_iso: str) -> set:
    out = set()
    try:
        raw = db.get_shared_setting(f"verb_shares:{day_iso}")
        if raw:
            for pair in json.loads(raw):
                if isinstance(pair, list) and len(pair) == 2:
                    out.add(tuple(sorted((str(pair[0]), str(pair[1])))))
    except Exception:
        pass
    return out


def detect_broken_facts(
    scheduler: Any,
    touched_days: List[Any],
    changed_span_ids: set,
) -> List[Dict[str, Any]]:
    """Check stored facts (daylight, not_before, done_by, fixed_at) on changed spans; report only."""
    if not scheduler or not touched_days or not changed_span_ids:
        return []
    broken: List[Dict[str, Any]] = []
    db = scheduler.state_db
    try:
        from thirties_core.item_facts import ItemFacts
        facts_store = ItemFacts(db)
    except Exception:
        return []

    for day in touched_days:
        plan, _ = scheduler.build_day_plan(day)
        by_id = {s.id: s for s in plan.spans}
        for sid in changed_span_ids:
            sp = by_id.get(sid)
            if sp is None or sp.status in (SpanStatus.DONE, SpanStatus.SKIPPED):
                continue
            item_facts = {}
            try:
                all_f = facts_store.for_day(day)
                item_facts = all_f.get(sp.title.lower(), {}) or all_f.get(sp.id, {}) or {}
            except Exception:
                item_facts = {}
            if not item_facts:
                continue
            if item_facts.get("daylight"):
                if sp.start_dt < plan.sunrise or sp.end_dt > plan.sunset:
                    broken.append({
                        "id": f"p:{sp.id}",
                        "fact": "daylight",
                        "detail": (
                            f"{sp.title} needs daylight ({fmt_hhmm(plan.sunrise)}–{fmt_hhmm(plan.sunset)}), "
                            f"placed {fmt_hhmm(sp.start_dt)}–{fmt_hhmm(sp.end_dt)}"
                        ),
                    })
    return broken


def build_summary(verb: str, changed: List[Dict[str, Any]], *, dry_run: bool = False) -> str:
    """One concise human-readable line built purely from `changed[]`."""
    prefix = "[dry run] " if dry_run else ""
    if not changed:
        return f"{prefix}{verb}: no changes."
    parts = []
    for item in changed[:6]:
        title = item.get("title") or item.get("id") or "item"
        chg = item.get("change") or "updated"
        if item.get("kind") == "plan":
            a = item.get("after") or {}
            b = item.get("before") or {}
            if chg == "removed":
                parts.append(f"Removed {title}")
            elif chg == "added" and a.get("start"):
                parts.append(f"Added {title} ({a['start']}–{a.get('end', '')})")
            elif a.get("start") and b.get("start") and (a["start"], a.get("end")) != (b["start"], b.get("end")):
                parts.append(f"{title} {b['start']}–{b.get('end', '')} -> {a['start']}–{a.get('end', '')}")
            else:
                parts.append(f"{title}: {chg}")
        elif item.get("kind") == "line":
            note = item.get("note") or "list"
            parts.append(f"{chg.capitalize()} line '{title[:50]}' in {note}")
        else:
            parts.append(f"{title}: {chg}")
    if len(changed) > 6:
        parts.append(f"+{len(changed) - 6} more")
    return prefix + "; ".join(parts) + "."
