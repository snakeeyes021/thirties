"""The edges of a day's plan: which day an early-morning time belongs to.

A day's canvas runs from the thirty its sunrise falls in to the same time the next morning. In winter that starts
after many people are up: the dog is out at 6:15 and the morning routine starts at 6:30 while the canvas starts at
7:00. Read on the canvas alone, 6:30 is its very end, the next morning, so an early routine showed up as part of
the coming night, or nowhere.

So a day can reach back before sunrise:

- **By default it starts at sunrise.** Late hours before sleep (2 AM) are the night of the day before.
- **From 4 AM on, after sleep, a time before sunrise is that morning's** (``reach_of``, ``DayPlan.reaches_from``). A
  time given for a day is read on it that way (``clock_base``): 6:30 AM on Thursday is Thursday's morning, whether
  Thursday is today or still ahead, and whatever the time is now.
- **The day begins when the user woke or with what they have there**, Work included (``DayPlan.begins``), and the day
  before ends where it begins (``DayPlan.ends``), so an item is on exactly one of them. From then on it's "today"
  everywhere (``day_at``).
- Calendar events don't pull a day back by themselves; they go with whichever day has begun.
- **Where sunrise crosses a half hour, one canvas can end a thirty before the next starts.** That thirty is the later
  day's (``DayPlan.opens``), so no time is on neither.

A result that does land on the next morning (put there by hand) says so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, List, Optional, Tuple

from thirties_core.clock import format_clock, thirty_of
from thirties_core.models import MORNING_FROM, SpanCategory, SpanStatus, four_on

if TYPE_CHECKING:
    from thirties_core.models import DayPlan, EventSpan
    from thirties_core.plan_tools import PlanTools

# how long after an early-morning time it can still be planned there: later than this it has plainly gone by
NEAR_NOW = timedelta(hours=3)


# --- how far back a day reaches ---

@dataclass
class Reach:
    """What a day's early morning looks like, from what's stored: how far back it can reach, and where it begins."""
    earliest: datetime
    begins: datetime
    slept_until: Optional[datetime] = None
    woke_early: bool = False


def reach_of(db, day_start: datetime, opens: Optional[datetime] = None) -> Reach:
    """How the day that starts at ``day_start`` reaches back, by the sleep and the items stored for its morning.
    ``opens``: where the canvas before it ends, if that's sooner."""
    four = four_on(day_start)
    opens = opens if opens is not None and opens < day_start else day_start
    if db is None or four >= day_start:
        return Reach(four, opens)
    stored = db.get_spans_between(four, day_start)
    sleeps = [s for s in stored if s.category == SpanCategory.SLEEP and s.status != SpanStatus.SKIPPED]
    # to bed after 4 AM: what came before that sleep is still the night of the day before
    earliest = max([four] + [min(s.end_dt, day_start) for s in sleeps if s.start_dt >= four])
    woke = max((s for s in sleeps if s.end_dt < day_start), key=lambda s: s.end_dt, default=None)
    slept_until = woke.end_dt if woke is not None else None
    woke_early = woke is not None and woke.actual_end is not None
    firsts = [s.start_dt for s in stored if s.opens_a_day and s.status != SpanStatus.SKIPPED
              and s.start_dt >= earliest]
    begins = opens
    if firsts or woke_early:
        begins = thirty_of(min(firsts + [opens] + ([slept_until] if slept_until else [])))
    return Reach(earliest, begins, slept_until, woke_early)


def set_reach(db, plan: "DayPlan", next_start: Optional[datetime] = None, opens: Optional[datetime] = None) -> None:
    """Note on the plan how its own morning and the next one reach back. ``next_start``: when the next day's canvas
    starts (its sunrise can fall in another thirty than this one's); ``opens``: when the one before ends. Without
    them, what the plan already knows, else the canvases are taken to meet."""
    plan.next_start = next_start or plan.next_start
    plan.opens = opens if opens is not None and opens < plan.day_start else plan.opens
    mine = reach_of(db, plan.day_start, plan.opens)
    after = reach_of(db, plan.next_start or plan.day_end, plan.day_end)
    plan.reach, plan.slept_until, plan.woke_early = mine.earliest, mine.slept_until, mine.woke_early
    plan.next_reach = min(after.earliest, plan.day_end)
    plan.next_begins = after.begins if after.begins < plan.day_end else None


def load_spans(db, plan: "DayPlan", next_start: Optional[datetime] = None, opens: Optional[datetime] = None) -> None:
    """The stored spans on this day, and how far back it reaches (build_day_plan)."""
    set_reach(db, plan, next_start, opens)
    plan.spans = db.get_spans_between(plan.reaches_from, plan.day_end)
    plan.spans = plan.spans_in_view()


def day_at(db, gen: Any, now: datetime) -> date:
    """The day being lived at ``now``: it turns over at sunrise, or as soon as the coming day has begun (the user is
    up, or what they have there starts)."""
    from thirties_core.astronomy import get_diurnal_date
    lat, lon, tz = gen.latitude, gen.longitude, gen.timezone
    day = get_diurnal_date(now, lat=lat, lon=lon, tz_name=tz)
    local = now.astimezone(_zone(tz))
    if db is None or day == local.date() or local.hour < MORNING_FROM:
        return day
    try:
        start, opens = canvas_start(gen, local.date())
        begins = reach_of(db, start, opens).begins
    except Exception:
        return day
    return local.date() if begins < start and begins <= now else day


def day_of(db, gen: Any, span: "EventSpan") -> date:
    """The day an item is on, by when it starts: an early-morning one of the user's own is that morning's."""
    from thirties_core.astronomy import get_diurnal_date
    tz = _zone(gen.timezone)
    day = get_diurnal_date(span.start_dt, lat=gen.latitude, lon=gen.longitude, tz_name=gen.timezone)
    local = span.start_dt.astimezone(tz)
    if day == local.date() or local.hour < MORNING_FROM or span.category == SpanCategory.SLEEP:
        return day
    reach = reach_of(db, *canvas_start(gen, local.date()))
    return local.date() if local >= (reach.earliest if span.opens_a_day else reach.begins) else day


def day_for(db, gen: Any, when: datetime) -> date:
    """The day something done at ``when`` is for: from 4 AM on, after sleep, a time before sunrise is the coming
    day's, whether or not that day has begun yet (day_at)."""
    from thirties_core.astronomy import get_diurnal_date
    day = get_diurnal_date(when, lat=gen.latitude, lon=gen.longitude, tz_name=gen.timezone)
    local = when.astimezone(_zone(gen.timezone))
    if day == local.date() or local.hour < MORNING_FROM:
        return day
    return local.date() if local >= morning_from(db, gen, local.date()) else day


def morning_from(db, gen: Any, day: date) -> datetime:
    """From when on, before its sunrise, a time is ``day``'s."""
    start, opens = canvas_start(gen, day)
    reach = reach_of(db, start, opens)
    return min(reach.earliest, reach.begins)


def canvas_start(gen: Any, day: date) -> Tuple[datetime, datetime]:
    """When a day's canvas starts, and when the one before it ends (24 real hours after that one started)."""
    from thirties_core.astronomy import diurnal_day_start, get_solar_phases
    tz = _zone(gen.timezone)
    start, before = (diurnal_day_start(get_solar_phases(gen.latitude, gen.longitude, d, tz)["sunrise"])
                     for d in (day, day - timedelta(days=1)))
    return start, (before.astimezone(timezone.utc) + timedelta(days=1)).astimezone(tz)


def _zone(tz):
    from zoneinfo import ZoneInfo
    return ZoneInfo(tz) if isinstance(tz, str) else tz


# --- reading a clock time on a day ---

def clock_base(plan: "DayPlan", now: Optional[datetime] = None) -> datetime:
    """Where a clock time said for this day starts counting from (clock.resolve_clock): its own early morning comes
    before its sunrise. Still up at 4:30 on the day before, though, a time is the one just gone or coming: before the
    coming sunrise's thirty it's this morning, wherever this day's own canvas started (sunrise and the clocks move)."""
    base = plan.reaches_from
    if now is not None and base + timedelta(days=1) <= now and plan.holds(now):
        coming = (plan.next_start or plan.day_end) - timedelta(days=1)  # the same clock time, on this day
        return max(plan.day_start, coming)
    return base


def next_morning(pt: "PlanTools", dt: datetime) -> bool:
    """dt is on the next calendar morning, in the canvas's last hours (after MORNING_FROM, before its sunrise)."""
    plan = pt.day_plan
    local = dt.astimezone(plan.day_start.tzinfo)
    return local.date() > plan.day_start.date() and MORNING_FROM <= local.hour and local < _night_ends(plan)


def _night_ends(plan: "DayPlan") -> datetime:
    """The coming sunrise's thirty: this canvas's end, or the next one's start if that's later."""
    return max(plan.day_end, plan.next_start or plan.day_end)


def refuse_gone(pt: "PlanTools", title: str, dt: datetime) -> Optional[str]:
    """Why something can't be planned at an early-morning time that has long gone by, with where it can go. None
    when it can."""
    plan = pt.day_plan
    try:
        gone = dt < plan.day_start and pt.is_current(plan) and pt._now() - dt > NEAR_NOW
    except Exception:
        return None
    if not gone:
        return None
    return (f"{format_clock(dt)} this morning has gone by, so {title} can't be planned there. If it's for tomorrow "
            f"morning ({(dt + timedelta(days=1)).strftime('%A')}), put it on tomorrow; if it already happened, "
            "record it with happened=true.")


def early_note(plan: "DayPlan", start: datetime, now: Optional[datetime]) -> str:
    """A fact for the result when something is put at an early-morning time that has long gone by today: which
    morning that is. '' otherwise."""
    if now is None or start >= plan.day_start or start < plan.reaches_from or now - start <= NEAR_NOW:
        return ""
    return (f"{start.strftime('%H:%M')} is this morning ({start.date().isoformat()}), already past; tomorrow morning "
            "is day='tomorrow'.")


def refuse_off_the_day(pt: "PlanTools", title: str, start: datetime, end: datetime) -> Optional[str]:
    """Why a change can't leave the day's plan altogether (it would vanish from it), or None."""
    plan = pt.day_plan
    if start < plan.reaches_from and end <= plan.day_start or start >= _night_ends(plan):
        return (f"That would put {title} at {format_clock(start)}, outside this day's plan "
                f"({format_clock(plan.reaches_from)} to {format_clock(_night_ends(plan))} the next morning), so it would "
                "drop off it. Keep it within the day, or move it to another day with to_day.")
    return None


# --- what's happening now, before sunrise ---

# a clause saying the user is at it right now: "out on a run now", "I'm feeding the hens right now"
_NOW_RE = re.compile(r"\b(?:right now|now|currently|at the moment|as we speak)\b", re.IGNORECASE)
_AT_IT_RE = re.compile(r"\b(?:i'?m|i am|im|we'?re|we are|currently|just)\s+(?:\w+\s+){0,2}?\w+ing\b|"
                       r"\b\w{2,}ing\s+(?:\w+\s+){0,3}?(?:right now|now)\b|"
                       r"^\W*(?:out|off|busy|in the middle of)\b", re.IGNORECASE)
_CLAUSES_RE = re.compile(r"[.;!?\n,]+|\b(?:and|but|so|then|while)\b", re.IGNORECASE)


def says_doing_now(message: Optional[str]) -> bool:
    """The user's words say they're doing something right now ("out on a run now", "I'm sorting the mail right now")."""
    from thirties_core.started import STARTED_RE, _asks
    for clause in _CLAUSES_RE.split(message or ""):
        if clause.strip() and not _asks(clause) and _NOW_RE.search(clause) and (
                _AT_IT_RE.search(clause) or STARTED_RE.search(clause)):
            return True
    return False


def before_the_plan(pt: "PlanTools") -> bool:
    """It's this morning, before the day's canvas starts, and the plan is the day being lived."""
    plan = pt.day_plan
    try:
        now = pt._now()
        return pt.is_current(plan) and plan.day_start - NEAR_NOW <= now < plan.day_start
    except Exception:
        return False


def now_this_morning(pt: "PlanTools", dt: datetime) -> bool:
    """dt is in the block it is now, before the canvas starts, and the user's words say they're at it now: what
    they're doing right now, to be recorded as happening now (doing_now)."""
    if not before_the_plan(pt) or not says_doing_now(getattr(pt, "user_message", None)):
        return False
    now = pt._now()
    return thirty_of(now) <= dt <= now + timedelta(minutes=5)


def this_mornings(plan: "DayPlan") -> List["EventSpan"]:
    """The user's own items this morning before the canvas starts, in order: planned ones and records alike."""
    return [s for s in plan.spans_in_view() if plan.is_early(s)]


def day_note(pt: "PlanTools", span: "EventSpan") -> str:
    """" (tomorrow morning, Thursday)" for an item that lands on the next morning, so the result says the real day;
    "this morning" once it's that date."""
    try:
        if next_morning(pt, span.start_dt):
            if pt._now().astimezone(span.start_dt.tzinfo).date() == span.start_dt.date():
                return f" (this morning, {span.start_dt.strftime('%A')})"
            return f" (tomorrow morning, {span.start_dt.strftime('%A')})"
    except Exception:
        pass
    return ""


__all__ = ["Reach", "reach_of", "set_reach", "load_spans", "day_at", "day_of", "day_for", "morning_from",
           "canvas_start", "clock_base", "refuse_gone", "early_note", "refuse_off_the_day", "day_note", "next_morning", "says_doing_now",
           "before_the_plan", "now_this_morning", "this_mornings"]
