"""The morning: read-only facts gathering and once-a-day completion markers.

On the user's first message of the day, code resets the Today note and hands due routines, anchors, and morning
facts to the assistant so the model plans the day. Only when no model is reachable (offline morning) does code
place routines and anchors as data alone.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

MORNING_OFFLINE = (
    "I couldn't reach the assistant to plan today. Your routines and appointments are on as usual; "
    "tell me when you'd like the rest planned."
)


def done_key(day) -> str:
    return f"rollover_offered:{day.isoformat()}"


def is_done(db, day) -> bool:
    return bool(db is not None and db.get_sync_meta(done_key(day)))


def mark_done(db, day, now: datetime, how: str = "1") -> None:
    """After the morning has gone out (never before: a failed morning is tried again)."""
    db.set_sync_meta(done_key(day), how)
    db.set_sync_meta("morning_sent_at", now.isoformat())


def invites_text(plan) -> str:
    """Today's calendar invites not answered yet, for the morning's facts: the user decides, once."""
    from thirties_core.clock import format_clock
    pending = sorted((s for s in plan.spans if s.tentative and not s.shown_only), key=lambda s: s.start_dt)
    if not pending:
        return ""
    return ("Calendar invites not answered yet (ask once whether the user is going; resolve_calendar_event "
            "records it): " + "; ".join(f"{s.title}, {format_clock(s.start_dt)}" for s in pending) + ".")


def _pinned_today_text(manager: Any, day) -> str:
    """Read-only list of items pinned for today in horizon plans (no placement)."""
    db = manager.scheduler.state_db if manager.scheduler is not None else None
    if db is None:
        return ""
    try:
        from thirties_core.horizons import HorizonPlanner, period_of
        planner = HorizonPlanner(manager.tools)
        plan = planner.load(period_of("day", day, planner.week_start))
        items = list(getattr(plan, "items", []) or []) if plan is not None else []
        if not items:
            return ""
        names = [f"{getattr(i, 'title', '')} ({getattr(i, 'task_id', '')})" if getattr(i, "task_id", "")
                 else str(getattr(i, "title", "")) for i in items if getattr(i, "title", "")]
        return ("Pinned for today: " + "; ".join(names) + ".") if names else ""
    except Exception as e:
        logger.debug("Couldn't read pinned-for-today items: %s", e)
        return ""


def leftovers_facts(manager: Any) -> str:
    """Read-only list of unmarked/skipped items from the past few days for the assistant to triage on the
    morning turn (never auto-filed into Before today by Python)."""
    db = manager.scheduler.state_db if manager.scheduler is not None else None
    plan = getattr(manager, "day_plan", None)
    if db is None or plan is None:
        return ""
    try:
        from datetime import timedelta
        from thirties_core.carry import DROPPED, OpenPool
        from thirties_core.models import SpanCategory, SpanStatus
        planned_now = {s.task_id for s in plan.spans if s.task_id and not s.shown_only}
        planned_titles = {s.title.strip().lower() for s in plan.spans if not s.shown_only}
        pool = OpenPool(db).all()
        done_ids: dict = {}
        done_titles: dict = {}
        for d in list(db.get_spans_between(plan.day_start - timedelta(days=3), plan.day_end)) + list(plan.spans):
            if d.status != SpanStatus.DONE:
                continue
            stamp = d.actual_end or d.actual_start or d.start_dt
            if d.task_id:
                done_ids[d.task_id] = max(stamp, done_ids.get(d.task_id, stamp))
            tk = d.title.strip().lower()
            done_titles[tk] = max(stamp, done_titles.get(tk, stamp))
        tasks_by_id = {t.id: t for t in (getattr(getattr(manager.tools, "services", None), "tasks", None) or [])
                       if getattr(t, "id", None)}
        if not tasks_by_id:
            je = getattr(getattr(manager.tools, "services", None), "joplin", None)
            if je is not None and callable(getattr(je, "fetch_active_notes", None)):
                from thirties_core.joplin_engine import checklist_tasks
                for n in je.fetch_active_notes() or []:
                    for t in checklist_tasks(str(n.get("id", "")), str(n.get("title", "")),
                                             str(n.get("source_notebook", "")), str(n.get("body", "")), []):
                        tasks_by_id[t.id] = t
        lines = []
        seen: set = set()
        for s in sorted(db.get_spans_between(plan.day_start - timedelta(days=3), plan.day_start),
                        key=lambda x: x.start_dt):
            if s.is_envelope or s.category == SpanCategory.CALENDAR or s.shown_only or s.source == "calendar":
                continue
            tk = s.title.strip().lower()
            finished = max([t for t in (done_ids.get(s.task_id or ""), done_titles.get(tk)) if t is not None],
                           default=None)
            if finished is not None and finished >= s.start_dt:
                continue
            if s.status == SpanStatus.PLANNED and s.time_source not in ("running", "auto_done"):
                state = "unmarked"
            elif s.status == SpanStatus.SKIPPED:
                state = "skipped"
            else:
                continue
            key = s.task_id or tk
            if key in seen or (s.task_id and s.task_id in planned_now) or tk in planned_titles:
                continue
            rec = pool.get(tk)
            if rec is not None and (rec.get("horizon") in (DROPPED, "gone") or rec.get("settled")
                                    or not rec.get("unknown")):
                continue
            seen.add(key)
            meta = [f"p:{s.id}", s.start_dt.strftime("%Y-%m-%d %H:%M"), state]
            task = tasks_by_id.get(s.task_id or "")
            if task is not None:
                meta.append(f"source l:{task.id}")
                where = [p for p in [getattr(task, "parent_note_title", ""),
                                     getattr(task, "section", ""),
                                     *(getattr(task, "path", None) or [])] if p]
                if where:
                    meta.append("list: " + " / ".join(where))
            lines.append(f"- {s.title} ({'; '.join(meta)})")
        if not lines:
            return ""
        return (
            "Unfinished items from recent days (not yet on Before today — judge each one: skip meals, "
            "events whose time has passed, and evergreen leisure unless active prerequisites; schedule what "
            "belongs today directly with clean standalone titles, and file remaining real tasks onto Before today "
            "via take_off to=\"set_aside\" with a concrete timeframe and brief reason):\n"
            + "\n".join(lines)
        )
    except Exception as e:
        logger.warning("Couldn't read morning leftovers facts: %s", e)
        return ""


def gather(manager: Any, setup_summary: str = "") -> str:
    """Context snapshot for the morning moment. Strictly read-only: nothing is placed or modified.
    ``setup_summary``: due routines and anchors for the assistant to place (or offline setup summary)."""
    db = manager.scheduler.state_db if manager.scheduler is not None else None
    assistant = manager.tools.assistant
    day = manager.day_plan.target_date
    parts = []
    if setup_summary:
        parts.append(setup_summary)
    if db is not None:
        name = db.get_sync_meta(f"holiday:{day.isoformat()}")
        if name:
            parts.append(f"Holiday today: {name} (Work is left off unless the user says they are working).")
    if assistant is not None:
        from thirties_core import away_periods
        try:
            away = away_periods.morning_facts(assistant, day)
            if away:
                parts.append(away)
        except Exception as e:
            logger.warning("Couldn't read time away facts: %s", e)
        from thirties_core.day_lists import planned_ahead_text
        try:
            ahead = planned_ahead_text(assistant)
            if ahead:
                parts.append(ahead)
        except Exception as e:
            logger.warning("Couldn't read planned-ahead facts: %s", e)
        try:
            unhomed = assistant.unhomed_today_lines()
            if unhomed:
                parts.append("Lines typed directly on Today with no home list yet (file each onto the right list or "
                             "Drop Box, or ask once if it's just for today): " + "; ".join(unhomed) + ".")
        except Exception as e:
            logger.warning("Couldn't read unhomed Today lines: %s", e)
    from thirties_core.calendar_engine import unread_text
    unread = unread_text(manager.day_plan.calendar_unread)
    if unread:
        parts.append(unread)
    invites = invites_text(manager.day_plan)
    if invites:
        parts.append(invites)
    pinned = _pinned_today_text(manager, day)
    if pinned:
        parts.append(pinned)
    left = leftovers_facts(manager)
    if left:
        parts.append(left)
    return "\n\n".join(p for p in parts if p)


__all__ = ["MORNING_OFFLINE", "done_key", "is_done", "mark_done", "invites_text", "leftovers_facts", "gather"]
