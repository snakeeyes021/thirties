"""Core domain models for the Thirties diurnal planning system.

Two layers, kept strictly apart (AGENTS.md, Anti-Pattern 3):

- The **solar canvas**: 48 ``ThirtyBlock``s for a diurnal day, starting at the
  thirty that contains sunrise. Blocks carry only physical facts (clock span,
  daylight or dark) and never change because of what the user does.
- **Event spans**: everything the user does or commits to (work, sleep,
  appointments, tasks, activities) is an ``EventSpan`` in real clock time,
  placed on top of the canvas. Spans may cross midnight and may extend past
  the canvas edges.

Occupancy, open-time budgets and the grouped views in clients are all derived
from spans; nothing about user activity is stored on blocks.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class SpanCategory(str, Enum):
    """What kind of thing an event span is."""
    WORK = "work"
    SLEEP = "sleep"
    CALENDAR = "calendar"  # comes from a calendar connector
    TASK = "task"          # linked to a backlog task
    ACTIVITY = "activity"  # anything else the user plans (lunch, gym, travel)


class SpanStatus(str, Enum):
    """What actually happened to a planned span."""
    PLANNED = "planned"
    DONE = "done"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"  # gone moot with nothing said (kinds.py): not skipped, not put off, never asked about again


def new_span_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass
class ThirtyBlock:
    """One 30-minute interval of the solar canvas.

    ``index`` is the position within the diurnal day: 0 is the thirty that
    contains sunrise, 47 is the last thirty before the next day's canvas.
    The thirties before sunrise that a day can reach back to (DayPlan.begins)
    count down from it: -1 is the one just before.
    """
    index: int
    start_dt: datetime
    end_dt: datetime
    is_sunlight: bool
    is_twilight: bool = False

    def __post_init__(self) -> None:
        if not (-47 <= self.index <= 47):
            raise ValueError(f"Block index must be in range [-47, 47], got {self.index}")
        # Compare instants: same-zone comparison uses wall time and gets the DST fall-back hour wrong.
        if self.start_dt.timestamp() >= self.end_dt.timestamp():
            raise ValueError(f"Block start_dt ({self.start_dt}) must be before end_dt ({self.end_dt})")

    @property
    def number(self) -> int:
        """1-based position shown to people (#01 is the sunrise thirty)."""
        return self.index + 1

    @property
    def duration_seconds(self) -> float:
        return self.end_dt.timestamp() - self.start_dt.timestamp()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "start_dt": self.start_dt.isoformat(),
            "end_dt": self.end_dt.isoformat(),
            "is_sunlight": self.is_sunlight,
            "is_twilight": self.is_twilight,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ThirtyBlock:
        return cls(
            index=data["index"],
            start_dt=datetime.fromisoformat(data["start_dt"]),
            end_dt=datetime.fromisoformat(data["end_dt"]),
            is_sunlight=data["is_sunlight"],
            is_twilight=data.get("is_twilight", False),
        )


@dataclass
class EventSpan:
    """Something placed on the canvas, in real clock time."""
    id: str
    title: str
    start_dt: datetime
    end_dt: datetime
    category: SpanCategory
    source: str = "user"  # "user", "routine" (defaults from config), or "calendar"
    task_id: Optional[str] = None
    source_event_id: Optional[str] = None
    is_firm: bool = False    # a hard commitment (accepted calendar event): never moved or overlapped without force
    tentative: bool = False  # an unconfirmed calendar invite awaiting the user's decision
    # Someone else's calendar event, shown for context only ("show only" calendars): it takes no time, is never
    # asked about and never moves anything (O1: the user's partner's rehearsals).
    shown_only: bool = False
    # Whose calendar it's on, when not only the user's ("Jamie's calendar"), and whether it's shared with the user
    # (on their plan, also someone else's); ask: someone else's event to ask about once (others_events.py).
    whose: str = ""
    shared: bool = False
    ask: str = ""
    status: SpanStatus = SpanStatus.PLANNED
    notes: str = ""
    # What actually happened, once known. time_source says how reliable the times are:
    # "reported" (the user said), "checkin" (inferred from a check-in), "estimated" (the
    # assistant's best guess), or "planned" (no information beyond the plan).
    actual_start: Optional[datetime] = None
    actual_end: Optional[datetime] = None
    time_source: str = ""
    # The original plan, kept when an outcome moves the span to when it really happened.
    planned_start: Optional[datetime] = None
    planned_end: Optional[datetime] = None
    # A start or end the user stated for this item when they placed it ("put the parcel drop at 4:45"), kept as
    # the time itself: shown to the minute while the item is still there (given_times.py). A time Thirties
    # picks is never kept here, and once the item moves the kept time no longer matches and stops counting.
    given_start: Optional[datetime] = None
    given_end: Optional[datetime] = None
    # The user asked to see this item's clock times: every view and message shows them as they are, wherever the item
    # moves (shown_times.py). The mark itself is a stored fact (facts.SpanFacts), read onto the item with it
    # (scheduler.StateDatabase) and never written with the item, so there's one copy of it.
    exact_time: bool = False
    # Saying an item is still going only records the fact: the last time the user said it was going (a known time
    # the activity was occurring), and the end they expect when they said one (what a done-by-itself item is logged
    # at). Neither moves or stretches anything (in_progress.py).
    last_going: Optional[datetime] = None
    expected_end: Optional[datetime] = None

    def __post_init__(self) -> None:
        if self.start_dt.timestamp() >= self.end_dt.timestamp():
            raise ValueError(f"Span '{self.title}' must start before it ends ({self.start_dt} >= {self.end_dt})")
        if isinstance(self.category, str) and not isinstance(self.category, SpanCategory):
            self.category = SpanCategory(self.category)
        if isinstance(self.status, str) and not isinstance(self.status, SpanStatus):
            self.status = SpanStatus(self.status)

    @property
    def duration_minutes(self) -> int:
        return int((self.end_dt.timestamp() - self.start_dt.timestamp()) // 60)

    @property
    def is_envelope(self) -> bool:
        """Work and sleep are long backdrops that other spans may sit on top of."""
        return self.category in (SpanCategory.WORK, SpanCategory.SLEEP)

    @property
    def is_own(self) -> bool:
        """An item of the user's own: never Work, Sleep or a calendar event."""
        return not self.is_envelope and self.source != "calendar" and self.category != SpanCategory.CALENDAR

    @property
    def opens_a_day(self) -> bool:
        """In the early morning it belongs to the day that morning opens, and that day begins with it if it's first:
        the user's own items and Work, never Sleep or a calendar event."""
        return self.is_own or self.category == SpanCategory.WORK

    def as_happened(self) -> EventSpan:
        """Work at the times it really took, as far as they're known, for working out what time is free or taken.
        The Work span itself always keeps its planned hours; when it really started and ended is a record beside
        them (day_times.py). Every other span is already where it happened, so it's returned as it is."""
        if self.category != SpanCategory.WORK or (self.actual_start is None and self.actual_end is None):
            return self
        start, end = self.actual_start or self.start_dt, self.actual_end or self.end_dt
        return replace(self, start_dt=start, end_dt=end) if start.timestamp() < end.timestamp() else self

    def overlaps(self, start: datetime, end: datetime) -> bool:
        # Instants, not wall times: same-zone comparison ignores fold (the DST fall-back hour).
        return self.start_dt.timestamp() < end.timestamp() and start.timestamp() < self.end_dt.timestamp()

    def covers(self, t: datetime) -> bool:
        return self.start_dt.timestamp() <= t.timestamp() < self.end_dt.timestamp()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "start_dt": self.start_dt.isoformat(),
            "end_dt": self.end_dt.isoformat(),
            "category": self.category.value,
            "source": self.source,
            "task_id": self.task_id,
            "source_event_id": self.source_event_id,
            "is_firm": self.is_firm,
            "tentative": self.tentative,
            "shown_only": self.shown_only,
            "whose": self.whose,
            "shared": self.shared,
            "status": self.status.value,
            "notes": self.notes,
            "actual_start": self.actual_start.isoformat() if self.actual_start else None,
            "actual_end": self.actual_end.isoformat() if self.actual_end else None,
            "time_source": self.time_source,
            "planned_start": self.planned_start.isoformat() if self.planned_start else None,
            "planned_end": self.planned_end.isoformat() if self.planned_end else None,
            "given_start": self.given_start.isoformat() if self.given_start else None,
            "given_end": self.given_end.isoformat() if self.given_end else None,
            "last_going": self.last_going.isoformat() if self.last_going else None,
            "expected_end": self.expected_end.isoformat() if self.expected_end else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> EventSpan:
        return cls(
            id=data["id"],
            title=data["title"],
            start_dt=datetime.fromisoformat(data["start_dt"]),
            end_dt=datetime.fromisoformat(data["end_dt"]),
            category=SpanCategory(data["category"]),
            source=data.get("source", "user"),
            task_id=data.get("task_id"),
            source_event_id=data.get("source_event_id"),
            is_firm=data.get("is_firm", False),
            tentative=data.get("tentative", False),
            shown_only=data.get("shown_only", False),
            whose=data.get("whose", ""),
            shared=data.get("shared", False),
            status=SpanStatus(data.get("status", "planned")),
            notes=data.get("notes", ""),
            actual_start=datetime.fromisoformat(data["actual_start"]) if data.get("actual_start") else None,
            actual_end=datetime.fromisoformat(data["actual_end"]) if data.get("actual_end") else None,
            time_source=data.get("time_source", ""),
            planned_start=datetime.fromisoformat(data["planned_start"]) if data.get("planned_start") else None,
            planned_end=datetime.fromisoformat(data["planned_end"]) if data.get("planned_end") else None,
            given_start=datetime.fromisoformat(data["given_start"]) if data.get("given_start") else None,
            given_end=datetime.fromisoformat(data["given_end"]) if data.get("given_end") else None,
            last_going=datetime.fromisoformat(data["last_going"]) if data.get("last_going") else None,
            expected_end=datetime.fromisoformat(data["expected_end"]) if data.get("expected_end") else None,
        )


@dataclass
class TaskItem:
    """A task candidate ingested from Joplin or created in conversation."""
    id: str
    source_notebook: str
    title: str
    description: str = ""
    is_checkbox_item: bool = False
    parent_note_title: Optional[str] = None
    parent_note_id: Optional[str] = None
    estimated_thirties: int = 1
    deferred_count: int = 0
    tags: List[str] = field(default_factory=list)
    section: str = ""                     # nearest heading above the item inside its note
    parent_task_id: Optional[str] = None  # the checklist item this one is indented under
    someday: bool = False                 # listed under a "someday/maybe" heading: visible, never pushed
    list_role: str = ""                   # what its note is for (lists.ROLES), once known
    urgency: str = ""                     # now / soon / whenever / someday (lists.URGENCIES), once known
    due: str = ""                         # ISO date it's due by, if the user gave one
    horizon: str = ""                     # day / week / month / year / someday (horizons.HORIZONS), once known
    guessed: bool = False                 # that urgency / horizon is only a guess (horizons.HorizonCatalog.guessed)
    occurrence: int = 0                   # which copy of the same text in its note (0 = the first open one)
    # How its line reads (list_reading.py). ``title`` stays the whole line: it's the item's link to its note.
    line_kind: str = ""                   # entry / group / question / link ("" for items not from a checklist)
    name: str = ""                        # the line without its notes ("" when that's the whole line)
    notes: List[Dict[str, str]] = field(default_factory=list)  # split off the line: estimate, blocker, when...
    state: str = ""                       # dropped / on_hold / leftover / option... ("" for a plain open entry)
    blocker: str = ""                     # what it's waiting for, if anything
    blocker_last_step: bool = False       # ...and that only holds up its last step (sending), not the rest
    path: List[str] = field(default_factory=list)  # the names of the lines it's nested under, top first
    children_done: int = 0                # entries nested directly under it: ticked,
    children_total: int = 0               # and in all (a container while some are open)
    progress: str = ""                    # what the note's body shows: not_started / started / drafting / ready
    estimate_minutes: int = 0             # a time estimate written on the line

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> TaskItem:
        return cls(**data)


# From this hour on, a time after midnight is the coming morning, not late the night before.
MORNING_FROM = 4


def four_on(day_start: datetime) -> datetime:
    """The earliest a day that starts at ``day_start`` can reach back to: 4 AM, or its own start if that's earlier."""
    return min(day_start, day_start.replace(hour=MORNING_FROM, minute=0, second=0, microsecond=0))


# Which span is shown for a thirty when several overlap: the most specific wins.
_DISPLAY_PRIORITY = {
    SpanCategory.CALENDAR: 0,
    SpanCategory.TASK: 1,
    SpanCategory.ACTIVITY: 1,
    SpanCategory.WORK: 2,
    SpanCategory.SLEEP: 3,
}


@dataclass
class DayPlan:
    """One diurnal day: the solar canvas plus the spans that touch it."""
    target_date: date
    blocks: List[ThirtyBlock]
    sunrise: datetime
    sunset: datetime
    spans: List[EventSpan] = field(default_factory=list)
    is_finalized: bool = False
    notes: str = ""
    calendar_unread: List[str] = field(default_factory=list)  # calendars that couldn't be read ("": all of them)
    holidays: List[str] = field(default_factory=list)  # the day's holidays, by name (calendars marked "holidays")
    # The early morning before sunrise (day_edges.py fills these in; the canvas itself always starts at sunrise)
    early_blocks: List[ThirtyBlock] = field(default_factory=list)  # the thirties today could reach back to
    reach: Optional[datetime] = None        # the earliest it can: 4 AM, or later when the user slept later than that
    slept_until: Optional[datetime] = None  # when last night's sleep ends, if that's before the canvas starts
    woke_early: bool = False                # ...and the user said they woke then
    next_reach: Optional[datetime] = None   # the same for the day after: from here on, a time is its morning
    next_begins: Optional[datetime] = None  # when the day after begins, if it reaches back into this canvas
    # Sunrise moves, so two canvases next to each other can leave a thirty between them (or share one)
    opens: Optional[datetime] = None        # where the day before's canvas ends, when that's before this one starts
    next_start: Optional[datetime] = None   # where the day after's canvas starts

    # --- canvas ---

    @property
    def day_start(self) -> datetime:
        return self.blocks[0].start_dt

    @property
    def day_end(self) -> datetime:
        return self.blocks[-1].end_dt

    # --- the early morning: a day can reach back before sunrise ---

    @property
    def reaches_from(self) -> datetime:
        """The earliest this day can reach back to. A clock time from here to sunrise is this day's own early
        morning, never the next day's (day_edges.py)."""
        return self.reach or four_on(self.day_start)

    def is_early(self, span: EventSpan) -> bool:
        """The user's own item this morning before the canvas starts (never Work, Sleep or a calendar event): the
        day reaches back to hold it."""
        return span.is_own and self._before_sunrise(span)

    def _before_sunrise(self, span: EventSpan) -> bool:
        return self.reaches_from.timestamp() <= span.start_dt.timestamp() < self.day_start.timestamp()

    @property
    def begins(self) -> datetime:
        """Where the day begins: at sunrise (``day_start``; or where the canvas before it ends, if that leaves a thirty
        between them), or earlier when the user woke or has something of their own, or Work, before it. Then it
        begins when they woke, or with the first of those things if that's sooner."""
        opens = self.opens or self.day_start
        early = [s.start_dt for s in self.spans
                 if s.opens_a_day and self._before_sunrise(s) and s.status != SpanStatus.SKIPPED]
        if not early and not self.woke_early:
            return opens
        first = min(early + [opens] + ([self.slept_until] if self.slept_until else []), key=lambda t: t.timestamp())
        return first.replace(minute=0 if first.minute < 30 else 30, second=0, microsecond=0)

    @property
    def ends(self) -> datetime:
        """Where the day ends: the next sunrise thirty, or sooner when the next day reaches back before it."""
        return self.next_begins or self.day_end

    def holds(self, t: datetime) -> bool:
        """``t`` is on this day, from where it begins to where it ends."""
        return self.begins.timestamp() <= t.timestamp() < self.ends.timestamp()

    @property
    def thirties(self) -> List[ThirtyBlock]:
        """The day's thirties from where it begins to where it ends: the canvas, with any before sunrise it reaches
        back to, without any the next day has claimed."""
        lo, hi = self.begins.timestamp(), self.ends.timestamp()
        return [b for b in self.early_blocks if b.start_dt.timestamp() >= lo] + \
            [b for b in self.blocks if b.start_dt.timestamp() < hi]

    def owns(self, span: EventSpan) -> bool:
        """The item is this day's, by when it starts. What the user has in the early morning, and Work, is the day's
        that morning opens, never the end of the night before; calendar events go with whichever day has begun."""
        start = span.start_dt.timestamp()
        if not span.opens_a_day:
            return self.begins.timestamp() <= start < self.ends.timestamp()
        end = self.next_reach or four_on(self.day_end)
        return self.reaches_from.timestamp() <= start < end.timestamp()

    def shows(self, span: EventSpan) -> bool:
        """The item is on this day's schedule: its own, or one still going from the night before when it began."""
        if self.owns(span):
            return True
        if span.category == SpanCategory.SLEEP:
            return span.overlaps(self.day_start, self.day_end)
        began_before = span.start_dt.timestamp() < self.begins.timestamp()
        return began_before and span.end_dt.timestamp() > self.day_start.timestamp()

    def get_block(self, index: int) -> ThirtyBlock:
        if not (0 <= index < len(self.blocks)):
            raise IndexError(f"Block index out of bounds: {index}")
        return self.blocks[index]

    def block_at(self, t: datetime) -> Optional[ThirtyBlock]:
        at = t.timestamp()  # the instant: 1:10 AM happens twice on a fall-back night
        return next((b for b in self.blocks if b.start_dt.timestamp() <= at < b.end_dt.timestamp()), None)

    # --- spans ---

    def get_span(self, span_id: str) -> Optional[EventSpan]:
        return next((s for s in self.spans if s.id == span_id), None)

    def active_spans(self) -> List[EventSpan]:
        """Spans that occupy time (unconfirmed invites and show-only events do not)."""
        return [s for s in self.spans if not s.tentative and not s.shown_only]

    def as_happened(self) -> DayPlan:
        """The same day with Work where it really was (EventSpan.as_happened): what free time is worked out from."""
        spans = [s.as_happened() for s in self.spans]
        return self if all(a is b for a, b in zip(spans, self.spans)) else replace(self, spans=spans)

    def spans_overlapping(self, start: datetime, end: datetime, include_tentative: bool = False) -> List[EventSpan]:
        pool = self.spans if include_tentative else self.active_spans()
        return sorted((s for s in pool if s.overlaps(start, end)), key=lambda s: s.start_dt.timestamp())

    def spans_in_view(self) -> List[EventSpan]:
        """All spans on this day (``shows``), in start order."""
        return sorted((s for s in self.spans if self.shows(s)), key=lambda s: s.start_dt.timestamp())

    def display_span(self, block: ThirtyBlock) -> Optional[EventSpan]:
        """The single span to show for a thirty: activities and appointments sit on top of work and sleep."""
        occupants = self.spans_overlapping(block.start_dt, block.end_dt)
        if not occupants:
            return None
        return min(occupants, key=lambda s: (_DISPLAY_PRIORITY[s.category], s.start_dt.timestamp()))

    def display_title(self, block: ThirtyBlock) -> Optional[str]:
        """Title for a thirty, joining things done at the same time ("Dinner + Audiobook")."""
        occupants = self.spans_overlapping(block.start_dt, block.end_dt)
        if not occupants:
            return None
        foreground = [s for s in occupants if not s.is_envelope]
        if not foreground:
            return self.display_span(block).title
        in_order = sorted(foreground, key=lambda s: s.start_dt.timestamp())
        if len(in_order) > 1 and all(b.start_dt.timestamp() >= a.end_dt.timestamp()
                                     for a, b in zip(in_order, in_order[1:])):
            return "\n".join(s.title for s in in_order)  # one after another inside the thirty: a line each
        titles: List[str] = []
        for s in sorted(foreground, key=lambda s: (_DISPLAY_PRIORITY[s.category], s.start_dt.timestamp())):
            if s.title not in titles:
                titles.append(s.title)
        return " + ".join(titles)

    def is_open(self, block: ThirtyBlock) -> bool:
        return not self.as_happened().spans_overlapping(block.start_dt, block.end_dt)

    def _in_envelope(self, block: ThirtyBlock) -> bool:
        return any(s.is_envelope for s in self.as_happened().spans_overlapping(block.start_dt, block.end_dt))

    # --- budgets (derived, never stored) ---

    def availability(self, now: Optional[datetime] = None) -> Dict[str, int]:
        """Open and schedulable thirties that haven't ended yet, split by daylight and dark.

        "total" counts thirties outside work and sleep; "open" those of them with nothing
        planned. With ``now``, thirties that have already ended are left out of both, so
        "Daylight 1/5" means one open daylight thirty among the five still ahead.
        """
        counts = {"daylight_open": 0, "daylight_total": 0, "dark_open": 0, "dark_total": 0}
        for b in self.thirties:
            if now is not None and b.end_dt.timestamp() <= now.timestamp():
                continue
            if self._in_envelope(b):
                continue
            key = "daylight" if b.is_sunlight else "dark"
            counts[f"{key}_total"] += 1
            if self.is_open(b):
                counts[f"{key}_open"] += 1
        return counts

    @property
    def daylight_available_count(self) -> int:
        return sum(1 for b in self.blocks if b.is_sunlight and self.is_open(b))

    @property
    def dark_available_count(self) -> int:
        return sum(1 for b in self.blocks if not b.is_sunlight and self.is_open(b))

    @property
    def daylight_discretionary_total(self) -> int:
        """Daylight thirties outside work and sleep."""
        return sum(1 for b in self.blocks if b.is_sunlight and not self._in_envelope(b))

    @property
    def dark_discretionary_total(self) -> int:
        """Dark thirties outside work and sleep."""
        return sum(1 for b in self.blocks if not b.is_sunlight and not self._in_envelope(b))

    # --- serialization ---

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": 2,
            "target_date": self.target_date.isoformat(),
            "blocks": [b.to_dict() for b in self.blocks],
            "sunrise": self.sunrise.isoformat(),
            "sunset": self.sunset.isoformat(),
            "spans": [s.to_dict() for s in self.spans],
            "is_finalized": self.is_finalized,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> DayPlan:
        if "spans" not in data:
            from thirties_core.legacy import plan_from_legacy_dict
            return plan_from_legacy_dict(data)
        return cls(
            target_date=date.fromisoformat(data["target_date"]),
            blocks=[ThirtyBlock.from_dict(b) for b in data["blocks"]],
            sunrise=datetime.fromisoformat(data["sunrise"]),
            sunset=datetime.fromisoformat(data["sunset"]),
            spans=[EventSpan.from_dict(s) for s in data.get("spans", [])],
            is_finalized=data.get("is_finalized", False),
            notes=data.get("notes", ""),
        )
