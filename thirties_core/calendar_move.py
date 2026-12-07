"""A calendar event the user asks to move to another day moves there on their plan; the calendar is never written.

A calendar event of the user's can be flexible: when the model moves one to another day, the plan does it. That
occurrence drops off its own day on Thirties' plan (decision ``MOVED``, treated like a decline and synced the same
way; the series' other occurrences are untouched), and a copy goes on the day asked as the user's own item:
the same title and length, at its own clock time unless a start is given, not fixed, and linked back to the
occurrence by ``source_event_id``. The calendar itself still has the event on its own day.

Moved back to its own day, the copy goes and the occurrence comes back from the calendar as it was.

Which day, and whether the user asked for the move at all, is the model's reading of their words (update_event's
to_day); this module only does what the call says.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from thirties_core.models import EventSpan
    from thirties_core.plan_tools import PlanTools

MOVED = "moved"  # the occurrence's decision (event_decisions): off its own day on the plan, like "decline"
CLEARED = ""  # moved back: no decision of its own, so its series' decision (if any) holds again


def _day(d: Any) -> str:
    return d.strftime("%A, %B %d")


def to_another_day(pt: "PlanTools", span: "EventSpan", to_day: Any, start: Any = None, end: Any = None,
                   duration: Any = None) -> Optional[str]:
    """update_event on one of the user's calendar events with a to_day: its copy on that day, the occurrence off
    its own day on the plan. None when the call isn't that (its own day, someone else's event, an unconfirmed
    invite, no database): the caller handles it as before."""
    from thirties_core.clock import format_clock
    from thirties_core.models import EventSpan, SpanCategory, new_span_id
    from thirties_core.plan_tools import ToolError
    db = pt._state_db
    if db is None or not span.source_event_id or span.shown_only or span.tentative:
        return None
    own_plan = pt.day_plan
    target = pt.plan_for(to_day)
    if target.target_date == own_plan.target_date:
        return None
    copy = EventSpan(new_span_id(), span.title, span.start_dt, span.end_dt, SpanCategory.ACTIVITY, source="user",
                     source_event_id=span.source_event_id, notes=span.notes)
    own_plan.spans = [s for s in own_plan.spans if s.id != span.id]  # off its own day before the copy is placed
    try:
        pt._move_to_day(copy, to_day, start, end, duration, None)
    except ToolError:
        own_plan.spans.append(span)
        own_plan.spans.sort(key=lambda s: s.start_dt)
        raise
    copy.given_start, copy.given_end = copy.start_dt, copy.end_dt  # the calendar's time or the user's: shown as is
    pt._persist(copy)
    db.set_event_decision(span.source_event_id, MOVED)
    from thirties_core.move_scope import moved as note_moved  # what this turn moved (move_scope.py)
    note_moved(pt, copy)
    pt._save_plan_after_change()
    on = _day(target.target_date)
    return (f"{span.title} is now on {on}, {format_clock(copy.start_dt)} – "
            f"{format_clock(copy.end_dt)}, on the user's plan [id {copy.id}]. The calendar itself keeps it on "
            f"{_day(own_plan.target_date)}.")


def back_home(pt: "PlanTools", copy: "EventSpan", to_day: Any) -> Optional[str]:
    """update_event with a to_day on a calendar event's copy: to the occurrence's own day, the copy goes and the
    occurrence comes back from the calendar. None for any other day (an ordinary move of the copy)."""
    from thirties_core.clock import format_clock
    db, sched = pt._state_db, pt.scheduler
    eid = copy.source_event_id
    if db is None or sched is None or not eid or copy.source == "calendar" or db.get_event_decisions().get(eid) != MOVED:
        return None
    target = pt.plan_for(to_day)
    db.set_event_decision(eid, CLEARED)
    fresh, _ = sched.build_day_plan(target.target_date)
    home = next((s for s in fresh.spans if s.source == "calendar" and s.source_event_id == eid), None)
    if home is None:  # not its own day: it stays moved, and the copy moves like any item
        db.set_event_decision(eid, MOVED)
        return None
    was = pt.day_plan.target_date
    pt._drop(copy)
    if not any(s.id == home.id for s in target.spans):
        target.spans.append(home)
        target.spans.sort(key=lambda s: s.start_dt)
    pt._save_plan_after_change()
    on = _day(target.target_date)
    return (f"{home.title} is again on {on}, {format_clock(home.start_dt)} – "
            f"{format_clock(home.end_dt)}, as the calendar has it; the copy on {_day(was)} is gone.")

