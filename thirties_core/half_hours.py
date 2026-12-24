"""Items that run across a half-hour line, found so the assistant can decide about them. Nothing here moves anything.

The day is shown in half hours, so a short item at 2:20 to 2:40 sits in two of them. What shouldn't cross a :00 or :30:

- an item shorter than 30 minutes;
- a routine's step, however many half hours the routine takes: a step touches no more of them than its length needs.

A single item of 30 minutes or more may cross, and so may anything at a time the user or a calendar gave, or that the
user asked to see at its clock time (shown_times.py). The verbs keep every time as the assistant asked and add a note
for each crossing (``notes``); the evals count them (tests/half_hours.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Iterable, List, Optional

from thirties_core.clock import SHORT, thirty_ceil, thirty_of
from thirties_core.models import EventSpan, SpanCategory
from thirties_core.shown_times import end_exact, start_exact


def line_crossed(start: datetime, end: datetime, routine_step: bool = False) -> Optional[datetime]:
    """The first half-hour line this stretch runs across without needing to, or None."""
    length = end - start
    if length <= timedelta(0) or (length >= SHORT and not routine_step):
        return None
    touched = (thirty_ceil(end) - thirty_of(start)) // SHORT
    needed = -(-length // SHORT)  # rounded up
    return thirty_of(start) + SHORT if touched > needed else None


def crosses(span: EventSpan, routine_step: bool = False) -> Optional[datetime]:
    """The half-hour line an item on the plan runs across and shouldn't, or None (work, sleep, calendar events and
    times the user gave are left out)."""
    if span.is_envelope or span.category == SpanCategory.CALENDAR or start_exact(span) or end_exact(span):
        return None
    return line_crossed(span.start_dt, span.end_dt, routine_step)


def notes(spans: Iterable[EventSpan], is_step: Callable[[EventSpan], bool] = lambda s: False) -> List[str]:
    """One note per item that crosses a half-hour line, for the assistant to act on or leave. Times in a verb
    report's own 24-hour form."""
    out, seen = [], set()
    for s in spans:
        step = is_step(s)
        line = None if s.id in seen else crosses(s, step)
        seen.add(s.id)
        if line is None:
            continue
        what = "a routine step" if step else "shorter than 30 minutes"
        out.append(f"{s.title} ({s.start_dt:%H:%M}-{s.end_dt:%H:%M}) crosses the {line:%H:%M} half-hour line and is "
                   f"{what}. Its time is kept; shorten or move it so it stays inside one half hour, unless the user "
                   "wants that time.")
    return out


__all__ = ["crosses", "line_crossed", "notes"]
