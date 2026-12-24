"""How often a run's plan has a short item, or a routine's step, across a :00 or :30 (thirties_core/half_hours.py).

Nothing in the app moves such an item: the assistant is told and decides. So the evals count them. Any harness that
ends with a plan can use ``half_hour_facts``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Set

from thirties_core.clock import SHORT, format_clock
from thirties_core.half_hours import crosses
from thirties_core.models import EventSpan, SpanCategory
from thirties_core.step_times import key as step_key


def routine_steps(manager: Any) -> Set[str]:
    """The names of the user's routine steps, from their routine notes."""
    from thirties_core.lists import ListCatalog
    from thirties_core.today import note_items, notes_with_role
    joplin = getattr(getattr(manager.tools, "services", None), "joplin", None) if manager is not None else None
    if joplin is None or manager.scheduler is None:
        return set()
    notes = notes_with_role(ListCatalog(manager.scheduler.state_db).roles(), joplin.fetch_active_notes(), "routine")
    return {step_key(text) for note in notes for text, _ in note_items(note)}


def as_planned(span: EventSpan) -> EventSpan:
    """The item where it was planned: a recorded outcome moves it to when it really happened, which isn't a choice of
    the assistant's."""
    if span.planned_start is None or span.planned_end is None or span.planned_end <= span.planned_start:
        return span
    was = copy.copy(span)
    was.start_dt, was.end_dt, was.time_source = span.planned_start, span.planned_end, ""
    return was


def half_hour_facts(manager: Any, plans: Iterable[Any]) -> Dict[str, Any]:
    """{"half_hour_checked": short items and routine steps on the plans, "half_hour_crossings": those across a line
    without need, "half_hour_crossing_examples": the first few, with their times}."""
    steps = routine_steps(manager)
    checked, found, seen = 0, [], set()
    for plan in plans:
        for s in plan.spans:
            if s.id in seen or s.shown_only or s.category not in (SpanCategory.ACTIVITY, SpanCategory.TASK):
                continue
            seen.add(s.id)
            s = as_planned(s)
            step = s.source == "routine" or step_key(s.title) in steps
            if not step and s.end_dt - s.start_dt >= SHORT:
                continue
            checked += 1
            if crosses(s, step) is not None:
                found.append(f"{s.title} {format_clock(s.start_dt)} – {format_clock(s.end_dt)}")
    return {"half_hour_checked": checked, "half_hour_crossings": len(found), "half_hour_crossing_examples": found[:8]}


__all__: List[str] = ["as_planned", "half_hour_facts", "routine_steps"]
