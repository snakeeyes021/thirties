"""How the Timeline page lays out a day and a week, with no GUI in it (src/views/timeline.py draws what this decides).

The design agreed with the user over four mockup rounds (10-30), replacing the old timeline (found confusing
and not in keeping with the GNOME HIG):

- **Day**: the waking day as a stack of slots, one per thirty, top = waking up, bottom = bedtime. No clock times
  anywhere ("try it with none"); an item's real times are shown on hover or tap (AGENTS.md §7.1: events keep their
  real times; blocks are a view). A left rail has the sky (daylight or dark, to the minute, from the plan's sunrise
  and sunset). Work is one hatched card under whatever is placed during it. Items are cards on their slots, side by
  side in lanes when they share time (item 17: nothing hides another), each with "pips", one per thirty it spans.
  Free time is what has nothing in it and isn't Work or Sleep, from now on, shown with pips and no words.
  Items can be dragged to another thirty, resized from either edge, or removed; each gesture becomes one tool call
  (``move_call``, ``resize_call``, ``delete_call``), the same tools the assistant uses.
- **Week**: seven shrunken waking days on one axis, with each day's free time, and the items pinned to the week but
  not to a day yet (horizons.py) as chips to drop onto a day.

The display rules of the Agenda and the old timeline carry over (day_layout.py, stream I): a moot item with
nothing said reads "Not reported"; a done session on something ongoing reads "Worked on"; someone else's calendar
events ("show only") and unanswered invites are quiet notes where they start, never cards of their own, and never
make the user busy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from thirties_core.clock import clock_arg, format_clock, thirty_of
from thirties_core.day_layout import WORKED_ON
from thirties_core.kinds import DAILY, ONGOING, kind_by_wording
from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus

THIRTY = timedelta(minutes=30)

# Free time in blocks (thirties) or hours: one setting about the person, so synced (settings.py), blocks by default.
UNITS_SETTING = "timeline.free_units"
UNITS = ("blocks", "hours")
DEFAULT_UNITS = "blocks"
# Other people's events (show-only calendars) shown or hidden: one switch for the Agenda and the Timeline.
# A device setting until settings.py registers it as shared (about the person).
THEIRS_SETTING = "calendar.show_theirs"

Ongoing = Callable[[EventSpan], bool]


def _default_ongoing(span: EventSpan) -> bool:
    return kind_by_wording(span.title) == ONGOING


# --- units ----------------------------------------------------------------------------------------------------------

def amount_text(blocks: int, units: str = DEFAULT_UNITS) -> str:
    """'7 blocks', '1 block', or in hours '3½ h', '½ h', '0 h'. Units are always shown."""
    blocks = max(0, int(blocks))
    if units == "hours":
        whole, half = divmod(blocks, 2)
        number = (str(whole) if whole else "") + ("½" if half else "")
        return f"{number or '0'} h"
    return f"{blocks} block" + ("" if blocks == 1 else "s")


def free_text(blocks: int, units: str = DEFAULT_UNITS) -> str:
    """'7 blocks free', '1 block free', '3½ h free'."""
    return amount_text(blocks, units) + " free"


def normalise_units(value: Any) -> str:
    return value if value in UNITS else DEFAULT_UNITS


# --- the day --------------------------------------------------------------------------------------------------------

@dataclass
class Slot:
    """One thirty of the waking day, as a row of the page."""
    row: int
    index: int            # the block's index on the plan's canvas (below 0 before sunrise)
    start: datetime
    end: datetime
    work: bool = False    # Work overlaps it
    sleep: bool = False   # Sleep covers it (only shown when something is planned in it)
    free: bool = False    # nothing in it, not Work, not Sleep, and not over yet
    past: bool = False


@dataclass
class Band:
    """A stretch of the rail, in rows (fractions of a slot, to the minute)."""
    top: float
    bottom: float
    daylight: bool = True


@dataclass
class FreeStretch:
    row: int
    rows: int             # how many blocks free
    start: datetime
    end: datetime
    kind: str = "free"    # free: to plan; night: in the sleep window, to plan; past: over, to record what happened


@dataclass
class NightStrip:
    """The user's own sleep window after the waking day: folded to a thin strip unless opened."""
    start: datetime
    end: datetime
    open: bool = False


@dataclass
class Card:
    """An item on its slots."""
    span: EventSpan
    row: int              # first slot it sits on
    rows: int             # slots it covers on the page
    pips: int             # thirties it spans
    look: str = "once"    # the colour: once / daily / ongoing / calendar
    state: str = "planned"  # planned / done / partial / skipped / moot
    status: str = ""      # what it reads, once marked: Done, Worked on, Skipped, Partly done, Not reported
    current: bool = False
    tickable: bool = False      # can be ticked done (planned, the user's, not an unanswered invite)
    finishes_now: bool = False  # ticking it means it finished at the tick (it's happening now)
    lane: int = 0
    lanes: int = 1
    notes: List[str] = field(default_factory=list)  # someone else's events and invites that start here

    @property
    def times(self) -> str:
        """The times, for the tooltip: '2:00 PM – 3:00 PM' by its blocks, or to the minute when the user or a
        calendar gave them (shown_times), and when it really happened if the user said and that differs."""
        from thirties_core.shown_times import span_when, told
        s = self.span
        text = span_when(s)
        if s.status != SpanStatus.PLANNED and s.actual_start and s.actual_end and told(s) and \
                (s.actual_start, s.actual_end) != (s.start_dt, s.end_dt):
            text += f" (really {format_clock(s.actual_start)} – {format_clock(s.actual_end)})"
        from thirties_core.day_times import recorded_work  # Work's card stays at its planned hours
        return text + (f" ({recorded_work(s)})" if recorded_work(s) else "")


@dataclass
class SlotNote:
    """A quiet note on a slot with no card: someone else's event, or an invite, starting there."""
    row: int
    text: str
    span: EventSpan


@dataclass
class DayLayout:
    plan: DayPlan
    slots: List[Slot]
    sky: List[Band]
    work: List[Card]       # Work, one card each, drawn under the items
    cards: List[Card]
    free: List[FreeStretch]
    notes: List[SlotNote]
    now_row: Optional[float] = None   # where now is, in rows; None when now isn't on the waking day shown
    now_daylight: bool = True
    stretches: List[FreeStretch] = field(default_factory=list)  # every empty run you can create in, by kind
    night: Optional[NightStrip] = None  # the sleep window after the day, if there is one
    pencil: List["PencilMark"] = field(default_factory=list)  # a later day's draft, in pencil (pencil_marks)

    @property
    def free_blocks(self) -> int:
        return sum(f.rows for f in self.free)

    @property
    def start(self) -> datetime:
        return self.slots[0].start

    @property
    def end(self) -> datetime:
        return self.slots[-1].end

    def row_at(self, t: datetime) -> float:
        """Where a time falls, in rows (clamped to the page)."""
        return _row_at(self.slots, t)

    def stretch_at(self, row: int) -> Optional[FreeStretch]:
        return next((f for f in self.free if f.row <= row < f.row + f.rows), None)


def _row_at(slots: Sequence[Slot], t: datetime) -> float:
    ts = t.timestamp()
    if ts <= slots[0].start.timestamp():
        return 0.0
    for s in slots:
        lo, hi = s.start.timestamp(), s.end.timestamp()
        if lo <= ts < hi:
            return s.row + (ts - lo) / (hi - lo)
    return float(len(slots))


def sun_marks(layout: "DayLayout") -> List[Tuple[str, datetime, float]]:
    """The day's time marks on the Day tab's rail (10-31: solar noon, and sunrise and
    sunset): (name, time, row) for the ones on the waking day shown. Solar noon is halfway from sunrise to
    sunset."""
    plan, slots = layout.plan, layout.slots
    if not slots:
        return []
    noon = plan.sunrise + (plan.sunset - plan.sunrise) / 2
    lo, hi = slots[0].start.timestamp(), slots[-1].end.timestamp()
    return [(name, t, _row_at(slots, t)) for name, t in (("sunrise", plan.sunrise), ("solar midday", noon),
                                                          ("sunset", plan.sunset)) if lo <= t.timestamp() < hi]


@dataclass
class PencilMark:
    """Something pencilled in for a later day (week draft, week_draft.draft_for): not on the plan, takes
    no time, firms up that morning. Drawn as an outline in pencil, never a card."""
    title: str
    start: datetime
    minutes: int
    top: float      # rows, to the minute
    bottom: float


def pencil_marks(layout: "DayLayout", drafts: Sequence[Dict[str, Any]]) -> List[PencilMark]:
    """The draft's items ({"title", "start" (ISO), "minutes"}) placed on the day's rows; any outside the waking day
    shown are left out. Earliest first."""
    out: List[PencilMark] = []
    if not layout.slots:
        return out
    lo, hi = layout.start.timestamp(), layout.end.timestamp()
    for d in drafts or []:
        try:
            start = datetime.fromisoformat(str(d["start"]))
            minutes = max(1, int(d.get("minutes") or 30))
        except (KeyError, TypeError, ValueError):
            continue
        end = start + timedelta(minutes=minutes)
        if start.tzinfo is None:
            start, end = start.replace(tzinfo=layout.start.tzinfo), end.replace(tzinfo=layout.start.tzinfo)
        if end.timestamp() <= lo or start.timestamp() >= hi:
            continue
        out.append(PencilMark(str(d.get("title") or ""), start, minutes, _row_at(layout.slots, start),
                              _row_at(layout.slots, end)))
    out.sort(key=lambda m: m.start.timestamp())
    return out


def mark_label_top(mark_y: float, label_h: float, hand_y: Optional[float], hand_half: float) -> float:
    """Where a rail mark's words go (their top, in px): centred on the mark, unless the hour hand (``hand_y``, its
    axis; ``hand_half``, half its height plus a margin) would cover them; then just clear of it, on the mark's own
    side, so the hand never hides solar midday or sunset."""
    top = mark_y - label_h / 2
    if hand_y is None or top >= hand_y + hand_half or top + label_h <= hand_y - hand_half:
        return top
    if mark_y < hand_y:
        return hand_y - hand_half - label_h  # the mark is above now: its words go above the hand
    return hand_y + hand_half


def night_marks(layout: "DayLayout") -> List[Tuple[datetime, float]]:
    """The opened night's hours on the rail, sparsely (its start, then each hour on the hour), so it's clear
    which thirty you're in at night; the rows themselves stay unlabelled. (time, row) pairs; none when folded."""
    night, slots = layout.night, layout.slots
    if night is None or not night.open or not slots:
        return []
    marks = [night.start]
    t = night.start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while t < night.end:
        marks.append(t)
        t += timedelta(hours=1)
    return [(t, _row_at(slots, t)) for t in marks if t.timestamp() < slots[-1].end.timestamp()]


def _shown_as_note(span: EventSpan) -> bool:
    """Someone else's event, or an invite not answered: shown, but the user isn't busy with it (stream I's rule)."""
    return span.shown_only or span.tentative


def _block_no(blocks: Sequence[Any], t: datetime) -> Optional[int]:
    """Which of the blocks a time falls in, by its place among them."""
    at = t.timestamp()
    return next((i for i, b in enumerate(blocks) if b.start_dt.timestamp() <= at < b.end_dt.timestamp()), None)


def _reach_of(blocks: Sequence[Any], span: EventSpan) -> Optional[Tuple[int, int]]:
    """The first and last of the blocks the span is in, clipped to them; None when it's in none."""
    if not blocks or not span.overlaps(blocks[0].start_dt, blocks[-1].end_dt):
        return None
    first = _block_no(blocks, max(span.start_dt, blocks[0].start_dt, key=lambda t: t.timestamp()))
    last = _block_no(blocks, min(span.end_dt, blocks[-1].end_dt, key=lambda t: t.timestamp()) - timedelta(microseconds=1))
    return None if first is None or last is None else (first, last)


def _awake_range(plan: DayPlan, blocks: Sequence[Any], items: List[EventSpan]) -> Tuple[int, int]:
    """The waking day: the longest run of thirties Sleep doesn't cover, widened to take in anything planned outside
    it (a late movie past bedtime is shown, in the dark, rather than hidden). With no Sleep, the whole day.
    ``blocks`` are the day's thirties (DayPlan.thirties): from before sunrise when the day began there, and only as
    far as the next day's beginning. The two numbers are places among them."""
    sleeps = [s for s in plan.active_spans() if s.category == SpanCategory.SLEEP and s.status != SpanStatus.SKIPPED]
    asleep = [any(s.start_dt.timestamp() <= b.start_dt.timestamp() and b.end_dt.timestamp() <= s.end_dt.timestamp()
                  for s in sleeps) for b in blocks]
    best, run_start = (0, len(blocks) - 1), None
    best_len = 0
    for i, sleeping in enumerate(asleep + [True]):
        if not sleeping and run_start is None:
            run_start = i
        elif sleeping and run_start is not None:
            if i - run_start > best_len:
                best, best_len = (run_start, i - 1), i - run_start
            run_start = None
    if best_len == 0 and any(asleep):
        best = (0, len(blocks) - 1)
    lo, hi = best
    for s in items:
        there = _reach_of(blocks, s)
        if there is not None:
            lo, hi = min(lo, there[0]), max(hi, there[1])
    return lo, hi


def _assign_lanes(cards: List[Card]) -> None:
    """Things sharing time sit side by side (item 17: nothing hides another). A cluster is a run of cards that
    overlap one another in rows; every card in it gets the cluster's lane count, so widths line up."""
    cards.sort(key=lambda c: (c.row, -c.rows, c.span.start_dt.timestamp(), c.span.title))
    cluster: List[Card] = []
    cluster_end = -1
    lane_ends: List[int] = []

    def close() -> None:
        for c in cluster:
            c.lanes = max(1, len(lane_ends))

    for c in cards:
        if cluster and c.row >= cluster_end:
            close()
            cluster, lane_ends = [], []
        lane = next((i for i, end in enumerate(lane_ends) if end <= c.row), None)
        if lane is None:
            lane = len(lane_ends)
            lane_ends.append(0)
        lane_ends[lane] = c.row + c.rows
        c.lane = lane
        cluster.append(c)
        cluster_end = max(cluster_end, c.row + c.rows)
    if cluster:
        close()


_STATE = {SpanStatus.PLANNED: "planned", SpanStatus.DONE: "done", SpanStatus.PARTIAL: "partial",
          SpanStatus.SKIPPED: "skipped", SpanStatus.UNKNOWN: "moot"}
_STATUS = {SpanStatus.DONE: "Done", SpanStatus.PARTIAL: "Partly done", SpanStatus.SKIPPED: "Skipped",
           SpanStatus.UNKNOWN: "Not reported"}


def look_of(span: EventSpan, ongoing: Optional[Ongoing] = None) -> str:
    """The card's colour: a calendar event, an ongoing item (sessions), a daily item, or a one-off."""
    if span.category == SpanCategory.CALENDAR or span.source == "calendar":
        return "calendar"
    if (ongoing or _default_ongoing)(span):
        return "ongoing"
    if kind_by_wording(span.title) == DAILY:
        return "daily"
    return "once"


def tickable(span: EventSpan) -> bool:
    """What the Agenda lets you mark done (agenda._markable): planned activities and tasks, and the user's own
    calendar events (soak 1: the outcome is kept in Thirties, the calendar untouched). One gone by with nothing said
    ("Not reported") too: it isn't done, so it can still be ticked (as on the Agenda)."""
    if span.status not in (SpanStatus.PLANNED, SpanStatus.UNKNOWN) or span.tentative or span.shown_only \
            or span.is_envelope:
        return False
    return span.category in (SpanCategory.ACTIVITY, SpanCategory.TASK, SpanCategory.CALENDAR)


def _status(span: EventSpan, ongoing: Ongoing) -> str:
    if span.status == SpanStatus.DONE and ongoing(span):
        return WORKED_ON
    return _STATUS.get(span.status, "")


def day_layout(plan: DayPlan, now: Optional[datetime] = None, ongoing: Optional[Ongoing] = None,
               night_open: bool = False, show_theirs: bool = True) -> DayLayout:
    """Lay a day out. ``now`` is the real time (always pass it): free time starts at the current thirty, so a past
    day has none and a later day all of it. ``ongoing`` says which items are ongoing (the assistant's reading of
    kinds); by default, the wording. The user's own sleep window after the waking day is a strip (``night``),
    folded unless ``night_open``: then its thirties are rows like the rest, to drag into and plan in. With
    ``show_theirs`` off (the user's one switch for other people's events), their notes aren't shown; unanswered
    invites still are (they're the user's to answer)."""
    ongoing = ongoing or _default_ongoing
    in_view = [s for s in plan.spans_in_view() if not s.is_envelope]
    items = [s for s in in_view if not _shown_as_note(s)]
    day = plan.thirties  # from before sunrise when the day began there (day_edges.py)
    lo, hi = _awake_range(plan, day, items)
    sleeps = [s for s in plan.active_spans() if s.category == SpanCategory.SLEEP and s.status != SpanStatus.SKIPPED]
    night_last = hi
    while night_last + 1 < len(day) and any(
            s.start_dt.timestamp() <= day[night_last + 1].start_dt.timestamp()
            and day[night_last + 1].end_dt.timestamp() <= s.end_dt.timestamp() for s in sleeps):
        night_last += 1
    night = NightStrip(day[hi + 1].start_dt, day[night_last].end_dt, night_open) \
        if night_last > hi else None
    if night is not None and night_open:
        hi = night_last
    blocks = day[lo:hi + 1]
    busy = [s for s in plan.active_spans() if s.status != SpanStatus.SKIPPED]
    now_ts = now.timestamp() if now is not None else None

    # What's in a thirty: Work by its planned hours where its card is drawn, and by when it really was for what's
    # still ahead, so the hours left after work ends early are free to plan
    real = [s for s in plan.as_happened().active_spans() if s.status != SpanStatus.SKIPPED]

    def in_it(a: datetime, b: datetime, past: bool) -> List[EventSpan]:
        return [s for s in (busy if past else real) if s.overlaps(a, b)]

    slots: List[Slot] = []
    for row, b in enumerate(blocks):
        there = [s for s in busy if s.overlaps(b.start_dt, b.end_dt)]
        sleep = any(s.category == SpanCategory.SLEEP and s.start_dt.timestamp() <= b.start_dt.timestamp()
                    and b.end_dt.timestamp() <= s.end_dt.timestamp() for s in there)
        past = now_ts is not None and b.end_dt.timestamp() <= now_ts
        slots.append(Slot(row, b.index, b.start_dt, b.end_dt,
                          work=any(s.category == SpanCategory.WORK for s in there), sleep=sleep,
                          free=not in_it(b.start_dt, b.end_dt, past) and not past, past=past))

    # stretches: runs of empty slots, by kind. Free (to plan; what the free time counts), the night (empty but for
    # Sleep: to plan too), and the past (over: to record what happened)
    stretches: List[FreeStretch] = []
    for s in slots:
        there = [x for x in in_it(s.start, s.end, s.past) if x.category != SpanCategory.SLEEP]
        if there:
            continue
        kind = "past" if s.past else "free" if s.free else "night"
        last = stretches[-1] if stretches else None
        if last is not None and last.kind == kind and last.row + last.rows == s.row:
            last.rows += 1
            last.end = s.end
        else:
            stretches.append(FreeStretch(s.row, 1, s.start, s.end, kind))
    free = [f for f in stretches if f.kind == "free"]

    start, end = slots[0].start, slots[-1].end

    # the sky, to the minute: dark until sunrise, daylight until sunset, dark until the next sunrise. The next
    # sunrise is taken a day after this one (a minute or two off at most, and only for a waking day that runs on
    # into the next morning).
    edges = sorted({t for t in (plan.sunrise, plan.sunset, plan.sunrise + timedelta(days=1))
                    if start < t < end} | {start, end}, key=lambda t: t.timestamp())
    sky: List[Band] = []
    for a, b in zip(edges, edges[1:]):
        mid = a + (b - a) / 2
        daylight = plan.sunrise.timestamp() <= mid.timestamp() < plan.sunset.timestamp()
        top, bottom = _row_at(slots, a), _row_at(slots, b)
        if sky and sky[-1].daylight == daylight:
            sky[-1].bottom = bottom
        elif bottom > top:
            sky.append(Band(top, bottom, daylight))

    cards: List[Card] = []
    for s in items:
        there = _reach_of(blocks, s)
        if there is None:
            continue
        row, rows = there[0], there[1] - there[0] + 1
        current = now_ts is not None and s.covers(now)
        cards.append(Card(
            span=s, row=row, rows=rows, pips=rows, look=look_of(s, ongoing),
            state=_STATE.get(s.status, "planned"), status=_status(s, ongoing), current=current,
            tickable=tickable(s),
            finishes_now=current and s.category in (SpanCategory.ACTIVITY, SpanCategory.TASK)))
    _assign_lanes(cards)

    # Work: one card for its whole time, under what's placed during it (10-30: one card, not a block per thirty)
    work: List[Card] = []
    for s in sorted((s for s in busy if s.category == SpanCategory.WORK), key=lambda s: s.start_dt.timestamp()):
        there = _reach_of(blocks, s)
        if there is None:
            continue
        rows = there[1] - there[0] + 1
        work.append(Card(span=s, row=there[0], rows=rows, pips=rows, look="work"))

    # someone else's events and invites: a note on the card where they start, else on the slot
    notes: List[SlotNote] = []
    for s in in_view:
        if not _shown_as_note(s) or (s.shown_only and not show_theirs):
            continue
        from thirties_core.others_events import short_whose  # whose calendar, faintly (others_events.py)
        text = f"{s.title} ({(short_whose(s.whose) if s.whose else 'not yours') if s.shown_only else 'invite, not answered'})"
        there = _reach_of(blocks, s)
        if there is None:
            continue
        row = there[0]
        host = next((c for c in sorted(cards, key=lambda c: c.lane) if c.row <= row < c.row + c.rows), None)
        if host is not None:
            host.notes.append(f"{text}, {format_clock(s.start_dt)} – {format_clock(s.end_dt)}")
        else:
            notes.append(SlotNote(row, text, s))

    layout = DayLayout(plan, slots, sky, work, cards, free, notes, None, True, stretches, night)
    layout.now_row, layout.now_daylight = now_mark(layout, now)
    return layout


def now_mark(layout: DayLayout, now: Optional[datetime]) -> Tuple[Optional[float], bool]:
    """Where the hand is on a laid-out day, in rows (None when now isn't on it), and whether it's daylight then."""
    slots, plan = layout.slots, layout.plan
    if now is None or not slots or not slots[0].start.timestamp() <= now.timestamp() < slots[-1].end.timestamp():
        return None, True
    return _row_at(slots, now), plan.sunrise.timestamp() <= now.timestamp() < plan.sunset.timestamp()


def moment_of(layout: DayLayout, now: Optional[datetime]) -> tuple:
    """What of a laid-out day the time changes, but for its hand: the thirties gone by and the items under way. While
    it stays the same, moving the hand (now_mark) is all a new minute needs."""
    if now is None:
        return ()
    ts = now.timestamp()
    return (sum(1 for s in layout.slots if s.end.timestamp() <= ts), tuple(c.span.covers(now) for c in layout.cards))


# --- the week -------------------------------------------------------------------------------------------------------

@dataclass
class WeekBar:
    """An item in a day's column, as fractions of the week's axis (0 = top)."""
    span: EventSpan
    top: float
    bottom: float
    look: str = "once"
    state: str = "planned"
    lane: int = 0
    lanes: int = 1
    in_work: bool = False   # during Work: drawn inside Work's block, inset from its edges (the approved mockup)


@dataclass
class WeekColumn:
    day: date
    awake: Tuple[float, float]          # the waking day on the axis
    bars: List[WeekBar]
    work: List[Tuple[float, float]]
    free_blocks: int
    is_today: bool = False
    is_past: bool = False
    now: Optional[float] = None         # today: where now is on the axis
    now_daylight: bool = True           # the hands are goldenrod by day, pale indigo after dark


@dataclass
class WeekLayout:
    columns: List[WeekColumn]
    axis: Tuple[float, float]           # the axis, in minutes after each day's own midnight (_minutes)

    @property
    def total_free(self) -> int:
        return sum(c.free_blocks for c in self.columns)


def week_days(today: date, week_start: int = 0) -> List[date]:
    """The seven days of the week holding ``today``, starting on the user's first day (general.week_start)."""
    start = today - timedelta(days=(today.weekday() - week_start) % 7)
    return [start + timedelta(days=i) for i in range(7)]


def _minutes(day: date, t: datetime) -> float:
    """Minutes after the day's midnight (past 1440 after midnight): one axis for every day of the week."""
    midnight = datetime.combine(day, time(0), tzinfo=t.tzinfo)
    return (t.timestamp() - midnight.timestamp()) / 60


def week_layout(plans: Sequence[DayPlan], now: Optional[datetime], today: date,
                ongoing: Optional[Ongoing] = None) -> WeekLayout:
    """Seven shrunken waking days on one axis (by time of day, so 3 PM lines up across the week): items as small
    bars, side by side when they share time, Work as a container holding the items during it (``in_work``), each
    day's free time (today's from now on)."""
    days = [(p, day_layout(p, now, ongoing)) for p in plans]
    if not days:
        return WeekLayout([], (0.0, 1.0))
    lo = min(_minutes(p.target_date, d.start) for p, d in days)
    hi = max(_minutes(p.target_date, d.end) for p, d in days)
    span = max(hi - lo, 1.0)

    def pos(day: date, t: datetime) -> float:
        return min(1.0, max(0.0, (_minutes(day, t) - lo) / span))

    columns: List[WeekColumn] = []
    for plan, d in days:
        day = plan.target_date
        bars = [WeekBar(c.span, pos(day, max(c.span.start_dt, d.start, key=lambda t: t.timestamp())),
                        pos(day, min(c.span.end_dt, d.end, key=lambda t: t.timestamp())), c.look, c.state,
                        c.lane, c.lanes) for c in d.cards]
        work = [(pos(day, max(s.start_dt, d.start, key=lambda t: t.timestamp())),
                 pos(day, min(s.end_dt, d.end, key=lambda t: t.timestamp())))
                for s in plan.active_spans() if s.category == SpanCategory.WORK and s.status != SpanStatus.SKIPPED
                and s.overlaps(d.start, d.end)]
        for b in bars:  # an item that shares any time with Work sits inside Work's container
            b.in_work = any(b.top < wb and b.bottom > wa for wa, wb in work)
        col_now = pos(day, now) if now is not None and d.now_row is not None else None
        columns.append(WeekColumn(day, (pos(day, d.start), pos(day, d.end)), bars, work, d.free_blocks,
                                  is_today=day == today, is_past=day < today, now=col_now,
                                  now_daylight=d.now_daylight if col_now is not None else True))
    return WeekLayout(columns, (lo, hi))


def unplaced_in_week(planner, today: date) -> List[Dict[str, str]]:
    """Items pinned to this week but not to a day of it, still open (horizons.HorizonPlans): the chips of "This
    week, no day yet". What's done, gone from the lists, or already on a day's schedule isn't waiting for a day."""
    from thirties_core.horizons import period_of
    week = period_of("week", today, planner.week_start)
    return [{"item_id": r["item_id"], "title": r["title"], "list": r.get("list_title", "")}
            for r in planner.plan_items(week) if not r.get("slot") and r.get("status") == "open"]


# --- planning something into a free stretch ---------------------------------------------------------------------------

def stretch_options(tools, plan: DayPlan, stretch: FreeStretch, minutes: int = 30, now: Optional[datetime] = None):
    """Where in a free stretch something could go: placement.candidate_slots (the slot_options tool's own
    reasoning: right after what precedes it, in the middle, right before what follows), bounded to the stretch."""
    from thirties_core.placement import candidate_slots
    live = now if now is not None and plan.holds(now) else None
    return candidate_slots(tools, plan, minutes, live, after=stretch.start, before=stretch.end)


def what_to_plan(tools, day: date, limit: int = 5) -> List[Dict[str, str]]:
    """What could go into free time, best first (horizons.candidates_for_day: pinned to the day, due, carried, the
    week plan's): offered as one-tap choices when planning something here. Empty when there's no backlog."""
    try:
        from thirties_core.horizons import candidates_for_day
        return [{"task_id": c.task_id, "title": c.title, "why": c.why}
                for c in candidates_for_day(tools, day, limit=limit)]
    except Exception:
        return []


# --- changing the plan by hand: each gesture is one tool call ----------------------------------------------------------

def movable(span: EventSpan) -> bool:
    """What can be dragged, resized or removed: the user's own planned things. Not Work or Sleep (the tools change
    those only when the user talks about them), not calendar events (fixed: their time is the calendar's)."""
    return span.category in (SpanCategory.ACTIVITY, SpanCategory.TASK) and span.source != "calendar" \
        and not span.tentative and not span.shown_only


def snap_row(rows: float, count: int) -> int:
    """The slot a point falls in (rows from the top of the page), on the page."""
    return max(0, min(count - 1, int(rows // 1)))


def snap_boundary(rows: float, count: int) -> int:
    """The nearest boundary between slots (0 = the top of the first, count = the bottom of the last)."""
    return max(0, min(count, int(round(rows))))


def move_target(layout: DayLayout, card: Card, grab_row: int, drop_rows: float) -> int:
    """Where a card dragged by its ``grab_row``-th thirty lands: its first slot, snapped to a thirty."""
    n = len(layout.slots)
    return max(0, min(n - 1, snap_row(drop_rows, n) - grab_row))


def _said(plan: Optional[DayPlan], t: datetime) -> str:
    """A time on the page as a tool call's time (clock.clock_arg): the night's last hours carry their date, since
    the clock time alone is this morning's."""
    return clock_arg(t, plan.reaches_from) if plan is not None else format_clock(t)


def move_call(layout: DayLayout, card: Card, grab_row: int, drop_rows: float, push: bool = False
              ) -> Optional[Tuple[str, Dict[str, Any]]]:
    """A drag: update_event to the thirty it was dropped on, keeping its length. Dropped onto another item, the two
    share the time (item 17), a fixed one too: the user placed it there by hand (alongside). Only with ``push`` (a
    modifier held) does what follows slide later (push_later)."""
    if not movable(card.span):
        return None
    row = move_target(layout, card, grab_row, drop_rows)
    if row == card.row:
        return None
    args: Dict[str, Any] = {"event": card.span.id, "start": _said(layout.plan, layout.slots[row].start)}
    args["push_later" if push else "alongside"] = True
    return "update_event", args


def resize_extent(layout: DayLayout, card: Card, edge: str, rows: float) -> Tuple[int, int]:
    """The card's slots (first, count) while its top or bottom edge is dragged to ``rows``, snapped to thirties; at
    least one thirty."""
    n = len(layout.slots)
    b = snap_boundary(rows, n)
    end_row = card.row + card.rows
    if edge == "top":
        b = min(b, end_row - 1)
        return b, end_row - b
    b = max(b, card.row + 1)
    return card.row, b - card.row


def resize_call(layout: DayLayout, card: Card, edge: str, rows: float) -> Optional[Tuple[str, Dict[str, Any]]]:
    """A resize from the top (a new start, the end kept) or the bottom (a new end, the start kept): update_event,
    alongside whatever it now covers (placed by hand, a fixed item included)."""
    if not movable(card.span):
        return None
    first, count = resize_extent(layout, card, edge, rows)
    span = card.span
    if edge == "top":
        if first == card.row:
            return None
        return "update_event", {"event": span.id, "start": _said(layout.plan, layout.slots[first].start),
                                "end": format_clock(span.end_dt), "alongside": True}
    if count == card.rows:
        return None
    return "update_event", {"event": span.id, "end": format_clock(layout.slots[first + count - 1].end),
                            "alongside": True}


def record_call(title: str, start: datetime, minutes: int, plan: Optional[DayPlan] = None) -> Tuple[str, Dict[str, Any]]:
    """Filled in afterwards: a record of what happened in that stretch (done, at exactly those times)."""
    return "add_event", {"title": title.strip(), "start": _said(plan, start), "duration": f"{int(minutes)} minutes",
                         "happened": True}


def delete_call(span: EventSpan) -> Optional[Tuple[str, Dict[str, Any]]]:
    return ("remove_event", {"event": span.id}) if movable(span) else None


def restore_call(span: EventSpan, plan: Optional[DayPlan] = None) -> Tuple[str, Dict[str, Any]]:
    """Undo for a removal: the same item back at its own times (a new id; alongside, so nothing is pushed)."""
    args: Dict[str, Any] = {"title": span.title, "start": _said(plan, span.start_dt),
                            "end": format_clock(span.end_dt), "alongside": True}
    if span.task_id:
        args.update(category="task", task_id=span.task_id)
    return "add_event", args


__all__ = ["movable", "snap_row", "snap_boundary", "move_target", "move_call", "resize_extent", "resize_call",
           "delete_call", "restore_call", "record_call",
           "UNITS", "UNITS_SETTING", "DEFAULT_UNITS", "THEIRS_SETTING", "amount_text", "free_text", "normalise_units", "Slot", "Band",
           "FreeStretch", "NightStrip", "night_marks", "mark_label_top", "PencilMark", "pencil_marks", "Card", "SlotNote", "DayLayout", "day_layout", "look_of", "tickable", "WeekBar",
           "WeekColumn", "WeekLayout", "week_days", "week_layout", "unplaced_in_week", "stretch_options",
           "what_to_plan"]
