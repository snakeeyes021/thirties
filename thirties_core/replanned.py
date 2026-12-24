"""When the day was last replanned, so the evening suggestions that would follow it are left out.

A replan (the Replan button, "Work done, replan the day", or one asked for in chat) has just laid the evening out:
a message a minute later suggesting what to do with it says nothing new. The stamp lasts ``WINDOW``; after that, and
on an evening that wasn't replanned, everything goes out as usual. Check-ins before the evening aren't affected.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from thirties_core.models import DayPlan, SpanCategory

KEY = "replanned_at"
WINDOW = timedelta(minutes=30)


def mark(db: Any, now: datetime) -> None:
    """The day being lived has just been replanned."""
    if db is not None:
        db.set_sync_meta(KEY, now.isoformat())


def recently(db: Any, now: datetime) -> bool:
    raw = db.get_sync_meta(KEY) if db is not None else None
    try:
        return bool(raw) and -timedelta(minutes=1) <= now - datetime.fromisoformat(raw) < WINDOW
    except (ValueError, TypeError):
        return False


def evening_just_replanned(db: Any, plan: DayPlan, now: datetime) -> bool:
    """It's the evening (Work is over, when it really ended if that's known; on a day with no Work, the sun has set)
    and the day was just replanned."""
    ends = [s.end_dt for s in plan.as_happened().spans if s.category == SpanCategory.WORK]
    begins = max(ends) if ends else plan.sunset
    return now >= begins and recently(db, now)


__all__ = ["mark", "recently", "evening_just_replanned", "WINDOW"]
