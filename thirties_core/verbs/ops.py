"""Shared pure-core write primitives for plan verbs (zero word/regex gates, zero hidden side effects)."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus, new_span_id
from thirties_core.verbs.envelope import (
    ERR_AMBIGUOUS_TITLE,
    ERR_UNKNOWN_ID,
    VerbContext,
    VerbError,
    fmt_hhmm,
    strip_prefix,
)
from thirties_core.verbs.scope import active_scope

logger = logging.getLogger(__name__)


def span_mark(span: EventSpan, db: Any = None, relations: Optional[set] = None) -> str:
    """Derive a plan item's flexibility mark purely from stored data (first match wins)."""
    if getattr(span, "source", "") == "calendar" or span.category == SpanCategory.CALENDAR:
        return "calendar"
    if span.is_firm:
        return "fixed"
    if span.category in (SpanCategory.WORK, SpanCategory.SLEEP):
        return "envelope"
    if getattr(span, "source", "") == "routine" or str(span.id).startswith("routine-"):
        return "routine"
    if span.actual_start is not None or span.time_source in ("running", "auto_done"):
        return "started"
    if _is_user_placed(span, db):
        return "placed_by_user"
    if relations and span.id in relations:
        return "tied"
    return "flexible"


def _is_user_placed(span: EventSpan, db: Any) -> bool:
    if getattr(span, "time_source", "") == "user":
        return True
    if db is None:
        return False
    try:
        from thirties_core.user_placed import is_user_placed
        return bool(is_user_placed(db, span.id))
    except Exception:
        return False


def is_movable_flexible(span: EventSpan, db: Any = None) -> bool:
    """True only for flexible, unstarted, non-fixed, non-calendar, non-routine, non-envelope items."""
    if span.status in (SpanStatus.DONE, SpanStatus.SKIPPED) or span.shown_only:
        return False
    return span_mark(span, db) == "flexible"


def resolve_span(plan: DayPlan, ref: str) -> EventSpan:
    """Resolve `p:<id>` or an exact title match on `plan`; refuses ambiguous names."""
    prefix, raw = strip_prefix(ref)
    if prefix == "p" or not prefix:
        for s in plan.spans:
            if s.id == raw:
                return s
    if prefix == "p":
        cands = [
            {"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt)}
            for s in plan.spans if not s.shown_only
        ][:5]
        raise VerbError(
            ERR_UNKNOWN_ID,
            f"No plan item {ref!r} on {plan.target_date.isoformat()}.",
            candidates=cands,
        )
    # Exact unique title match (case-insensitive)
    needle = raw.strip().lower()
    matches = [s for s in plan.spans if not s.shown_only and s.title.strip().lower() == needle]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        cands = [{"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt)} for s in matches[:5]]
        raise VerbError(
            ERR_AMBIGUOUS_TITLE,
            f"Multiple plan items match {ref!r} on {plan.target_date.isoformat()}; pass the p:... id.",
            candidates=cands,
        )
    cands = [
        {"id": f"p:{s.id}", "title": s.title, "start": fmt_hhmm(s.start_dt)}
        for s in plan.spans if not s.shown_only
    ][:5]
    raise VerbError(
        ERR_UNKNOWN_ID,
        f"No plan item {ref!r} on {plan.target_date.isoformat()}.",
        candidates=cands,
    )


def find_span_any_day(ctx: VerbContext, ref: str, preferred_day: date) -> Tuple[DayPlan, EventSpan]:
    """Find span on preferred_day first, then look up directly in StateDatabase by id."""
    plan, _ = ctx.scheduler.build_day_plan(preferred_day)
    prefix, raw = strip_prefix(ref)
    try:
        sp = resolve_span(plan, ref)
        return plan, sp
    except VerbError:
        if prefix == "p" or raw:
            db_sp = ctx.scheduler.state_db.get_span(raw)
            if db_sp is not None:
                from thirties_core.astronomy import get_diurnal_date
                gen = ctx.scheduler.config.general
                d = get_diurnal_date(db_sp.start_dt, lat=gen.latitude, lon=gen.longitude, tz_name=gen.timezone)
                p2, _ = ctx.scheduler.build_day_plan(d)
                sp2 = next((s for s in p2.spans if s.id == db_sp.id), db_sp)
                return p2, sp2
        raise


def open_stretches(
    plan: DayPlan,
    from_dt: datetime,
    until_dt: datetime,
    *,
    ignore_ids: Optional[set] = None,
) -> List[Tuple[datetime, datetime]]:
    """Compute free stretches in [from_dt, until_dt) around active non-envelope/non-ignored spans."""
    ignore = ignore_ids or set()
    busy: List[Tuple[datetime, datetime]] = []
    for s in plan.spans:
        if s.id in ignore or s.shown_only or s.status in (SpanStatus.SKIPPED,):
            continue
        if s.category == SpanCategory.WORK:
            continue
        if s.end_dt <= from_dt or s.start_dt >= until_dt:
            continue
        busy.append((max(s.start_dt, from_dt), min(s.end_dt, until_dt)))
    busy.sort()
    merged: List[Tuple[datetime, datetime]] = []
    for st, en in busy:
        if merged and st <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], en))
        else:
            merged.append((st, en))
    free: List[Tuple[datetime, datetime]] = []
    cursor = from_dt
    for st, en in merged:
        if st > cursor:
            free.append((cursor, st))
        cursor = max(cursor, en)
    if cursor < until_dt:
        free.append((cursor, until_dt))
    return free


def sleep_start_of(plan: DayPlan) -> datetime:
    sleeps = [s for s in plan.spans if s.category == SpanCategory.SLEEP and s.start_dt > plan.day_start]
    if sleeps:
        return min(s.start_dt for s in sleeps)
    return plan.day_end


def record_day_share(db: Any, day: date, id_a: str, id_b: str) -> None:
    """Persist a day-scoped shares_with pair so report.detect_conflicts won't flag it."""
    key = f"verb_shares:{day.isoformat()}"
    cur = []
    try:
        raw = db.get_shared_setting(key)
        if raw:
            cur = json.loads(raw)
    except Exception:
        cur = []
    pair = sorted((id_a, id_b))
    if pair not in cur:
        cur.append(pair)
        scope = active_scope()
        now_iso = scope.now.isoformat() if scope else datetime.now().isoformat()
        db.set_shared_setting(key, json.dumps(cur), now_iso)


def make_room_for(
    ctx: VerbContext,
    plan: DayPlan,
    blocker: EventSpan,
    *,
    because: str = "make_room",
) -> List[EventSpan]:
    """Move ONLY flexible items overlapping `blocker` to the first free stretch after `blocker.end_dt`.

    Never moves fixed, calendar, routine, started, envelope, or placed_by_user items.
    """
    db = ctx.scheduler.state_db
    scope = active_scope()
    now_iso = scope.now.isoformat() if scope else None
    sleep_end = sleep_start_of(plan)

    overlapping = sorted(
        [
            s for s in plan.spans
            if s.id != blocker.id
            and is_movable_flexible(s, db)
            and s.start_dt < blocker.end_dt
            and s.end_dt > blocker.start_dt
        ],
        key=lambda s: s.start_dt,
    )
    moved: List[EventSpan] = []
    cursor = blocker.end_dt
    for sp in overlapping:
        dur = sp.end_dt - sp.start_dt
        stretches = open_stretches(plan, cursor, sleep_end, ignore_ids={sp.id})
        slot = next(((st, en) for st, en in stretches if (en - st) >= dur), None)
        if slot is None:
            continue  # Leave in place; conflicts_left will report it
        sp.start_dt = slot[0]
        sp.end_dt = slot[0] + dur
        if scope:
            scope.tag_reason(f"p:{sp.id}", because)
        db.upsert_span(sp, updated_at=now_iso)
        cursor = sp.end_dt
        moved.append(sp)
    return moved


def shift_followers(
    ctx: VerbContext,
    plan: DayPlan,
    old_start: datetime,
    new_end: datetime,
    delta: timedelta,
    *,
    exclude_id: str,
    because: str = "shift",
) -> List[EventSpan]:
    """Slide flexible items starting in [old_start, new_end) chain-wise by delta.

    Stops at the first immovable item (fixed, calendar, routine, started, placed_by_user, Sleep).
    """
    if delta <= timedelta(0):
        return []
    db = ctx.scheduler.state_db
    scope = active_scope()
    now_iso = scope.now.isoformat() if scope else None
    sleep_end = sleep_start_of(plan)

    candidates = sorted(
        [s for s in plan.spans if s.id != exclude_id and not s.shown_only and s.start_dt >= old_start],
        key=lambda s: s.start_dt,
    )
    moved: List[EventSpan] = []
    frontier = new_end
    for sp in candidates:
        if sp.start_dt >= frontier:
            break
        if not is_movable_flexible(sp, db):
            break  # Stop at first immovable barrier
        dur = sp.end_dt - sp.start_dt
        target_start = max(sp.start_dt + delta, frontier)
        target_end = target_start + dur
        if target_end > sleep_end:
            break
        # Check if target collides with an immovable barrier
        hits_barrier = any(
            not is_movable_flexible(other, db)
            and other.id != sp.id
            and other.id != exclude_id
            and other.category != SpanCategory.WORK
            and not other.shown_only
            and other.start_dt < target_end
            and other.end_dt > target_start
            for other in plan.spans
        )
        if hits_barrier:
            break
        sp.start_dt = target_start
        sp.end_dt = target_end
        if scope:
            scope.tag_reason(f"p:{sp.id}", because)
        db.upsert_span(sp, updated_at=now_iso)
        frontier = sp.end_dt
        moved.append(sp)
    return moved


def add_today_copy(ctx: VerbContext, span: EventSpan, *, undo_id: Optional[str] = None) -> None:
    """Mirror a span placed on today onto the Joplin Today note (if Joplin writing is enabled)."""
    if ctx.writer_factory is None:
        return
    writer = ctx.writer_factory()
    if writer is None or not getattr(writer, "allowed", False):
        return
    db = ctx.scheduler.state_db
    try:
        from thirties_core.lists import ListCatalog
        roles = ListCatalog(db).roles()
        today_nid = next((nid for nid, r in roles.items() if r.get("role") == "today"), "")
        if not today_nid:
            return
        scope = active_scope()
        if scope:
            scope.tag_reason(f"n:{today_nid}", "today_copy")
        writer.submit({
            "op": "add_task",
            "note_id": today_nid,
            "title": span.title,
            "section": "",
        })
        from thirties_core.models import TaskItem
        from thirties_core.today import TodayLinks
        home = TaskItem(
            id=span.task_id or span.id,
            title=span.title,
            parent_note_id=today_nid,
        )
        TodayLinks(db).link(span.title, home)
    except Exception as e:
        logger.debug("Today copy skipped: %s", e)


def remove_today_copy(ctx: VerbContext, span: EventSpan) -> None:
    """Drop the Today-note twin when a span leaves today."""
    if ctx.writer_factory is None:
        return
    writer = ctx.writer_factory()
    if writer is None or not getattr(writer, "allowed", False):
        return
    db = ctx.scheduler.state_db
    try:
        from thirties_core.lists import ListCatalog
        roles = ListCatalog(db).roles()
        today_nid = next((nid for nid, r in roles.items() if r.get("role") == "today"), "")
        if not today_nid:
            return
        scope = active_scope()
        if scope:
            scope.tag_reason(f"n:{today_nid}", "today_copy")
        writer.submit({
            "op": "remove",
            "note_id": today_nid,
            "title": span.title,
        })
    except Exception as e:
        logger.debug("Today copy removal skipped: %s", e)
