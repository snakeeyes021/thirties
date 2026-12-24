"""Which of an item's times the user may see to the minute, and how the rest are shown: by their blocks.

A schedule is shown in blocks, the day's half-hour thirties (AGENTS.md §7, "Natural units"). Under the hood an
item keeps minute times: a routine's steps share a thirty one after another, a done item without times gets an
estimate, a placed item has a length. Those minutes only order items and keep a block from being overstuffed;
they're never shown. A time is shown to the minute only when it's a fact the user or a calendar gave:

- a calendar event's start and end (someone else's clock), and anything firm;
- what the user reported for a done item ("I did it 3:10 to 3:40"), or a check-in or tracker recorded;
- a start or end the user stated for their own item when they placed it ("put the parcel drop at 4:45"), while
  the item is still at that time (given_times.py);
- both times of an item the user asked to see at its clock time (``exact_time``, a mark the assistant sets on the
  item with place, change or facts), wherever it moves, until the mark is taken off.

Anything else starts in the block it falls in and ends at the end of the block it ends in.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from thirties_core.clock import format_clock, thirty_ceil, thirty_of

# Times the user gave, not guessed (day_times.RELIABLE)
TOLD = ("reported", "checkin", "tracker")


def told(span: Any) -> bool:
    """Whether the item's times are facts the user or a calendar gave."""
    if getattr(span, "source", "") == "calendar" or getattr(span, "is_firm", False):
        return True
    return getattr(span, "time_source", "") in TOLD


def marked(span: Any) -> bool:
    """Whether the user asked to see this item's clock times (the assistant marked it exact_time)."""
    return bool(getattr(span, "exact_time", False))


def exact(span: Any) -> bool:
    """Whether both of the item's times are shown as they are: facts (told), or the user asked to see them (marked)."""
    return told(span) or marked(span)


def _still(given: Optional[datetime], now_at: datetime) -> bool:
    """A time the user stated, and the item is still there (moved since, the time is no longer theirs)."""
    return given is not None and given.timestamp() == now_at.timestamp()


def start_exact(span: Any) -> bool:
    """Whether the item's start may be shown to the minute: a fact (exact), or the start the user stated for it."""
    return exact(span) or _still(getattr(span, "given_start", None), span.start_dt)


def end_exact(span: Any) -> bool:
    """Whether the item's end may be shown to the minute: a fact (exact), or the end the user stated for it."""
    return exact(span) or _still(getattr(span, "given_end", None), span.end_dt)


def on_edge(dt: datetime) -> bool:
    return dt.minute in (0, 30) and dt.second == 0 and dt.microsecond == 0


def shown_start(span: Any) -> datetime:
    """When the item is shown to start: its real start when that's a fact, else its block."""
    return span.start_dt if start_exact(span) else thirty_of(span.start_dt)


def shown_end(span: Any) -> datetime:
    """When the item is shown to end: its real end when that's a fact, else the end of the block it ends in."""
    return span.end_dt if end_exact(span) else thirty_ceil(span.end_dt)


def span_when(span: Any) -> str:
    """"3:00 PM – 4:00 PM": the item's times as the user may see them."""
    return f"{format_clock(shown_start(span))} – {format_clock(shown_end(span))}"


def exact_ends(spans: Iterable[Any]) -> frozenset:
    """The end times among ``spans`` that may be shown as they are."""
    return frozenset(s.end_dt for s in spans if end_exact(s))


def done_when(span: Any) -> datetime:
    """When a done item was done, as a list of what got done shows it: the end the user (or a calendar) gave, as
    it is; any other end by the block it falls in (a tick with no time said ends the item when it was said, so a
    walk planned at 11:00 and ticked at 11:40 is in the 11:30 block, not at its plan). Nothing known beyond the
    plan ("planned"), or skipped: its planned block, or its planned time when the item is marked exact."""
    end = getattr(span, "actual_end", None)
    status = getattr(getattr(span, "status", None), "value", "")
    if end is None or status == "skipped" or getattr(span, "time_source", "") == "planned":
        start = getattr(span, "actual_start", None) or span.start_dt
        return start if marked(span) else thirty_of(start)
    if end_exact(span) and end.timestamp() == span.end_dt.timestamp():
        return end
    return thirty_of(end - timedelta(minutes=1))  # the block it ended in (an end on 11:30 ends the 11:00 block)


def block_start(span: Any) -> datetime:
    """The start to say where only a block is named: its half hour, or its clock time when the item is marked exact."""
    return span.start_dt if marked(span) else thirty_of(span.start_dt)


def kept_times(span: Any) -> list:
    """The item's times a reply may say to the minute (clock.real_times): only its facts and the times the user
    stated for it. One off the half hours on an item otherwise may be one Thirties packed in (straight after a
    15-minute step), so it's never taken for the user's."""
    return [dt for dt, ok in ((span.start_dt, start_exact(span)), (span.end_dt, end_exact(span))) if ok]


__all__ = ["TOLD", "block_start", "done_when", "end_exact", "exact", "exact_ends", "kept_times", "marked", "on_edge",
           "shown_end", "shown_start", "span_when", "start_exact", "told"]
