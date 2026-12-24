"""Shared, model-agnostic schedule tool API.

Every brain (see ``thirties_core.brains``) changes the day plan only through
``PlanTools``. Tools take natural clock times ("4:30 PM") and durations
("2 hours"); all time arithmetic, overlap checks and persistence happen here,
so no brain ever does schedule math itself (AGENTS.md §3).

Tool results are short plain-English sentences in clock time. A result that
starts with ``NOT_DONE`` means nothing was changed, and says why.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from thirties_core.assistant_tools import (
    ASSISTANT_READ_ONLY,
    ASSISTANT_TOOL_SPECS,
    AssistantTools,
    OtherDaySpan,
    Services,
    ToolError,
)
from thirties_core.astronomy import get_current_time, get_diurnal_date
from thirties_core.calendar_engine import CalendarEvent, series_key
from thirties_core.clock import (
    thirty_ceil,
    unmarked_lines,
    thirty_of,
    ClockError,
    format_clock,
    format_duration,
    parse_day,
    parse_duration_minutes,
    parse_shift_minutes,
    resolve_clock,
)
from thirties_core.message_tools import MESSAGE_READ_ONLY, MESSAGE_TOOL_SPECS, MessageTools
from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus, new_span_id
from thirties_core.scheduler import DeterministicScheduler

logger = logging.getLogger(__name__)

NOT_DONE = "NOT_DONE"
# The user saying the time is now ("starting it now", "right now"): that minute is theirs, never rounded.
_NOW_SAID_RE = re.compile(r"\b(?:right )?now\b|\bjust (?:started|starting|began|got going)\b", re.IGNORECASE)
# --- what happens to an item's line on today's list when it comes off today's plan (off_today.leave_list) ---
TODAY_LIST_PARAM = ("What happens to its line on today's list, by what the user meant: 'off' (default: off "
                    "today's list too, and it doesn't come back by itself; its own list, if it has one, keeps it), "
                    "'later' (off today, back on a later day this week or the day the user named), 'tomorrow' "
                    "(kept for tomorrow's plan), or 'drop' (dropped for good; only when the user says to drop it "
                    "for good). Nothing stays on today's list without a time: to keep it today, move it instead.")
# --- end today's list ---

# Tool contract shared by every brain. Times are clock strings like "4:30 PM";
# durations and shifts are phrases like "90 minutes" or "+1 hour".
TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "add_event",
        "description": "Put something on the schedule.",
        "parameters": {
            "title": "What it is, e.g. 'Gardening' or 'Travel to dentist'.",
            "start": "Clock time it starts, e.g. '5:00 PM'.",
            "end": "Clock time it ends. Give either end or duration.",
            "duration": "How long, e.g. '2 hours' or '30 minutes'. Give either end or duration.",
            "category": "'activity' (default), 'task' (with task_id), 'work' or 'sleep'.",
            "task_id": "Backlog task ID when scheduling a backlog task.",
            "replace_overlaps": "true only when the user says it replaces what's there ('instead', 'replace'): trims or "
                                "removes the planned activities it covers (never fixed ones).",
            "alongside": "true if it happens during something fixed (an audiobook on the drive to an appointment).",
            "happened": "true for a record of something that already happened at that time (it's over): it's "
                        "recorded as done, with exactly those times, never planned.",
            "push_later": "true only when the user asks to make room by sliding what follows later, in order.",
            "fixed": "true if its time is set by someone else's clock (an appointment, a ride, a show, a call at a "
                     "set time): it keeps its exact time and never slides. false if it's flexible. Leave it out "
                     "when it's obvious (appointments, flights and rides are fixed; chores are flexible).",
            "day": "Which day, e.g. 'tomorrow', 'Monday', 'Oct 20' (default: the day being planned).",
            "again": "true to plan a second session of something already planned that day (e.g. two dev sessions). "
                     "To move an item, use update_event instead.",
            "because": "The user's exact words this item comes from, quoted from their message.",
        },
        "required": ["title", "start", "because"],
    },
    {
        "name": "update_event",
        "description": "Change an existing item: new start and/or end, new duration, a shift, or a new title. A "
                       "calendar event takes only a start or end the user gives for it, or a to_day (kept on their "
                       "plan; the calendar itself isn't changed).",
        "parameters": {
            "event": "The item's id (or its exact title).",
            "start": "New start clock time. Without an end or duration, an activity keeps its length (it moves); work and sleep keep their end.",
            "end": "New end clock time. If no start is given, the start stays where it is.",
            "duration": "New length, keeping the start.",
            "shift": "Move the whole item, keeping its length: '+1 hour' is later, '-30 minutes' is earlier.",
            "title": "New title.",
            "replace_overlaps": "true only when the user says it replaces what's there: trims or removes the planned "
                                "activities it covers (never fixed ones).",
            "push_later": "true only when the user asks to slide what follows later to make room.",
            "alongside": "true if it happens during something fixed (reading on the train, a long session across a "
                         "short fixed one).",
            "to_day": "Move it to another day, e.g. 'tomorrow' (start/end are then on that day; default keeps the clock time).",
            "alone": "set it only if the user wants this one routine step moved while the other steps of its "
                     "part stay put; left out, the part goes with it.",
            "day": "The day the item is on (default: the day being planned).",
            "because": "The user's exact words that ask for this change (a move, or where the item goes), quoted "
                       "from their message. Pass it whenever they asked for the change, even without a move word "
                       "(\"the glue goes after the 1:20 inspection\"); with no words of theirs to cite, leave the "
                       "item where it is.",
        },
        "required": ["event"],
    },
    {
        "name": "remove_event",
        "description": "Take an item off the schedule (including work or sleep, e.g. for a day off). Taking "
                       "something off today isn't dropping it: it stays to do on its list. If the user says it "
                       "happened (done, paid, sent), mark it done with log_outcome instead. Its line on today's "
                       "list goes with it unless you say otherwise (today_list).",
        "parameters": {"event": "The item's id (or its exact title).", "day": "The day the item is on (default: the day being planned).",
                       "today_list": TODAY_LIST_PARAM},
        "required": ["event"],
    },
    {
        "name": "swap_events",
        "description": "Swap two planned items. Back-to-back items trade places in order; others trade start times.",
        "parameters": {"first": "One item's id or title.", "second": "The other item's id or title.",
                       "day": "The day they're on (default: the day being planned)."},
        "required": ["first", "second"],
    },
    {
        "name": "set_item_facts",
        "description": "Record facts about an item that Python then keeps wherever it's placed: what it has to come "
                       "after or be done before, a window (not before / done by), that it needs daylight, or that it "
                       "stays put. Works for an item not planned yet too (by its title, for that day). With every_day=true they "
                       "hold for the item by name, every day (\"dinner takes an hour\", \"fish food is at 5\", "
                       "\"Journal and brush teeth go with the shower\", \"nothing outside until after the shower\": "
                       "event 'outside'), even if it isn't planned today.",
        "parameters": {"event": "The item's id or title (with every_day, its name).",
                       "after": "Item(s) it must come after, by id or title (e.g. 'Shower').",
                       "not_before": "Clock time it can't start before (e.g. '3:00 PM').",
                       "before": "Item(s) it must be done before, by id or title (e.g. 'Client call').",
                       "done_by": "Clock time it must be done by (e.g. '2:30 PM'); with not_before, a window.",
                       "daylight": "true if it needs daylight (outdoors).",
                       "stays_put": "true if it keeps its time when the day is redrawn (a meal at a set time).",
                       "every_day": "true if the user says it holds every day, not just today.",
                       "length": "Its usual length, e.g. '1 hour' (every day).",
                       "at": "The time it's at every day, e.g. '5:00 PM'; it then never moves (every day).",
                       "goes_with": "Item(s) it's done together with, right after them (every day).",
                       "kind": "When the user says what kind of thing it is: 'once' (done means finished), "
                               "'ongoing' (worked on over time; stays open until finished) or 'daily'.",
                       "repeats": "When the user says its deadline comes round again: 'monthly', 'quarterly' or "
                                  "'yearly' (a missed one then moves to the next, and its work is planned back "
                                  "from there). Never guess it.",
                       "effort": "How much work it needs for each deadline, as hours or sessions ('12 hours', "
                                 "'6 sessions'): what the user said, or your own estimate when Python asks for one "
                                 "(then set effort_is_estimate). Python plans it back from the deadline.",
                       "effort_is_estimate": "true when effort is your estimate rather than the user's words; it's "
                                             "shown as an estimate, and the user can correct it.",
                       "lead": "How long before its deadline the work starts, when the user says ('a month', "
                               "'2 weeks'); otherwise Python starts it as soon as there's room.",
                       "season": "When the user says it only makes sense in some months: a season ('summer', "
                                 "'a winter thing') or months ('May to September'); 'all year' clears it. It's then "
                                 "planned only in those months. Never guess it.",
                       "day": "The day it's on (default: the day being planned)."},
        "required": ["event"],
    },
    {
        "name": "redraw",
        "description": "Redraw the rest of today from now: the planned items still to do (including ones that "
                       "weren't reported) are laid out again in order, around fixed commitments and the items' "
                       "facts, never earlier than they were planned. Only when the user asks for a new plan or "
                       "agrees to one. Says what doesn't fit before bedtime. Can be undone with undo_redraw.",
        "parameters": {},
        "required": [],
    },
    {
        "name": "undo_redraw",
        "description": "Put today back the way it was before the last redraw.",
        "parameters": {},
        "required": [],
    },
    {
        "name": "clear_time",
        "description": "Free up a stretch of time by trimming or removing planned activities in it. Calendar events are kept.",
        "parameters": {
            "start": "Clock time the stretch starts.",
            "end": "Clock time the stretch ends.",
            "include_work": "true to also clear work in that stretch.",
            "include_sleep": "true to also clear sleep in that stretch.",
            "day": "Which day (default: the day being planned).",
            "today_list": "For the items it takes off the plan: " + TODAY_LIST_PARAM,
        },
        "required": ["start", "end"],
    },
    {
        "name": "find_open_time",
        "description": "Look up free stretches of time. Read-only; you will see the result before replying.",
        "parameters": {
            "duration": "Minimum length needed, e.g. '1 hour'.",
            "after": "Earliest clock time to consider.",
            "before": "Latest clock time to consider.",
            "daylight": "true for daylight only, false for dark only.",
            "day": "Which day (default: the day being planned).",
        },
        "required": [],
    },
    {
        "name": "slot_options",
        "description": "Where something new could go when the user gives no time, or says 'later': the candidate "
                       "slots, each with what's around it and how full that part of the day is. Read-only; pick one "
                       "with a short reason (don't cram a packed stretch), then add it.",
        "parameters": {
            "duration": "How long it takes, e.g. '1 hour' (default 30 minutes).",
            "after": "Earliest clock time to consider.",
            "before": "Latest clock time to consider.",
            "daylight": "true for daylight only, false for dark only.",
            "later": "true when the user said 'later' (a real gap later on, not the next free block).",
            "day": "Which day (default: the day being planned).",
        },
        "required": [],
    },
    {
        "name": "doing_now",
        "description": "The user says what they're doing now, or that something has just started (\"I'm in the "
                       "shower\", \"heading out for errands\", \"the dishwasher's going\", \"I need to rest for an "
                       "hour\"). It records when it began and that is all: an item on the plan keeps its place, nothing "
                       "else moves (a replan comes only when they ask for one), and a new one is added in the current "
                       "block. Rests are different: one they ask for claims its stretch of the day, and whatever "
                       "sat there goes after it. Not a done: mark it done when they say it's finished.",
        "parameters": {
            "item": "The item's id or title (a new one is added as said).",
            "until": "Clock time it lasts until, if they said.",
            "duration": "How long it lasts, if they said (else its usual length).",
            "by_itself": "true for something that runs by itself while they do other things (a dishwasher, a "
                         "load of laundry): recorded as started, nothing moves.",
        },
        "required": ["item"],
    },
    {
        "name": "push_back",
        "description": "Push the rest of today back by an amount ('push everything back 45 minutes'). Every flexible "
                       "item still to do moves that much later, including the one happening now and ones past their "
                       "time that weren't marked. Fixed things, work and sleep stay; an item that would land on a "
                       "fixed thing goes right after it. Says what no longer fits before bedtime. Undo with undo_redraw.",
        "parameters": {
            "by": "How much later, e.g. '2 hours'.",
            "since": "Only items from this clock time on (default: everything not done from that long ago on).",
        },
        "required": ["by"],
    },
    {
        "name": "set_sharing",
        "description": "Record what the user said about two kinds of items sharing time, when it holds generally "
                       "('dev sessions can go alongside anything', 'never a call during the shower'), so Python stops "
                       "or keeps flagging them.",
        "parameters": {
            "first": "One kind of item, e.g. 'dev' or 'Shower'.",
            "second": "The other kind, or 'anything'.",
            "together": "true if they can share time, false if one has to move.",
        },
        "required": ["first", "second", "together"],
    },
    {
        "name": "list_schedule",
        "description": "Show a day's schedule (any day). Read-only; you will see the result before replying.",
        "parameters": {"day": "Which day, e.g. 'tomorrow' or 'Oct 20' (default: the day being planned).",
                       "exact": "true to show minute times of items shorter than 30 minutes (only if the user asks)."},
        "required": [],
    },
    {
        "name": "resolve_calendar_event",
        "description": "Record the user's decision on an unconfirmed calendar invite. \"Not mine\" (someone else's "
                       "event) is attend=false. On someone else's calendar it covers the whole recurring series.",
        "parameters": {
            "event": "The invite's id (or its exact title).",
            "attend": "true if the user is going, false if not (or it isn't theirs).",
            "series": "true/false to say whether it holds for every time this recurring event comes up (\"I go "
                      "every week\", \"just this once\"); leave out otherwise.",
        },
        "required": ["event", "attend"],
    },
    {
        "name": "hide_for_today",
        "description": "Hide one of someone else's events (Not yours today) for today only (\"hide that one\"). "
                       "Nothing else changes; it's back tomorrow. For every time it comes up, use "
                       "resolve_calendar_event with attend=false.",
        "parameters": {"event": "The event's id or title."},
        "required": ["event"],
    },
    {
        "name": "not_yours_today",
        "description": "The ids of today's Not yours today events, as listed. Read-only.",
        "parameters": {},
        "required": [],
    },
]

from thirties_core.day_proposal import PROPOSAL_READ_ONLY, PROPOSAL_TOOL_SPECS  # noqa: E402
from thirties_core.list_tools import LIST_READ_ONLY, LIST_TOOL_SPECS  # noqa: E402 (after assistant_tools)
from thirties_core.routines import ROUTINE_TOOL_SPECS  # noqa: E402

SCHEDULE_TOOL_SPECS = TOOL_SPECS
TOOL_SPECS = (SCHEDULE_TOOL_SPECS + ASSISTANT_TOOL_SPECS + ROUTINE_TOOL_SPECS + PROPOSAL_TOOL_SPECS + MESSAGE_TOOL_SPECS
              + LIST_TOOL_SPECS)
READ_ONLY_TOOLS = ({"list_schedule", "find_open_time", "slot_options", "not_yours_today"} | ASSISTANT_READ_ONLY
                   | PROPOSAL_READ_ONLY
                   | MESSAGE_READ_ONLY | LIST_READ_ONLY)


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "attend", "accept", "going")
    return bool(value)


_JOINER = re.compile(r"\s+(?:/|&|\+|and|with)\s+|\s*/\s*", re.IGNORECASE)


def _merge_intervals(intervals: List[Tuple[datetime, datetime]]) -> List[Tuple[datetime, datetime]]:
    merged: List[Tuple[datetime, datetime]] = []
    for start, end in sorted(intervals, key=lambda iv: (iv[0].timestamp(), iv[1].timestamp())):  # instants (DST)
        if merged and start.timestamp() <= merged[-1][1].timestamp():
            merged[-1] = (merged[-1][0], max(merged[-1][1], end, key=lambda t: t.timestamp()))
        else:
            merged.append((start, end))
    return merged


@dataclass(frozen=True)
class SpanState:
    title: str
    start_dt: datetime
    end_dt: datetime
    category: str
    status: str
    tentative: bool
    is_firm: bool


@dataclass
class PlanSnapshot:
    spans: Dict[str, SpanState]
    ambiguous_event_ids: set[str]
    is_finalized: bool


@dataclass
class StateDelta:
    added: List[str]
    removed: List[str]
    changed: List[str]
    resolved_events: List[str]
    finalized_changed: bool

    @property
    def total_changes(self) -> int:
        return (len(self.added) + len(self.removed) + len(self.changed)
                + len(self.resolved_events) + (1 if self.finalized_changed else 0))


ENVELOPE_WORDS_RE = re.compile(r"\b(work\w*|job|shift|office|sleep\w*|slept|bed\w*|wak\w*|woke|awake|nap\w*|"
                               r"alarm|night|tired|late|day off|off (?:today|tomorrow)|holiday|vacation|pto|sick)\b", re.IGNORECASE)
# Items may share time, so trimming, removing or sliding another item happens only when the user's message asks for it
# (10-21: an item removed unasked; 10-27: a one-hour item split at 8:00). Broad on purpose: a false refusal costs a retry.
REPLACE_WORDS_RE = re.compile(r"\b(instead|replac\w*|rather|swap\w*|drop\w*|cancel\w*|scrap\w*|ditch\w*|remov\w*|"
                              r"clear\w*|bump\w*|nix|get rid|in place of|over\s?(?:write|ride)\w*|trim\w*|cut\w*|"
                              r"shorten\w*)\b", re.IGNORECASE)
# the user asking for something to come off the plan, without necessarily naming it ("take that off")
REMOVE_WORDS_RE = re.compile(r"\b(remov\w*|delet\w*|drop\w*|cancel\w*|scrap\w*|ditch\w*|nix|get rid|take\b.{0,30}\boff|"
                             r"off (?:the|my) (?:plan|schedule|day|list)|clear\w*|never ?mind|forget (?:it|that|about)|"
                             r"not (?:doing|going)|instead|replac\w*|rather)\b", re.IGNORECASE)
PUSH_WORDS_RE = re.compile(r"\b(push\w*|back|later|slid\w*|shift\w*|bump\w*|delay\w*|postpon\w*|mov\w*|make room|"
                           r"after|behind|late|run(?:s|ning)? (?:over|long)|ran (?:over|long)|overr?an|reflow\w*|"
                           r"rest of|everything|resched\w*|slip\w*)\b", re.IGNORECASE)

# the tools that record that something was done, skipped or dropped: a goal, an item, one someone else did
RECORDING_TOOLS = {"log_outcome", "check_goal", "done_by_someone"}


class PlanTools:
    """Executes schedule tool calls against a DayPlan and persists the result."""

    def __init__(
        self,
        day_plan: DayPlan,
        ambiguous_events: List[CalendarEvent],
        scheduler: Optional[DeterministicScheduler],
        services: Optional[Services] = None,
    ) -> None:
        self.day_plan = day_plan
        self.ambiguous_events = list(ambiguous_events)
        self.scheduler = scheduler
        if services is None and scheduler is not None:
            services = Services.for_db(scheduler.state_db)
        self.services = services
        self.assistant = AssistantTools(self, services) if services else None
        self._other_days: Dict[Any, DayPlan] = {}
        self._home_plan: Optional[DayPlan] = None  # the plan in use while a call works on another day (execute)
        self.successful_changes = 0  # every tool call that changed something, on any day or store
        self.outcomes_logged = 0  # successful calls that record an outcome (RECORDING_TOOLS)
        self.titles_seen: Dict[str, str] = {}  # each item's id with its title, as it was before a call (true_claims.py)
        self.user_message: Optional[str] = None  # this turn's message, when a person is talking (see _envelope_ok)
        self.by_hand = False  # a tool run from the app's own controls (a drag, a button): the user did it
        # (what the user said last, the last message they saw) before this turn: what their words can point back
        # to (done_reference.py)
        self.prior_exchange: Optional[tuple] = None
        self.recent_said: Optional[list] = None  # the user's last few messages before this turn (change_asks.py)
        self.shown_schedule: Optional[str] = None  # what show_schedule laid out this turn (message_tools)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @property
    def _state_db(self):
        return self.scheduler.state_db if self.scheduler else None

    def _now(self) -> datetime:
        return get_current_time(self.day_plan.day_start.tzinfo)

    def today(self):
        """The diurnal date it is right now (before sunrise still counts as yesterday)."""
        gen = self.scheduler.config.general if self.scheduler else None
        if gen is None:
            return self.day_plan.target_date
        return get_diurnal_date(self._now(), lat=gen.latitude, lon=gen.longitude, tz_name=gen.timezone)

    def is_current(self, plan: DayPlan) -> bool:
        """The day being lived: today, or the day that starts at the coming sunrise once it's near (planning at 7 on a
        dark morning is planning that day; Today lists it). The evening before isn't: that's planning ahead."""
        today = self.today()
        return plan.target_date == today or (plan.target_date == today + timedelta(days=1)
                                             and self._now() >= plan.day_start - timedelta(hours=3))

    def plan_for(self, day: Any) -> DayPlan:
        """The plan for a day given as text ('tomorrow', 'Oct 20') relative to today."""
        if day in (None, ""):
            return self.day_plan
        target = parse_day(day, self.today())
        for plan in (self.day_plan, self._home_plan):
            # The plan in use, even while a call is on another day: apply_rollover moves yesterday's item "to
            # today", and a fresh copy of today would hide it from add_event's duplicate guard (10-31: an item
            # planned twice).
            if plan is not None and target == plan.target_date:
                return plan
        if self.scheduler is None:
            raise ToolError("Other days are not available here.")
        if target not in self._other_days:
            self._other_days[target] = self.scheduler.build_day_plan(target)[0]
        return self._other_days[target]

    def open_windows_for(self, plan: DayPlan):
        saved = self.day_plan
        self.day_plan = plan
        try:
            return self.open_windows()
        finally:
            self.day_plan = saved

    def _separate_things(self, title: str, ignore: Optional[str] = None) -> None:
        """One item per thing: a title joining two things the user already has ("Recipe app dev / Message Riley")
        is refused, so each keeps its own outcome, check-in and statistics."""
        parts = [p.strip().lower() for p in _JOINER.split(title) if p.strip()]
        if len(parts) < 2:
            return
        known = {s.title.lower() for s in self.day_plan.spans if s.id != ignore and not s.is_envelope}
        if self.services is not None:
            known |= {t.title.lower() for t in self.services.tasks}

        def is_known(part: str) -> bool:
            return len(part) > 2 and any(part == k or (len(part) > 5 and k.startswith(part)) for k in known)

        matched = [p for p in parts if is_known(p)]
        if len(matched) >= 2:
            raise ToolError(f"'{title}' is {len(parts)} separate things. Give each its own item; items can share "
                            f"the same time.")

    def _start(self, text: Any) -> datetime:
        return resolve_clock(str(text), self.day_plan.day_start)

    def _end(self, text: Any, start: datetime) -> datetime:
        return resolve_clock(str(text), self.day_plan.day_start, after=start)

    def _stack_short(self, start: datetime, end: datetime, ignore: Optional[str] = None) -> Tuple[datetime, datetime]:
        """Something under 30 minutes put at the start of a thirty that already holds short items goes after them,
        so three five-minute errands at 5:00 run 5:00, 5:05, 5:10. Only the new item moves, and only inside its
        thirty: a minute time the user gave is kept, and when the thirty is full it simply shares the time."""
        length = end - start
        if length >= timedelta(minutes=30) or start != thirty_of(start):
            return start, end
        block = thirty_of(start)
        shorts = [s for s in self.day_plan.spans_overlapping(block, block + timedelta(minutes=30))
                  if s.id != ignore and not s.is_envelope and s.duration_minutes < 30
                  and s.start_dt >= block and s.end_dt <= block + timedelta(minutes=30)]
        if not any(s.overlaps(start, end) for s in shorts):
            return start, end
        after = max(s.end_dt for s in shorts)
        if after + length <= block + timedelta(minutes=30):
            return after, after + length
        return start, end

    @staticmethod
    def _snap(start: datetime, end: datetime) -> Tuple[datetime, datetime]:
        """The user lives in thirties: something 30 minutes or longer starts on a thirty, and anything that
        wouldn't fit in the thirty it was put in moves to the next one. Lengths stay as they are."""
        length = end - start
        if length >= timedelta(minutes=30):
            begin = thirty_ceil(start)
        elif start + length <= thirty_of(start) + timedelta(minutes=30):
            return start, end
        else:
            begin = thirty_ceil(start)
        return begin, begin + length

    def _user_said(self, dt: datetime) -> bool:
        """A minute time the user said in this message ("8:47") is a real time, not one Thirties picked."""
        if not self.user_message or dt.minute in (0, 30):
            return False
        from thirties_core.clock import real_times
        if ((dt.hour % 12) or 12, dt.minute) in real_times(self.user_message):
            return True
        # "starting it now": the current minute is a time the user gave, not one Thirties picked
        now = self._now().replace(second=0, microsecond=0)
        return dt.replace(second=0, microsecond=0) == now and bool(_NOW_SAID_RE.search(self.user_message))

    def _keep_to_blocks(self, start: datetime, end: datetime) -> Tuple[datetime, datetime]:
        """A flexible item Thirties places keeps to blocks (10-28 and 10-29: items placed at odd
        minutes like 9:35 and 8:47); a time the user gave is kept as it is (AGENTS §7.1: rounded only when Thirties picks a time), so a
        one-hour item the user put at 7:30 is never cut or moved at a block line (10-27)."""
        if self._user_said(start):
            return start, end
        return self._snap(start, end)

    def _is_fixed(self, span: EventSpan) -> bool:
        """Set by someone else's clock: a calendar event, a firm commitment, or an item that stays put (today, or
        at a fixed time every day: item_facts)."""
        if span.source == "calendar" or span.is_firm:
            return True
        if self._state_db is None:
            return False
        if not span.is_envelope and self._lasting().for_item(span.title).fixed_at:
            return True
        try:
            return self._facts().get(span.id).anchored
        except ToolError:
            return False

    def _is_routine(self, span: EventSpan) -> bool:
        """A fixed routine: something at its own time by itself (one without steps, a step of a fixed one, or an
        item that's always at one time). It keeps its time, but it never stops anything being set across it, by the
        user or the assistant:
        the two share the time, and whether to plan around it is the assistant's judgement."""
        if span.source == "calendar" or span.is_firm or span.is_envelope or self._state_db is None:
            return False
        if span.source == "routine":  # a routine's own part, as Thirties placed it
            return True
        if any(self._lasting().for_item(name).fixed_at for name in [span.title] + self._lasting_aliases(span.task_id)):
            return True
        from thirties_core.routines import RoutineBook
        from thirties_core.step_times import key as step_key
        return step_key(span.title) in RoutineBook(self._state_db).own_time_titles()

    def _blocks(self, span: EventSpan) -> bool:
        """Fixed, and not a routine: something new may not overlap it without alongside."""
        return self._is_fixed(span) and not self._is_routine(span)

    def _set_fixed(self, span: EventSpan, fixed: bool) -> None:
        if self._state_db is None:
            return
        store = self._facts()
        facts = store.get(span.id)
        facts.anchored = fixed
        store.set(span.id, facts)

    def _lasting(self):
        """What holds every day for items by name (item_facts.LastingFacts), or None without a database."""
        from thirties_core.item_facts import LastingFacts
        return LastingFacts(self._state_db) if self._state_db is not None else None

    def _lasting_aliases(self, task_id: Optional[str]) -> List[str]:
        """Other names an item's lasting facts may be kept under: the list item it's linked to."""
        task = next((t for t in (self.services.tasks if self.services else []) if task_id and t.id == task_id), None)
        return [task.title] if task is not None else []

    def describe(self, span: EventSpan) -> str:
        """An item with its real times, and the block(s) it's in: the model reads both, and tells a schedule in
        blocks but one item by its real time and block ("12:15, in the 12:00 block")."""
        length = format_duration(span.duration_minutes)
        first, last = thirty_of(span.start_dt), thirty_of(span.end_dt - timedelta(seconds=1))
        where = f"in the {format_clock(first)} block" if first == last else \
            f"blocks {format_clock(first)} – {format_clock(thirty_ceil(span.end_dt))}"
        on_blocks = span.start_dt == first and span.end_dt == thirty_ceil(span.end_dt)
        times = f"{format_clock(span.start_dt)} – {format_clock(span.end_dt)} ({length})"
        fixed = ", fixed" if span.category in (SpanCategory.ACTIVITY, SpanCategory.TASK) and self._is_fixed(span) else ""
        from thirties_core.item_path import span_label, tasks_of  # a nested list item with its parents
        name = span_label(span, tasks_of(self))
        from thirties_core.under_way import recorded  # under way: when it began, for the record (under_way.py)
        began = f"; under way, {recorded(span)}" if recorded(span) else ""
        return f"{name}, {times}" + ("" if on_blocks and not fixed else f" ({where}{fixed})") + began

    def _find_span(self, ref: Any) -> EventSpan:
        ref_str = str(ref or "").strip()
        if not ref_str:
            raise ToolError("Say which item (its id or title).")
        from thirties_core.day_edges import this_mornings  # this morning's records before the plan are the day's too
        in_view = this_mornings(self.day_plan) + self.day_plan.spans_in_view()
        for span in in_view:
            if span.id == ref_str or span.id == f"cal:{ref_str}" or span.source_event_id == ref_str:
                return span
        lowered = ref_str.lower()
        from thirties_core.item_path import SEP, leaf, span_label, tasks_of
        if SEP.strip() in ref_str:  # a nested item said back the way Thirties names it: its own line underneath
            tasks = tasks_of(self)
            named = [s for s in in_view if " ".join(span_label(s, tasks).lower().split()) == " ".join(lowered.split())]
            if len(named) == 1:
                return named[0]
            if not any(lowered in s.title.lower() for s in in_view):
                return self._find_span(leaf(ref_str))
        from thirties_core.titles import title_of
        exact = [s for s in in_view if s.title.lower() == lowered] or \
            [s for s in in_view if title_of(s.title).lower() == lowered]  # by its short title too (11-07)
        if len(exact) == 1:
            return exact[0]
        partial = [s for s in in_view if lowered in s.title.lower()]
        if len(partial) == 1:
            return partial[0]
        if exact or partial:
            options = "; ".join(f"{self.describe(s)} [id {s.id}]" for s in (exact or partial))
            raise ToolError(f"'{ref_str}' matches several items: {options}. Use the id.")
        other = self._plan_holding(ref_str)
        if other is not None:
            raise OtherDaySpan(f"{ref_str} is on the plan for {other.target_date.strftime('%A, %B %d')}, not this "
                               f"day's: call again with day='{other.target_date.isoformat()}'.", other)
        raise ToolError(f"There is no item '{ref_str}' on this day's schedule.")

    def _plan_holding(self, span_id: str) -> Optional[DayPlan]:
        """The other day's plan an item id is on (its start's date, or the day before for one after midnight)."""
        db = self._state_db
        span = db.get_span(span_id) if db is not None and hasattr(db, "get_span") else None
        if span is None:
            return None
        local = span.start_dt.astimezone(self.day_plan.day_start.tzinfo).date()
        for d in (local, local - timedelta(days=1)):
            if d == self.day_plan.target_date:
                continue
            try:
                plan = self.plan_for(d)
            except ToolError:
                return None
            if any(s.id == span_id for s in plan.spans_in_view()):
                return plan
        return None

    def _conflicts(self, span: EventSpan) -> List[EventSpan]:
        """The hard conflicts: active spans this span may not overlap.

        Planned items may overlap, nest and coincide freely (10-26: the user wanted
        items to overlap rather than be moved), and anything may sit on work and sleep. The only hard conflicts are fixed things (calendar
        commitments and fixed-time items), and work or sleep against another span of the same kind.
        """
        others = [s for s in self.day_plan.spans_overlapping(span.start_dt, span.end_dt) if s.id != span.id
                  and s.status != SpanStatus.SKIPPED]  # a skipped item didn't happen: its time is free
        if span.is_envelope:
            return [s for s in others if s.category == span.category]
        # a fixed thing that's already happened (or gone by unreported) has no time left to protect: it shares
        return [s for s in others if not s.is_envelope and s.status == SpanStatus.PLANNED and self._blocks(s)]

    def _sharing(self, span: EventSpan) -> List[EventSpan]:
        """The other planned items this span shares time with (not work or sleep; of the fixed ones, only routines)."""
        return [s for s in self.day_plan.spans_overlapping(span.start_dt, span.end_dt) if s.id != span.id
                and s.status != SpanStatus.SKIPPED and not s.is_envelope and not self._blocks(s)]

    def _sharing_rules(self):
        if self._state_db is None:
            return None
        from thirties_core.sharing import SharingRules
        return SharingRules(self._state_db)

    def _push_wanted(self, span: EventSpan, push_later: Any, alongside: Any) -> bool:
        """push_later, or the user's own words asking for it (moving one item and
        asking for room around it) when the item lands on something planned: Python does the moving, the model needn't remember to."""
        if _as_bool(push_later):
            return True
        if _as_bool(alongside) or span.is_envelope:
            return False
        from thirties_core.sharing import wants_push
        # --- sliding along unasked needs words for a group (move_scope.py) ---
        from thirties_core.move_scope import push_said
        if not push_said(self):
            return False
        # --- end words for a group ---
        return wants_push(self.user_message) and any(s.status == SpanStatus.PLANNED for s in self._sharing(span))

    def _push_asked(self) -> None:
        """Sliding other items later happens only when the user asks for it ("push the rest back")."""
        if self.user_message is not None and not PUSH_WORDS_RE.search(self.user_message):
            raise ToolError("Items can share time: add or move it without push_later and nothing else moves. Slide "
                            "what follows only when the user asks ('push the rest back').")

    def _persist(self, span: EventSpan) -> None:
        if self._state_db and span.source != "calendar":
            self._state_db.upsert_span(span)

    def _drop(self, span: EventSpan) -> None:
        self.day_plan.spans = [s for s in self.day_plan.spans if s.id != span.id]
        if self._state_db and span.source != "calendar":
            self._state_db.delete_span(span.id)

    def _carve(self, span: EventSpan, start: datetime, end: datetime) -> str:
        """Remove [start, end) from a span: delete, trim, or split it. Returns a description."""
        before = self.describe(span)
        start_t, end_t, s_t, e_t = start.timestamp(), end.timestamp(), span.start_dt.timestamp(), span.end_dt.timestamp()
        if start_t <= s_t and e_t <= end_t:  # instants: wall times repeat on the DST fall-back night
            self._drop(span)
            return f"removed {before}"
        if s_t < start_t and end_t < e_t:
            tail = EventSpan(
                new_span_id(), span.title, end, span.end_dt, span.category, source=span.source,
                task_id=span.task_id, status=span.status,
            )
            span.end_dt = start
            self.day_plan.spans.append(tail)
            self._persist(span)
            self._persist(tail)
            return f"split {before} around the cleared time"
        if s_t < start_t:
            span.end_dt = start
        else:
            span.start_dt = end
        self._persist(span)
        return f"trimmed {before} to {format_clock(span.start_dt)} – {format_clock(span.end_dt)}"

    def _place(self, span: EventSpan, replace_overlaps: bool, alongside: bool = False) -> List[str]:
        """Place a new or moved span: one coherent model for overlapping, nested and coincident items.

        Placing an item never trims, splits, pushes or removes another: they share the time, and the result says so
        (so a reply reads them as one entry, "Garden app dev + Recipe app dev"). A fixed thing (a calendar commitment, a
        fixed-time item) is a hard conflict: reported, never overwritten, unless the new item really happens during
        it (alongside=true). replace_overlaps, when the user said so, trims the flexible planned items at its edges
        and removes the ones it covers; one that runs around it is never split (10-27: a one-hour item was split into
        two half-hours at 8:00), it stays and shares the time.
        """
        hard = self._conflicts(span)
        from thirties_core.traits import overlap_refusal  # an exclusive item takes up its time
        refused = None if span.is_envelope else overlap_refusal(self, span, alongside)
        # --- on-site work today: nothing else goes inside it (on_site.py) ---
        if not refused and not span.is_envelope:
            from thirties_core.on_site import refusal as on_site_refusal
            refused = on_site_refusal(self, span, alongside)
        # --- end on-site work ---
        if refused:
            raise ToolError(refused)
        if span.is_envelope:
            if not hard:
                return []
            if not replace_overlaps:
                raise ToolError(f"{span.title} at {format_clock(span.start_dt)} – {format_clock(span.end_dt)} would "
                                "overlap " + "; ".join(f"{self.describe(s)} [id {s.id}]" for s in hard)
                                + ". Change that one instead, or retry with replace_overlaps=true.")
            return [self._carve(s, span.start_dt, span.end_dt) for s in hard]
        if hard and not alongside:
            calendar = any(s.source == "calendar" or s.is_firm for s in hard)
            raise ToolError(
                f"{span.title} at {format_clock(span.start_dt)} – {format_clock(span.end_dt)} would overlap "
                + "; ".join(self.describe(s) for s in hard)
                + (", which is a fixed calendar commitment." if calendar else ", which is fixed (it keeps its time).")
                + " Pick another time, or pass alongside=true (to this same call) if it really happens during it.")
        sharing = self._sharing(span)
        if not replace_overlaps:
            from thirties_core.sharing import needs_a_word, said_together
            from thirties_core import clear_of
            ask = not alongside and not said_together(self.user_message)
            rules = self._sharing_rules()
            return [f"alongside {self.describe(s)} [id {s.id}], both kept"
                    + (" (a routine: it keeps its time)" if self._is_fixed(s) else
                       # --- given its time this turn, and from when it is clear of it (clear_of.py) ---
                       clear_of.tail(self, span, s, f"; if they can't happen together, push_later=true moves "
                                     f"{s.title} and what follows (ask the user if it isn't clear)")
                       # --- end clear of it ---
                       if ask and needs_a_word(span, s, rules) else "")
                    for s in sharing]
        if self.user_message is not None and not REPLACE_WORDS_RE.search(self.user_message):
            raise ToolError("Items can share time, so nothing needs replacing: add it without replace_overlaps and "
                            "the other items keep their times. Replace only when the user says so ('instead').")
        notes = []
        for s in sharing:
            if s.status != SpanStatus.PLANNED:
                notes.append(f"{s.title} already happened, kept")
            elif self._is_fixed(s):  # a routine keeps its time: never trimmed or removed by what's put across it
                notes.append(f"{self.describe(s)} keeps its time, so it stays alongside")
            elif s.start_dt < span.start_dt and span.end_dt < s.end_dt:
                notes.append(f"{self.describe(s)} runs around it and stays (an item is never split)")
            elif self._cut_short(s, span):  # its usual length holds unless the user said otherwise
                notes.append(f"{self.describe(s)} keeps its usual length, so it stays alongside")
            else:
                notes.append(self._carve(s, span.start_dt, span.end_dt))
        # --- what the new item replaced leaves today's list too (off_today.py) ---
        kept_ids = {s.id for s in self.day_plan.spans}
        replaced = [s for s in sharing if s.id not in kept_ids]
        if replaced:
            from thirties_core.off_today import after_clear
            also = after_clear(self, replaced).strip()
            if also:
                notes.append(also)
        # --- end today's list ---
        return notes

    def _cut_short(self, span: EventSpan, by: EventSpan) -> bool:
        """Carving ``by`` out of ``span`` would leave it shorter than its usual length, and the user didn't ask."""
        overlap = min(span.end_dt, by.end_dt) - max(span.start_dt, by.start_dt)
        try:
            self._lasting_ok(span, span.start_dt, span.end_dt - overlap)
        except ToolError:
            return True
        return False

    def _movable(self, span: EventSpan) -> bool:
        return not span.is_envelope and span.source != "calendar" and not span.tentative

    def _push_following(self, anchor: EventSpan, said: bool = False) -> List[str]:
        """Slide planned activities that collide with ``anchor`` (and each other) later, keeping order."""
        cursor = anchor.end_dt
        moved: List[Tuple[EventSpan, timedelta]] = []
        now = self._now()
        followers = sorted((s for s in self.day_plan.active_spans()
                            if s.id != anchor.id and self._movable(s) and not self._is_fixed(s)
                            and s.end_dt > anchor.start_dt
                            and s.start_dt >= anchor.start_dt - timedelta(minutes=1)
                            and s.status == SpanStatus.PLANNED and not s.covers(now)),
                           key=lambda s: s.start_dt)  # what's done, or happening right now, stays where it is
        for span in followers:
            if span.start_dt >= cursor:
                break
            target, _ = self._snap(cursor, cursor + (span.end_dt - span.start_dt))
            delta = target - span.start_dt
            moved.append((span, delta))
            cursor = span.end_dt + delta
        # --- what slides along is only what the user's words cover (move_scope.py) ---
        from thirties_core.move_scope import push_refused, push_unnamed
        unnamed: List[str] = []
        if not said and self.is_current(self.day_plan):  # today: a slide can be undone, so it goes ahead and is said
            unnamed = push_unnamed(self, anchor, [s for s, _ in moved])
        why = None if said or unnamed or self.is_current(self.day_plan) else push_refused(
            self, anchor, [s for s, _ in moved])  # said: Python's own push (resize_now.py)
        if why:
            raise ToolError(why)
        # --- end what the words cover ---
        for span, delta in moved:
            new_start, new_end = span.start_dt + delta, span.end_dt + delta
            firm = [c for c in self.day_plan.spans_overlapping(new_start, new_end)
                    if c.id != span.id and not c.is_envelope and c.status == SpanStatus.PLANNED and self._blocks(c)]
            if firm:
                raise ToolError(f"Sliding {span.title} later would run into {firm[0].title} "
                                f"({format_clock(firm[0].start_dt)}), a fixed commitment.")
            sleep = [c for c in self.day_plan.spans_overlapping(new_start, new_end) if c.category == SpanCategory.SLEEP]
            if sleep:
                raise ToolError(f"Sliding {span.title} later would push it into bedtime "
                                f"({format_clock(sleep[0].start_dt)}).")
        notes = []
        for span, delta in moved:
            span.start_dt, span.end_dt = span.start_dt + delta, span.end_dt + delta
            self._persist(span)
            notes.append(f"{self.describe(span).replace(', ', ' now ', 1)}")
        if unnamed:
            notes.append(f"also moved {', '.join(unnamed)} later, which the user didn't name")
        return notes

    def _make_room(self, span: EventSpan) -> List[str]:
        """Move the flexible things planned in ``span``'s time to the first free stretch after it (in order, each
        keeping its length): what the user is doing now, or a gap they asked for, isn't shared. Fixed things, work,
        sleep, someone else's events and what's already marked stay; what can't fit before bedtime stays and is
        named."""
        now = self._now()
        bed = min((s.start_dt for s in self.day_plan.spans if s.category == SpanCategory.SLEEP
                   and s.start_dt > span.start_dt and s.status != SpanStatus.SKIPPED), default=self.day_plan.day_end)
        inside = sorted((s for s in self.day_plan.spans_overlapping(span.start_dt, span.end_dt)
                         if s.id != span.id and s.status == SpanStatus.PLANNED and self._movable(s)
                         and not s.shown_only and not self._is_fixed(s) and s.end_dt > now
                         and s.actual_start is None),  # one already under way is never moved off (change_scope.py)
                        key=lambda s: s.start_dt)
        notes = []
        for s in inside:
            # --- where the user put it, it stays: alongside, and said (user_placed.py) ---
            from thirties_core.user_placed import placed, stays_line
            if placed(self, s):
                notes.append(stays_line(self, s))
                continue
            # --- end where the user put it ---
            length = s.end_dt - s.start_dt
            spot = next((a for a, b in self.open_windows(after=max(span.end_dt, now))
                         if b - a >= length and a + length <= bed), None)
            # --- what it covers moves only nearby; further, it stays alongside (change_scope.py) ---
            from thirties_core.change_scope import MAKE_ROOM_REACH
            if spot is not None and spot - s.start_dt > MAKE_ROOM_REACH:
                notes.append(f"{self._title(s)} stays at {format_clock(s.start_dt)}, alongside: the next free time "
                             f"is {format_clock(spot)}; move it only if the user says so")
                continue
            # --- end only nearby ---
            if spot is None:
                notes.append(f"{self._title(s)} stays at {format_clock(s.start_dt)}: no free time left for it today")
                continue
            s.start_dt, s.end_dt = spot, spot + length
            if s.source == "routine":
                s.source = "user"
            self._persist(s)
            notes.append(f"moved {self._title(s)} to {format_clock(spot)}")
        if inside:
            self.day_plan.spans.sort(key=lambda s: s.start_dt)
        return notes

    def _if_doing_now(self, span: EventSpan, notes: List[str]) -> List[str]:
        """An item put in the current block that the user's words say they're doing now ("heading to the store
        now"), however it was put there: its start is recorded as now. Nothing that shares its time moves; a
        replan is the user's to ask for."""
        from thirties_core.started import only_started
        now = self._now()
        if (span.is_envelope or not self.is_current(self.day_plan) or not thirty_of(now) <= span.start_dt <= now
                + timedelta(minutes=5) or not only_started(self.user_message, span.title,
                                                          [s.title for s in self.day_plan.spans if s.id != span.id])):
            return notes
        span.actual_start = span.actual_start or now
        self._persist(span)
        return notes

    def doing_now(self, item: Any, until: Any = None, duration: Any = None, by_itself: Any = False, **_: Any) -> str:
        """What the user is doing now (started.py): the real start is recorded, and that is all. An item already on
        the plan keeps its place and nothing moves; a new one is added in the current block with nothing moved for
        it; the user asks for a replan if they want one. Never a done. Up before the day's plan begins, it's still
        recorded now, on today (day_edges.py). Rests are different: one they ask for claims its stretch
        of the day, and whatever sat there goes after it."""
        plan, now = self.day_plan, self._now()
        # --- up before the plan begins: recorded this morning, in its block (day_edges.py) ---
        from thirties_core.day_edges import before_the_plan
        early = before_the_plan(self)
        # --- end up before the plan begins ---
        if not early and not (self.is_current(plan) and plan.day_start <= now < plan.day_end):
            raise ToolError("doing_now is for what's happening now, today.")
        start = thirty_of(now)
        span = None
        try:
            found = self._find_span(item)
            if found.source == "calendar":  # already on the plan as it stands: nothing to add or move
                return (f"{self._title(found)} is a calendar event, already on the plan "
                        f"{format_clock(found.start_dt)} – {format_clock(found.end_dt)}; nothing added or moved.")
            if found.status == SpanStatus.PLANNED and not found.is_envelope:
                span = found
        except ToolError:
            span = None
            # --- given by its list line's id, a planned copy moves to now, never a second one (duplicates.py) ---
            from thirties_core.duplicates import planned_copy
            span = planned_copy(self, item)
            # --- end given by its list line's id ---
        if span is not None and (span.actual_start is not None or span.time_source in ("running", "auto_done")):
            # already under way: saying so again only notes it, and a refusal from that is the answer; nothing
            # moves and its start stays (in_progress.py), unless their words give another start
            from thirties_core.in_progress import still_doing
            from thirties_core.relative_times import begun_at
            said_start = begun_at(self, span.title)
            noted = still_doing(self, span.id, until=until, length=duration)
            if said_start is not None:
                span.actual_start = said_start
                self._persist(span)
            return noted
        if span is not None:  # on the plan, not begun: its start is recorded, its place and every other item stay
            from thirties_core.in_progress import start_now
            return start_now(self, span, until=until, length=duration, auto_done=False)
        if span is None and self.assistant is not None:
            self.assistant.refuse_routine_as_item(str(item))
        title = span.title if span is not None else self._words_for(str(item).strip())[0]
        if not title.strip():
            raise ToolError("Say what they're doing.")
        # --- begun a while ago, as said ("started 20 minutes ago", "since 2"): from then (relative_times.py) ---
        from thirties_core.relative_times import begun_at
        began = begun_at(self, title) or now
        start = thirty_of(began)
        # --- end begun a while ago ---
        if until not in (None, ""):
            end = self._end(until, now)
        elif duration not in (None, ""):
            end = max(began + timedelta(minutes=parse_duration_minutes(duration)), now + timedelta(minutes=5))
        elif span is not None:
            end = start + (span.end_dt - span.start_dt)
        else:
            from thirties_core.item_facts import for_new_item
            _, end, _ = for_new_item(self._lasting(), title, [], start, None, False, self.user_message,
                                     [s.title for s in plan.spans], plan.day_start)
            end = end or start + timedelta(minutes=30)
        end = max(end, start + timedelta(minutes=5))
        if span is None:
            task = self.assistant._exact_task(title) if self.assistant is not None else None
            task_id = task.id if task is not None and not task.id.startswith("media:") else None
            span = EventSpan(new_span_id(), title, start, end, SpanCategory.TASK if task_id else SpanCategory.ACTIVITY,
                             task_id=task_id)
            plan.spans.append(span)
            added = True
        else:
            span.start_dt, span.end_dt = start, end
            if span.source == "routine":
                span.source = "user"
            added = False
        span.actual_start = began
        plan.spans.sort(key=lambda s: s.start_dt)
        self._persist(span)
        from thirties_core.turn_guards import after_add
        after_add(self, span)
        from thirties_core.started import is_rest  # a rest they ask for takes its time: what was planned there moves
        gap = added and is_rest(title) and span.category not in (SpanCategory.WORK, SpanCategory.SLEEP) \
            and not _as_bool(by_itself)
        notes = self._make_room(span) if gap else []
        self._save_plan_after_change()
        if added and self.assistant is not None:
            listed = self.assistant.list_today(span)
            notes += [listed.strip("()")] if listed else []
        from thirties_core.under_way import RECORDED  # the minute is for the record, the block is shown
        said = (f"{self._title(span)} started at {format_clock(began)} ({RECORDED})" + ("" if _as_bool(by_itself)
                else f", on the plan {format_clock(start)} – {format_clock(end)}" + ("" if gap else "; nothing else moved")))
        if early:  # this morning, before the plan begins: on today's record, the plan's start unchanged
            said += f" (this morning, before today's plan begins at {format_clock(plan.day_start)}; on today's record)"
        return (f"{said}; not done yet." + (f" ({'; '.join(notes)})" if notes else "")
                + " Mark it done when they say it's finished.")

    def _save_plan_after_change(self) -> None:
        if self.day_plan.is_finalized:
            # A finalized plan that changes is no longer final.
            self.day_plan.is_finalized = False
            if self._state_db:
                meta = self._state_db.get_day_meta(self.day_plan.target_date)
                meta.is_finalized = False
                self._state_db.save_day_meta(meta)

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    def _words_for(self, title: Any, task_id: Optional[str] = None) -> Tuple[str, Optional[str]]:
        """A title given as an item's raw id becomes that item's words (11-06: an item went on the plan as
        31a1d3808b2c9b79; a rename to an id did the same): never a raw id as a title."""
        from thirties_core.titles import is_raw_id, resolve_raw
        if not is_raw_id(title):
            return str(title), task_id
        known = resolve_raw(self.scheduler.state_db if self.scheduler else None, str(title),
                            self.services.tasks if self.services is not None else [])
        if not known:
            raise ToolError(f"'{title}' is an item id Thirties doesn't know any more: use the item's words.")
        return known, task_id or str(title)

    def _planned_copies(self, plan: DayPlan, title: str, task_id: Optional[str] = None) -> List[EventSpan]:
        """What the day already has planned of this item: the same list item, or the same words, where one of the
        two is the other's short title (a long list line on the plan and its short title added again are one item;
        two long lines that share a headline are two)."""
        from thirties_core.titles import title_of

        def low(text: str) -> str:
            return str(text).strip().lower()

        def short(text: str) -> str:
            return low(title_of(text))
        linked = {task_id} if task_id else set()
        if self.assistant is not None and not task_id:  # the item given by id is the item, not a namesake
            same = self.assistant._exact_task(str(title))
            if same is not None:
                linked.add(same.id)
        given, given_short = low(title), short(title)
        return [s for s in plan.spans_in_view() if s.status == SpanStatus.PLANNED and not s.is_envelope
                and s.source != "calendar"
                and not (task_id and s.task_id and s.task_id not in linked)  # the same words on another list line
                and ((s.task_id and s.task_id in linked) or low(s.title) == given
                     or (given == given_short and short(s.title) == given)
                     or (low(s.title) == short(s.title) and low(s.title) == given_short))]

    def add_event(
        self,
        title: str,
        start: Any,
        end: Any = None,
        duration: Any = None,
        category: str = "activity",
        task_id: Optional[str] = None,
        replace_overlaps: Any = False,
        alongside: Any = False,
        push_later: Any = False,
        fixed: Any = None,
        again: Any = False,
        happened: Any = False,
        because: Any = None,
        **_: Any,
    ) -> str:
        if not str(title or "").strip():
            raise ToolError("The item needs a title.")
        title, task_id = self._words_for(str(title).strip(), task_id)
        if _as_bool(happened):
            return self._record_past(title, start, end, duration, category, task_id)
        if self.assistant is not None:
            self.assistant.refuse_routine_as_item(str(title))
        try:
            cat = SpanCategory((category or "activity").lower())
        except ValueError:
            raise ToolError(f"Unknown category '{category}'. Use activity, task, work or sleep.")
        if cat == SpanCategory.CALENDAR:
            raise ToolError("Calendar events come from the user's calendar and can't be added here.")
        # --- a new item needs the user's words for it (change_scope.py) ---
        if cat not in (SpanCategory.WORK, SpanCategory.SLEEP):
            from thirties_core.change_scope import add_refused
            why = add_refused(self, str(title), because)
            if why:
                raise ToolError(why)
        # --- end a new item needs the user's words ---
        if not task_id and self.assistant is not None and cat == SpanCategory.ACTIVITY:
            same = self.assistant._exact_task(str(title))  # worded exactly as a list item: it's that item
            task_id = same.id if same is not None and not same.id.startswith("media:") else None
        if task_id and cat == SpanCategory.ACTIVITY:
            cat = SpanCategory.TASK
        if not _as_bool(again) and cat not in (SpanCategory.WORK, SpanCategory.SLEEP):
            # Adding what's already planned that day makes a ghost copy that nags and rolls over (10-27 to 10-30:
            # one item five times, another listed twice): moving is update_event.
            same = self._planned_copies(self.day_plan, str(title), task_id)
            if not same and not task_id:  # the same item in other words, added by the model (change_scope.py)
                from thirties_core.change_scope import reworded_copies
                same = reworded_copies(self, str(title))
            # --- re-adding what's already planned merges into it, never a second copy (change_asks.py) ---
            if same:
                from thirties_core.change_asks import merge_readd
                merged = merge_readd(self, same, start, end, duration)
                if merged is not None:
                    return merged
            # --- end re-adding merges ---
            if same:
                raise ToolError(f"{self.describe(same[0])} is already planned [id {same[0].id}]. To move it, use "
                                "update_event with that id; to plan a second session as well, add it with again=true.")
        self._separate_things(str(title))
        start_dt = self._start(start)
        # --- an early-morning time never lands on tomorrow unsaid (day_edges.py) ---
        if not self.by_hand and cat not in (SpanCategory.WORK, SpanCategory.SLEEP):
            from thirties_core.day_edges import now_this_morning, refuse_early
            if now_this_morning(self, start_dt):  # what they're doing right now: recorded now, never refused
                return self.doing_now(str(title).strip(), until=end, duration=duration)
            why = refuse_early(self, str(title).strip(), start_dt)
            # --- a time still ahead this morning that the user gave goes there (stated_times.py) ---
            from thirties_core.stated_times import this_morning_ahead
            ahead = this_morning_ahead(self, str(title).strip(), start_dt) if why else None
            if ahead is not None:
                start_dt, why = ahead, None
            # --- end still ahead this morning ---
            if why:
                raise ToolError(why)
        # --- end early-morning time ---
        end_dt = None
        if end not in (None, ""):
            end_dt = self._end(end, start_dt)
        elif duration not in (None, ""):
            end_dt = start_dt + timedelta(minutes=parse_duration_minutes(duration))
        from thirties_core.item_facts import for_new_item  # its usual length and fixed time (R6)
        start_dt, end_dt, lasting = for_new_item(self._lasting(), str(title), self._lasting_aliases(task_id), start_dt,
                                                 end_dt, _as_bool(alongside), self.user_message,
                                                 [s.title for s in self.day_plan.spans], self.day_plan.day_start)
        if end_dt is None:
            raise ToolError("Give an end time or a duration.")

        from thirties_core.facts import gave_time, looks_fixed
        # fixed needs a real signal: the model or user saying so, a time kept every day, or an appointment-like
        # item whose time the user gave; the wording alone only suggests it ("pick up groceries" isn't fixed)
        is_fixed = (looks_fixed(str(title)) and gave_time(self.user_message, start_dt)) if fixed in (None, "") \
            else _as_bool(fixed)
        is_fixed = is_fixed or bool(self._state_db is not None and self._lasting().for_item(str(title)).fixed_at)
        from thirties_core.started import is_rest
        rest = is_rest(str(title)) and cat not in (SpanCategory.WORK, SpanCategory.SLEEP)
        is_fixed = is_fixed or rest  # a gap the user asked for keeps its time: nothing is placed in it
        if cat not in (SpanCategory.WORK, SpanCategory.SLEEP) and not is_fixed:
            start_dt, end_dt = self._keep_to_blocks(start_dt, end_dt)  # flexible: keeps to blocks; fixed: real time
        if not _as_bool(alongside) and not is_fixed:
            start_dt, end_dt = self._stack_short(start_dt, end_dt)
        kept = ""
        if not is_fixed and cat not in (SpanCategory.WORK, SpanCategory.SLEEP):
            start_dt, end_dt, kept = self._constraints_kept(str(title).strip(), None, start_dt, end_dt)
        # --- Thirties placing it: a time the user gave for it goes first (routine_times.py) ---
        said_at = None
        if cat not in (SpanCategory.WORK, SpanCategory.SLEEP):
            from thirties_core.routine_times import placing_at
            start_dt, end_dt, said = placing_at(self, str(title).strip(), start_dt, end_dt)
            said_at = start_dt if said else None
        # --- end a time the user gave ---
        span = EventSpan(new_span_id(), str(title).strip(), start_dt, end_dt, cat, task_id=task_id)
        if self._push_wanted(span, push_later, alongside) and not span.is_envelope and not _as_bool(alongside):
            self._push_asked()
            firm = [c for c in self.day_plan.spans_overlapping(start_dt, end_dt)
                    if not c.is_envelope and c.status == SpanStatus.PLANNED and self._blocks(c)]
            if firm:
                raise ToolError(f"{span.title} would overlap {self.describe(firm[0])}, which is fixed.")
            notes = self._push_following(span)
        else:
            notes = self._place(span, _as_bool(replace_overlaps), alongside=_as_bool(alongside))
        self.day_plan.spans.append(span)
        self.day_plan.spans.sort(key=lambda s: s.start_dt)
        # --- a time the user stated for it is kept, to be shown as said (given_times.py) ---
        from thirties_core.given_times import keep as keep_given
        keep_given(self, span, True, end not in (None, ""))
        if said_at is not None and span.start_dt == said_at:  # placed by Thirties at the user's time (routine_times.py)
            span.given_start = said_at
        # --- end a time the user stated ---
        self._persist(span)
        from thirties_core.turn_guards import after_add
        after_add(self, span)  # rest is never checked in on
        # --- a place given by another item is kept as that tie (relations.py) ---
        from thirties_core.relations import keep as keep_tie
        tie = keep_tie(self, span)
        notes = list(notes or []) + ([tie] if tie else [])
        # --- end tie ---
        if is_fixed and not span.is_envelope and self._state_db is not None:
            self._set_fixed(span, True)
        if rest and not _as_bool(alongside):  # what was planned in the gap moves out of it
            notes = [n for n in notes if not n.startswith("alongside ")] + self._make_room(span)
        elif not _as_bool(alongside):
            notes = self._if_doing_now(span, notes)
        self._save_plan_after_change()
        extra = f" ({'; '.join(lasting + notes)})" if lasting or notes else ""
        extra += kept
        # --- work added on an on-site day: what's inside it moves out (on_site.py) ---
        from thirties_core.on_site import after_work_change
        extra += after_work_change(self, span)
        # --- end on-site work ---
        weather = self.assistant.weather_warning(span) if self.assistant else None
        if weather:
            extra += f" Weather heads-up: {weather}."
        if self.assistant and self.is_current(self.day_plan):
            listed = self.assistant.list_today(span)
            extra += f" {listed}" if listed else ""
        elif self.assistant and self.day_plan.target_date > self.today():
            from thirties_core.day_lists import ahead_note
            extra += f" {ahead_note(self.assistant, self.day_plan)}"
        from thirties_core.day_edges import day_note
        return f"Added {self.describe(span)}{day_note(self, span)} [id {span.id}].{extra}"

    def _record_past(self, title: str, start: Any, end: Any, duration: Any, category: str,
                     task_id: Optional[str]) -> str:
        """Something that already happened, recorded after the fact: done, its actual times exactly as given (the
        user's own), nothing about it planned. Being done, it gets no check-ins, is never missed or rolled over,
        and counts in the statistics like anything else done."""
        start_dt = self._start(start)
        from thirties_core.day_edges import this_morning_meant  # done this morning, before the plan began
        earlier = this_morning_meant(self, start_dt)
        start_dt = earlier or start_dt
        if end not in (None, ""):
            end_dt = self._end(end, start_dt)
        elif duration not in (None, ""):
            end_dt = start_dt + timedelta(minutes=parse_duration_minutes(duration))
        else:
            raise ToolError("Give an end time or a duration.")
        if end_dt.timestamp() > self._now().timestamp():
            raise ToolError(f"{title} ends at {format_clock(end_dt)}, which hasn't come yet: plan it instead "
                            "(happened=true is only for something already over).")
        try:
            cat = SpanCategory((category or "activity").lower())
        except ValueError:
            raise ToolError(f"Unknown category '{category}'. Use activity or task.")
        if cat not in (SpanCategory.ACTIVITY, SpanCategory.TASK):
            raise ToolError("Only an activity or a task can be recorded after the fact.")
        # --- a record after the fact is a done like any other (past_records.py) ---
        from thirties_core.past_records import resolve, settle_lists
        task_id, task, status = resolve(self, title, task_id)
        # --- end a done like any other ---
        span = EventSpan(new_span_id(), title, start_dt, end_dt, SpanCategory.TASK if task_id else cat,
                         task_id=task_id, status=status)
        span.actual_start, span.actual_end, span.time_source = start_dt, end_dt, "reported"
        before_the_day = end_dt <= self.day_plan.day_start  # kept and counted, not in the plan's blocks
        from thirties_core.day_edges import is_this_mornings  # this morning's: on the day's record (day_edges.py)
        if not before_the_day or is_this_mornings(self.day_plan, span):
            self.day_plan.spans.append(span)
            self.day_plan.spans.sort(key=lambda s: s.start_dt)
        self._persist(span)
        lists = settle_lists(self, span, task)
        self._save_plan_after_change()
        how = "as done" if status == SpanStatus.DONE else "as partly done"
        if before_the_day and is_this_mornings(self.day_plan, span):
            return (f"Recorded {self.describe(span)} this morning [id {span.id}] {how} (it already happened, before "
                    f"today's plan begins; it's on today's record){lists}.")
        if before_the_day:
            return (f"Recorded {self.describe(span)} this morning [id {span.id}] {how} (it already happened; it "
                    f"was before today's plan begins, so it isn't shown on it){lists}.")
        return f"Recorded {self.describe(span)} [id {span.id}] {how} (it already happened){lists}."

    def update_event(
        self,
        event: Any,
        start: Any = None,
        end: Any = None,
        duration: Any = None,
        shift: Any = None,
        title: Optional[str] = None,
        replace_overlaps: Any = False,
        push_later: Any = False,
        to_day: Any = None,
        fixed: Any = None,
        alongside: Any = False,
        alone: Any = False,
        because: Any = None,
        **_: Any,
    ) -> str:
        span = self._find_span(event)
        self._envelope_ok(span)
        if fixed not in (None, ""):
            self._set_fixed(span, _as_bool(fixed))
        if span.source == "calendar":
            # --- a calendar event moved to another day: a copy there on the plan, never the calendar (calendar_move.py) ---
            if to_day not in (None, "") and shift in (None, "") and not title:
                from thirties_core.calendar_move import to_another_day
                moved_on = to_another_day(self, span, to_day, start, end, duration)
                if moved_on:
                    return moved_on
            # --- end another day ---
            # --- the user's own start or end for a calendar event, kept on the plan (calendar_times.py) ---
            from thirties_core.calendar_times import own_times
            old_end = span.end_dt
            kept = own_times(self, span, start, end, duration) if shift in (None, "") and not title else None
            if kept:
                # --- what's tied right after it moves along (relations.py) ---
                from thirties_core.relations import follow
                moved = follow(self, span, old_end)
                # --- end tied ---
                from thirties_core.move_scope import moved as note_moved  # what this turn moved (move_scope.py)
                note_moved(self, span)
                self._save_plan_after_change()
                return kept + (f" ({'; '.join(moved)})" if moved else "")
            # --- end the user's own times ---
            # --- the times it already has, as the user gave them: nothing to refuse (stated_times.py) ---
            from thirties_core.stated_times import calendar_already
            same = calendar_already(self, span, start, end) if shift in (None, "") and not title else None
            if same:
                return same
            # --- end the times it already has ---
            raise ToolError(f"{span.title} comes from the user's calendar, so its times change only to a start or "
                            "end the user gives for it (kept on their plan; the calendar itself isn't changed).")
        if title:
            title, _ = self._words_for(title, span.task_id)
            self._separate_things(str(title))
        # --- a calendar event's copy moved back to its own day: the calendar's occurrence returns (calendar_move.py) ---
        if to_day not in (None, "") and span.source_event_id and not title:
            from thirties_core.calendar_move import back_home
            home = back_home(self, span, to_day)
            if home:
                return home
        # --- end moved back ---
        if to_day not in (None, ""):
            if span.status == SpanStatus.PLANNED and span.end_dt > self._now():
                # judged on the day it goes to: that day's meal windows, not today's
                there = self.plan_for(to_day)
                gap = there.target_date - self.day_plan.target_date
                new_start = resolve_clock(str(start), there.day_start) if start not in (None, "") \
                    else span.start_dt + gap
                if end not in (None, ""):
                    new_end = resolve_clock(str(end), there.day_start, after=new_start)
                elif duration not in (None, ""):
                    new_end = new_start + timedelta(minutes=parse_duration_minutes(duration))
                else:
                    new_end = new_start + (span.end_dt - span.start_dt)
                self._lasting_ok(span, new_start, new_end, because, there.day_start)
            self._move_asked(span, because)  # a move needs the user's words for that item (change_scope.py)
            # --- tomorrow only on the user's word: otherwise a later day this week, by fit (not_today.py) ---
            from thirties_core.not_today import moved_day
            to_day = moved_day(self, span, to_day)
            # --- end tomorrow ---
            # --- due today: it leaves today only on a clear word, which the answer names (due_today.py) ---
            from thirties_core.due_today import move_check
            due = move_check(self, span.title, span.task_id, parse_day(to_day, self.today())) \
                if self.is_current(self.day_plan) and span.status == SpanStatus.PLANNED else ""
            # --- end due today ---
            out = self._move_to_day(span, to_day, start, end, duration, title, alongside=_as_bool(alongside)) + due
            from thirties_core.move_scope import moved as note_moved  # what this turn moved (move_scope.py)
            note_moved(self, span)
            return out
        before = self.describe(span)
        new_start, new_end = span.start_dt, span.end_dt
        was = (span.start_dt, span.end_dt)  # for a time the user stated, moved by a shift (given_times.py)
        from thirties_core import routine_parts  # the rest of a routine's part goes along (routine_parts.py)
        together = routine_parts.together_for(self, span, _as_bool(alone)) if not title else []

        if shift not in (None, ""):
            delta = timedelta(minutes=parse_shift_minutes(shift))
            # a step its part already took along this turn shifts from where it was before that, once
            # (routine_parts.shift_base): the same shift on each step, one call each, moves the part once
            base_start, base_end = routine_parts.shift_base(self, span)
            new_start, new_end = base_start + delta, base_end + delta
            if (new_start, new_end) == (span.start_dt, span.end_dt):
                return (f"{self.describe(span)}: already there, it went along with its part this turn "
                        "(nothing more to move).")
        else:
            if start not in (None, ""):
                new_start = self._start(start)
            if end not in (None, ""):
                new_end = self._end(end, new_start)
            elif duration not in (None, ""):
                new_end = new_start + timedelta(minutes=parse_duration_minutes(duration))
            elif start not in (None, "") and not span.is_envelope:
                new_end = new_start + (span.end_dt - span.start_dt)  # "move X to 5" moves it, keeping its length
        # --- not started, its planned block already begun: a new length counts from now (resize_now.py) ---
        from thirties_core import resize_now
        began_from = resize_now.new_start(self, span, start, end, shift, duration, title)
        if began_from is not None:
            new_start, new_end = began_from, began_from + timedelta(minutes=parse_duration_minutes(duration))
        # --- end not started ---
        if new_end <= new_start:
            raise ToolError(f"That would make {span.title} end ({format_clock(new_end)}) before it starts ({format_clock(new_start)}).")
        # --- an early-morning time never lands on tomorrow unsaid, and nothing leaves the day (day_edges.py) ---
        if not span.is_envelope and not self.by_hand and (new_start, new_end) != (span.start_dt, span.end_dt):
            from thirties_core import day_edges
            if (span.status == SpanStatus.PLANNED and not title and to_day in (None, "")
                    and day_edges.now_this_morning(self, new_start)):  # doing it right now: recorded now, not refused
                return self.doing_now(span.id, until=end, duration=duration)
            # --- a time still ahead this morning that the user gave goes there (stated_times.py) ---
            from thirties_core.stated_times import this_morning_ahead
            ahead = this_morning_ahead(self, span.title, new_start) if start not in (None, "") else None
            if ahead is not None:
                new_start, new_end = ahead, new_end - (new_start - ahead)
            # --- end still ahead this morning ---
            why = None if ahead is not None else (
                (day_edges.refuse_early(self, span.title, new_start) if start not in (None, "") else None)
                or day_edges.refuse_off_the_day(self, span.title, new_start, new_end))
            if why:
                raise ToolError(why)
        # --- end early-morning time ---
        if new_start == span.start_dt and new_end == span.end_dt and not title:
            # --- the time it has, given by the user: theirs now, shown as said (stated_times.py) ---
            from thirties_core.stated_times import already_there
            same = already_there(self, span, start not in (None, ""), end not in (None, ""))
            if same:
                return same
            # --- end the time it has ---
            raise ToolError("Nothing to change: give a new start, end, duration, shift or title.")
        self._lasting_ok(span, new_start, new_end, because)
        self._move_asked(span, because)  # a move needs the user's words for that item (change_scope.py)
        # --- an item under way keeps its start unless the user gives it another (user_placed.py) ---
        from thirties_core.user_placed import start_refused
        why = start_refused(self, span, new_start)
        if why:
            raise ToolError(why)
        from thirties_core.under_way import corrected, given_start, is_correction  # when it began (under_way.py)
        began_at = given_start(self, span, new_start) if start not in (None, "") else None
        if began_at is not None and is_correction(self, began_at) and shift in (None, "") and not title:
            out = corrected(self, span, began_at)  # the recorded start: in the block it began in, never a clock
            if end in (None, "") and duration in (None, ""):
                return out
            return out + " " + self.update_event(span.id, end=end, duration=duration)
        # --- end an item under way ---
        kept = ""
        if not span.is_envelope and not self._is_fixed(span) and (new_start, new_end) != (span.start_dt, span.end_dt):
            new_start, new_end, kept = self._constraints_kept(span.title, span.id, new_start, new_end)
        self._kept_note = kept

        # a shift of a real time (one off the half hours: Thirties only picks block times) keeps it real: 7:15 an
        # hour later is 8:15, not 8:30
        shifted_real = shift not in (None, "") and start in (None, "") and span.start_dt.minute not in (0, 30)
        if not span.is_envelope and not self._is_fixed(span) and new_start != span.start_dt and not shifted_real:
            new_start, new_end = self._keep_to_blocks(new_start, new_end)  # a new length alone keeps the start
        if start not in (None, "") and shift in (None, "") and not self._is_fixed(span):
            new_start, new_end = self._stack_short(new_start, new_end, ignore=span.id)
        moved = EventSpan(span.id, (title or span.title).strip(), new_start, new_end, span.category,
                          source=span.source, task_id=span.task_id, status=span.status, notes=span.notes)
        # --- from now: what follows is pushed back by Python unless the user said they share time (resize_now.py) ---
        from_now = began_from is not None and not _as_bool(alongside) and not resize_now.together(self)
        starts_before = {s.id: s.start_dt for s in self.day_plan.spans}
        if from_now:
            why = resize_now.refuse_fixed(self, span, new_start, new_end)
            if why:
                raise ToolError(why)
        # --- end from now ---
        if not span.is_envelope and (from_now or self._push_wanted(moved, push_later, alongside)):
            if not from_now:
                self._push_asked()
            notes = []
            span_backup = (span.start_dt, span.end_dt)
            span.title, span.start_dt, span.end_dt = moved.title, moved.start_dt, moved.end_dt
            try:
                notes = self._push_following(span, said=from_now)
            except ToolError:
                span.start_dt, span.end_dt = span_backup
                raise
        else:
            notes = self._place(moved, _as_bool(replace_overlaps), alongside=_as_bool(alongside))
        span.title, span.start_dt, span.end_dt = moved.title, moved.start_dt, moved.end_dt
        if began_from is not None and span.start_dt != was[0]:
            span.given_start = None  # a start the user stated was for the old block
        if span.source == "routine":
            span.source = "user"
        self.day_plan.spans.sort(key=lambda s: s.start_dt)
        # --- an item under way moved to later isn't under way any more (under_way.py) ---
        if began_at is not None:
            from thirties_core.under_way import restarted
            restarted(self, span, began_at)
        # --- end moved to later ---
        # --- a new time the user stated for it is kept, to be shown as said (given_times.py) ---
        from thirties_core.given_times import keep as keep_given
        keep_given(self, span, start not in (None, ""), end not in (None, ""),
                   was if shift not in (None, "") else None)
        # --- end a time the user stated ---
        self._persist(span)
        # --- moved where the user asked: theirs now, nothing Thirties does by itself moves it (user_placed.py) ---
        from thirties_core.user_placed import note as note_placed
        note_placed(self, span, "update_event")
        # --- end moved where the user asked ---
        from thirties_core.move_scope import moved as note_moved  # what this turn moved (move_scope.py)
        note_moved(self, span)
        # --- a place given by another item is kept as that tie; what's tied right after it moves along (relations.py) ---
        from thirties_core.relations import follow, keep as keep_tie
        notes = list(notes or []) + [n for n in [keep_tie(self, span)] if n] + follow(self, span, was[1])
        if not title and span.start_dt != was[0]:
            notes += routine_parts.after_move(self, span, together, was[0])
        from thirties_core.move_scope import unnamed_fact  # a move the words didn't cover is said, not refused
        notes += [n for n in [unnamed_fact(self, span)] if n]
        # --- end ties ---
        # --- stretched over its own copy, it's one item (duplicates.py) ---
        from thirties_core.duplicates import merge_covered
        notes = list(notes or []) + merge_covered(self, span)
        # --- end stretched over its own copy ---
        notes = self._if_doing_now(span, notes)
        self._save_plan_after_change()
        extra = f" ({'; '.join(notes)})" if notes else ""
        # --- new work hours on an on-site day: what's inside work moves out (on_site.py) ---
        from thirties_core.on_site import after_work_change
        moved_out = after_work_change(self, span)
        # --- end on-site work ---
        # --- one day's work hours, kept; said the same a week later, they're the usual week (work_pattern.py) ---
        from thirties_core.work_pattern import after_work_edit
        moved_out += after_work_edit(self, span)
        # --- end one day's work hours ---
        from thirties_core.day_edges import day_note
        # --- from now: said plainly what moved; else the fact when its block has begun (resize_now.py) ---
        if began_from is not None:
            pushed = [f"{self._title(s)} moved to {format_clock(s.start_dt)}" for s in self.day_plan.spans
                      if s.id != span.id and s.id in starts_before and s.start_dt != starts_before[s.id]]
            sharing = [self._title(s) for s in self._sharing(span)]
            extra += " " + resize_now.moved_line(self, span, was[0], pushed, sharing)
        else:
            known = resize_now.fact(self, span)
            extra += f" ({self._title(span)} is {known}.)" if known else ""
        # --- end from now ---
        # --- placed from an end that a call beside this one has just moved (resize_now.inside_resized) ---
        if span.start_dt != was[0]:
            inside = resize_now.inside_resized(self, span)
            extra += f" {inside}" if inside else ""
        if span.end_dt - span.start_dt != was[1] - was[0]:
            resize_now.note_resized(self, span, was[1])
        # --- end placed from a moved end ---
        return (f"Changed {before} → {self.describe(span)}{day_note(self, span)}.{extra}"
                f"{getattr(self, '_kept_note', '')}{moved_out}")

    def _move_to_day(self, span: EventSpan, to_day: Any, start: Any, end: Any, duration: Any, title: Any,
                     alongside: bool = False) -> str:
        source_plan = self.day_plan
        target_plan = self.plan_for(to_day)
        length = span.end_dt - span.start_dt
        if start not in (None, ""):
            new_start = resolve_clock(str(start), target_plan.day_start)
        else:  # its own clock time, as a time: never words that need AM or PM
            new_start = resolve_clock(span.start_dt.time(), target_plan.day_start)
        if end not in (None, ""):
            new_end = resolve_clock(str(end), target_plan.day_start, after=new_start)
        elif duration not in (None, ""):
            new_end = new_start + timedelta(minutes=parse_duration_minutes(duration))
        else:
            new_end = new_start + length
        moved = EventSpan(span.id, (title or span.title).strip(), new_start, new_end, span.category,
                          source="user", task_id=span.task_id, notes=span.notes)
        there = [s for s in self._planned_copies(target_plan, moved.title, span.task_id) if s.id != span.id]
        if there and not span.is_envelope:
            raise ToolError(f"{self.describe(there[0])} is already planned on "
                            f"{target_plan.target_date.strftime('%A, %B %d')} [id {there[0].id}]: move that one "
                            "(update_event with its id), or remove this one if it's the same thing.")
        self.day_plan = target_plan
        try:
            self._place(moved, False, alongside=alongside)
        finally:
            self.day_plan = source_plan
        before = self.describe(span)
        auto_skipped = False
        from thirties_core import put_offs  # the user's move to a later day is a put-off; the app's own never is
        counts = bool(span.task_id) and (self.assistant is None or self.assistant.put_off_counts(span))
        if (span.status == SpanStatus.PLANNED and span.end_dt <= self._now() and not span.is_envelope
                and span.source != "calendar" and target_plan.target_date > source_plan.target_date):
            # It's over and didn't happen: moving it on is a skip.
            span.status, auto_skipped = SpanStatus.SKIPPED, True
            self._persist(span)
        if span.status == SpanStatus.PLANNED or auto_skipped:  # a done or skipped record only stays as history
            put_offs.record_move(self, self._state_db, span, span.task_id, counts, target_plan.target_date)
        if span.status != SpanStatus.PLANNED:
            # Keep today's record (done/skipped) as history; plan a fresh copy on the new day.
            moved.id = new_span_id()
            target_plan.spans.append(moved)
            target_plan.spans.sort(key=lambda s: s.start_dt)
            self._persist(moved)
            if self.assistant and self.is_current(target_plan):
                self._list_today_on(target_plan, moved)
            from thirties_core.leave_today import after_move  # off today's list too (leave_today.py)
            off = after_move(self, moved, source_plan, target_plan)
            return (f"Planned {moved.title} again on {target_plan.target_date.strftime('%A, %B %d')}, "
                    f"{format_clock(new_start)} – {format_clock(new_end)} "
                    + ("(the earlier one is marked skipped)." if auto_skipped else "(today's record stays).") + off)
        source_plan.spans = [s for s in source_plan.spans if s.id != span.id]
        span.title, span.start_dt, span.end_dt, span.source = moved.title, new_start, new_end, "user"
        target_plan.spans.append(span)
        target_plan.spans.sort(key=lambda s: s.start_dt)
        self._persist(span)
        listed = ""
        if self.assistant and self.is_current(target_plan):
            listed = self._list_today_on(target_plan, span)
        from thirties_core.leave_today import after_move  # off today's list too (leave_today.py)
        listed = (listed + after_move(self, span, source_plan, target_plan)).strip()
        return f"Moved {before} to {target_plan.target_date.strftime('%A, %B %d')}, {format_clock(new_start)} – {format_clock(new_end)}." + (f" {listed}" if listed else "")

    def _list_today_on(self, plan: DayPlan, span: EventSpan) -> str:
        """The Today copy of an item moved onto ``plan`` from another day, written as that day's: while the tool still
        had the day it came from loaded, a list item moved from a later day went on that day's list instead, and
        never reached the Today note."""
        was = self.day_plan
        self.day_plan = plan
        try:
            return self.assistant.list_today(span)
        finally:
            self.day_plan = was

    def swap_events(self, first: Any, second: Any, **_: Any) -> str:
        a, b = self._find_span(first), self._find_span(second)
        if a.id == b.id:
            raise ToolError("Those are the same item.")
        for span in (a, b):
            if not self._movable(span):
                raise ToolError(f"{span.title} can't be moved here.")
        a, b = sorted((a, b), key=lambda s: s.start_dt)
        between = [s for s in self.day_plan.active_spans()
                   if self._movable(s) and s.id not in (a.id, b.id) and a.end_dt <= s.start_dt < b.start_dt]
        if not between and b.start_dt - a.end_dt <= timedelta(minutes=1):
            # Back to back: b goes first, a right after it, filling the same stretch.
            start = a.start_dt
            b_len, a_len = b.end_dt - b.start_dt, a.end_dt - a.start_dt
            b.start_dt, b.end_dt = start, start + b_len
            a.start_dt, a.end_dt = b.end_dt, b.end_dt + a_len
        else:
            a_len, b_len = a.end_dt - a.start_dt, b.end_dt - b.start_dt
            a_start, b_start = a.start_dt, b.start_dt
            a.start_dt, a.end_dt = b_start, b_start + a_len
            b.start_dt, b.end_dt = a_start, a_start + b_len
            for span in (a, b):
                clash = [s for s in self._conflicts(span) if s.id not in (a.id, b.id)]
                if clash:
                    a.start_dt, a.end_dt, b.start_dt, b.end_dt = a_start, a_start + a_len, b_start, b_start + b_len
                    raise ToolError(f"Swapping would make {span.title} overlap {clash[0].title}, which is fixed.")
        for span in (a, b):
            self._persist(span)
        self.day_plan.spans.sort(key=lambda s: s.start_dt)
        self._save_plan_after_change()
        first, second = (b, a) if b.start_dt < a.start_dt else (a, b)
        shared = [f"{span.title} now shares time with "
                  + ", ".join(o.title for o in self._sharing(span) if o.id not in (a.id, b.id))
                  for span in (first, second) if any(o.id not in (a.id, b.id) for o in self._sharing(span))]
        return f"Swapped: {self.describe(first)}; {self.describe(second)}." + (f" ({'; '.join(shared)})" if shared else "")

    def _constraints_kept(self, title: str, span_id: Optional[str], start: datetime,
                          end: datetime) -> Tuple[datetime, datetime, str]:
        """A placement kept to the windows and order the user stated (constraints.py): moved to the nearest time
        that keeps them, with a note; a time the user named that breaks one is refused, to ask them once."""
        from thirties_core import constraints
        try:
            return constraints.keep(self, title, span_id, start, end)
        except ValueError as e:
            raise ToolError(str(e))

    def _lasting_ok(self, span: EventSpan, new_start: datetime, new_end: datetime, because: Any = None,
                    day_start: Optional[datetime] = None) -> None:
        """What the user said holds every day for an item isn't undone behind their back (10-26 and 10-28: dinner cut
        to 30 minutes; 10-30: the fish food moved to 6): a fixed item moves, and an item is cut below its usual
        length, only when the user's message names it."""
        if span.is_envelope or span.source == "calendar":
            return
        from thirties_core.item_facts import change_refused
        why = change_refused(self._lasting(), span, self._lasting_aliases(span.task_id), new_start, new_end,
                             self.user_message, [s.title for s in self.day_plan.spans], self.day_plan.day_start)
        if why:
            raise ToolError(why)
        from thirties_core.meals import window as meal_window
        from thirties_core.item_facts import mentions
        w = meal_window(span.title, day_start or self.day_plan.day_start)
        if w is not None and new_end > w[1] and (new_end > span.end_dt or day_start is not None) \
                and self.user_message is not None \
                and not mentions(self.user_message, span.title, [s.title for s in self.day_plan.spans]):
            # the model quotes the user's words that ask for it, as for a new item (add_source.py)
            from thirties_core.add_source import found
            if found(self, because):
                return
            raise ToolError(f"{span.title}'s window ends at {format_clock(w[1])} (meals stay in their window), so it "
                            "doesn't go later unless the user says so. If they asked for this, pass their exact "
                            "words in because; otherwise fit the rest around it, or ask the user.")

    def _move_asked(self, span: EventSpan, because: Any = None) -> None:
        """A change to an item the user's message this turn doesn't refer to is refused, like a removal: the model
        moved items nobody named to make room (change_scope.py)."""
        from thirties_core.change_scope import move_refused
        why = move_refused(self, span, because)
        if why:
            raise ToolError(why)

    def _envelope_ok(self, span: EventSpan) -> None:
        """Work and sleep change only when the user talks about them (10-27: placing the morning routine moved Work
        to 10:30, and the user had to say when work starts)."""
        if span.is_envelope and self.user_message is not None and not ENVELOPE_WORDS_RE.search(self.user_message):
            raise ToolError(f"{span.title} only changes when the user talks about it; leave it as it is and fit the "
                            "rest around it (items can sit alongside work).")

    def remove_event(self, event: Any, today_list: Any = None, **_: Any) -> str:
        from thirties_core.off_today import list_choice
        list_choice(today_list)  # a choice that can't be had is said before anything changes
        # --- an item on today's list with no time comes off the list (off_today.py) ---
        try:
            span = self._find_span(event)
        except ToolError:
            from thirties_core.off_today import remove_listed
            listed = remove_listed(self, event, today_list)
            if listed is None:
                raise
            return listed
        # --- end on today's list with no time ---
        self._envelope_ok(span)
        if span.source == "calendar":
            if span.tentative:
                raise ToolError(f"{span.title} is an unconfirmed invite; use resolve_calendar_event with attend=false.")
            raise ToolError(f"{span.title} comes from the user's calendar. If they aren't going, decline it with "
                            f"resolve_calendar_event (attend=false); to delete it, they remove it from their calendar.")
        from thirties_core.item_facts import mentions
        from thirties_core.plan_log import outer_tool
        # --- the plan's own duplicate of an item comes off: covered by its copy, or said to be there twice ---
        from thirties_core.duplicates import extra_copy
        if not span.is_envelope and outer_tool() == "remove_event" and extra_copy(self, span):
            self._drop(span)
            self._save_plan_after_change()
            return f"Removed {self.describe(span)}; its other copy stays on the plan."
        # --- end the plan's own duplicate ---
        from thirties_core.change_asks import removal_asked  # this turn or just before (change_asks.py)
        if (not self.by_hand and not span.is_envelope and outer_tool() == "remove_event"
                and self.user_message is not None
                and not self.is_current(self.day_plan)  # today: the model's reading stands (off_today.py)
                and not removal_asked(self)
                and not mentions(self.user_message, self._title(span),
                                 [self._title(s) for s in self.day_plan.spans if s.id != span.id])):
            # 10-28: an item vanished from the plan that nobody asked to take off. Taking something off a later
            # day is the user's call: they say so, or name it. Today's plan and list can be put back, so which
            # items the user's words mean (a reply to a list just shown) is the model's reading there
            raise ToolError(f"The user's message doesn't name {self._title(span)}, so it stays on the plan. Remove "
                            "something only when the user asks for that item; ask them if it isn't clear.")
        self._drop(span)
        self._save_plan_after_change()
        # --- asked to take it off, it leaves today's list too (off_today.py) ---
        also = ""
        if outer_tool() == "remove_event":
            from thirties_core.off_today import after_removal
            also = after_removal(self, span, today_list)  # its line on today's list: the model's call
            from thirties_core.change_asks import removal_note  # read from a complaint about its place: noted
            also += removal_note(self, span)
        # --- end off today's list ---
        # --- no work that day, kept; said the same a week later, it's the usual week (work_pattern.py) ---
        from thirties_core.work_pattern import after_work_edit
        also += after_work_edit(self, span, removed=True)
        # --- end no work that day ---
        return f"Removed {self.describe(span)}.{also}"

    def clear_time(self, start: Any, end: Any, include_work: Any = False, include_sleep: Any = False,
                   today_list: Any = None, **_: Any) -> str:
        from thirties_core.off_today import list_choice
        list_choice(today_list)  # a choice that can't be had is said before anything changes
        start_dt = self._start(start)
        end_dt = self._end(end, start_dt)
        allowed = {SpanCategory.ACTIVITY, SpanCategory.TASK}
        if _as_bool(include_work):
            allowed.add(SpanCategory.WORK)
        if _as_bool(include_sleep):
            allowed.add(SpanCategory.SLEEP)
        targets = [s for s in self.day_plan.spans_overlapping(start_dt, end_dt)
                   if s.category in allowed and s.source != "calendar"]
        if not targets:
            return f"Nothing to clear between {format_clock(start_dt)} and {format_clock(end_dt)}."
        changes = [self._carve(s, start_dt, end_dt) for s in targets]
        self._save_plan_after_change()
        # --- what came off the plan leaves today's list too, as the model chose (off_today.py) ---
        also = ""
        from thirties_core.plan_log import outer_tool
        if outer_tool() == "clear_time":
            from thirties_core.off_today import after_clear
            kept_ids = {s.id for s in self.day_plan.spans}
            also = after_clear(self, [s for s in targets if s.id not in kept_ids and not s.is_envelope], today_list)
        # --- end off today's list ---
        return f"Cleared {format_clock(start_dt)} – {format_clock(end_dt)}: " + "; ".join(changes) + "." + also

    def open_windows(self, after: Optional[datetime] = None, before: Optional[datetime] = None) -> List[Tuple[datetime, datetime]]:
        """Free stretches within the canvas, in whole thirties (a thirty with anything in it isn't free),
        optionally bounded. With ``after`` (now), the current thirty counts if it's empty."""
        windows = self._open_minutes(thirty_of(after) if after else None, before)
        out = []
        for start, end in windows:
            start, end = thirty_ceil(start), thirty_of(end)
            if end - start >= timedelta(minutes=30):
                out.append((start, end))
        return out

    def _open_minutes(self, after: Optional[datetime] = None, before: Optional[datetime] = None) -> List[Tuple[datetime, datetime]]:
        lo = max(self.day_plan.day_start, after) if after else self.day_plan.day_start
        hi = min(self.day_plan.day_end, before) if before else self.day_plan.day_end
        if lo >= hi:
            return []
        busy = _merge_intervals([(max(s.start_dt, lo), min(s.end_dt, hi))
                                 for s in self.day_plan.as_happened().spans_overlapping(lo, hi)
                                 if s.status != SpanStatus.SKIPPED])
        windows, cursor = [], lo
        for b_start, b_end in busy:
            if b_start > cursor:
                windows.append((cursor, b_start))
            cursor = max(cursor, b_end)
        if cursor < hi:
            windows.append((cursor, hi))
        return windows

    def _daylight_minutes(self, start: datetime, end: datetime) -> int:
        lo, hi = max(start, self.day_plan.sunrise), min(end, self.day_plan.sunset)
        return max(0, int((hi - lo).total_seconds() // 60))

    def describe_window(self, start: datetime, end: datetime) -> str:
        total = int((end - start).total_seconds() // 60)
        daylight = self._daylight_minutes(start, end)
        light = "daylight" if daylight == total else ("dark" if daylight == 0 else f"{format_duration(daylight)} of it daylight")
        return f"{format_clock(start)} – {format_clock(end)} ({format_duration(total)}, {light})"

    def find_open_time(self, duration: Any = None, after: Any = None, before: Any = None, daylight: Any = None, **_: Any) -> str:
        lo = self._start(after) if after not in (None, "") else None
        hi = self._end(before, lo or self.day_plan.day_start) if before not in (None, "") else None
        windows = self.open_windows(lo, hi)
        if daylight not in (None, ""):
            want_light = _as_bool(daylight)
            sunrise, sunset = self.day_plan.sunrise, self.day_plan.sunset
            clipped = []
            for w_start, w_end in windows:
                if want_light:
                    s, e = max(w_start, sunrise), min(w_end, sunset)
                    if s < e:
                        clipped.append((s, e))
                else:
                    for s, e in ((w_start, min(w_end, sunrise)), (max(w_start, sunset), w_end)):
                        if s < e:
                            clipped.append((s, e))
            windows = clipped
        need = parse_duration_minutes(duration) if duration not in (None, "") else 1
        fits = [(s, e) for s, e in windows if (e - s).total_seconds() // 60 >= need]
        if not fits:
            return "No free stretch matches that."
        return "Free: " + "; ".join(self.describe_window(s, e) for s, e in fits) + "."

    def slot_options(self, duration: Any = None, after: Any = None, before: Any = None, daylight: Any = None,
                     later: Any = False, **_: Any) -> str:
        """Where something new could go (B8): Python lists the slots and what's around them; the model picks."""
        from thirties_core.placement import slot_options_text
        minutes = parse_duration_minutes(duration) if duration not in (None, "") else 30
        now = self._now()
        live = self.day_plan.day_start <= now < self.day_plan.day_end
        return slot_options_text(
            self, self.day_plan, minutes, now if live else None,
            after=self._start(after) if after not in (None, "") else None,
            before=self._end(before, self.day_plan.day_start) if before not in (None, "") else None,
            daylight=_as_bool(daylight) if daylight not in (None, "") else None, later=_as_bool(later))

    def set_sharing(self, first: Any = "", second: Any = "", together: Any = True, **_: Any) -> str:
        """A lasting answer to "alongside, or push it back?" for two kinds of items."""
        rules = self._sharing_rules()
        if rules is None:
            raise ToolError("Preferences can't be saved here.")
        try:
            pair = rules.set(str(first), str(second), _as_bool(together))
        except ValueError as e:
            raise ToolError(str(e))
        return f"Noted: {pair} " + ("can share time." if _as_bool(together) else "can't share time; one moves.")

    def push_back(self, by: Any = None, since: Any = None, **_: Any) -> str:
        """"Push everything back two hours" (S4): the rest of the day moves, past unmarked items included."""
        from thirties_core.placement import push_back
        if by in (None, ""):
            raise ToolError("Say how much later, e.g. '2 hours' (or use redraw to lay the rest of today out again).")
        minutes = parse_shift_minutes(by) if str(by).strip()[:1] in "+-" else parse_duration_minutes(by)
        if minutes <= 0:
            raise ToolError("push_back moves things later; to move one item earlier, use update_event.")
        return push_back(self, minutes, self._start(since) if since not in (None, "") else None)

    # --- facts and redrawing ---

    def _facts(self):
        from thirties_core.facts import SpanFacts
        if self._state_db is None:
            raise ToolError("Facts about items can't be saved here.")
        return SpanFacts(self._state_db)

    def set_item_facts(self, event: Any, after: Any = None, not_before: Any = None, daylight: Any = None,
                       stays_put: Any = None, every_day: Any = None, length: Any = None, at: Any = None,
                       goes_with: Any = None, kind: Any = None, before: Any = None, done_by: Any = None,
                       repeats: Any = None, season: Any = None, effort: Any = None, effort_is_estimate: Any = None,
                       lead: Any = None, **_: Any) -> str:
        if _as_bool(every_day) or any(v not in (None, "", []) for v in (length, at, goes_with, kind, repeats, season,
                                                                         effort, lead)):
            from thirties_core.item_facts import record_lasting  # by name, every day (R6)
            return record_lasting(self, event, after=after, not_before=not_before, daylight=daylight,
                                  stays_put=stays_put, length=length, at=at, goes_with=goes_with, kind=kind,
                                  repeats=repeats, season=season, effort=effort,
                                  effort_is_estimate=effort_is_estimate, lead=lead)
        def names(value: Any) -> List[str]:
            return value if isinstance(value, list) else [a for a in re.split(r"\s*(?:,|;| and )\s*", str(value)) if a]
        try:
            span = self._find_span(event)
        except ToolError:  # not on the plan yet: kept by its name for the day, applied when it's placed
            if self._state_db is None or not any(v not in (None, "", []) for v in (after, before, not_before, done_by)):
                raise
            from thirties_core import constraints
            rec = constraints.record(self._state_db, self.day_plan.target_date, str(event).strip(),
                                     before=names(before) if before not in (None, "", []) else [],
                                     after=names(after) if after not in (None, "", []) else [],
                                     not_before=self._start(not_before).strftime("%H:%M") if not_before else "",
                                     done_by=self._start(done_by).strftime("%H:%M") if done_by else "")
            said = ([f"after {', '.join(rec['after'])}"] if rec.get("after") else []) + \
                ([f"before {', '.join(rec['before'])}"] if rec.get("before") else []) + \
                ([f"not before {rec['not_before']}"] if rec.get("not_before") else []) + \
                ([f"done by {rec['done_by']}"] if rec.get("done_by") else [])
            return f"Noted for {rec['title']} today (it isn't planned yet; kept when it is): " + ", ".join(said) + "."
        store = self._facts()
        facts = store.get(span.id)
        if before not in (None, "", []):
            ids = [self._find_span(r).id for r in names(before)]
            if span.id in ids:
                raise ToolError("An item can't come before itself.")
            facts.before = sorted(set(facts.before) | set(ids))
        if done_by not in (None, ""):
            facts.done_by = self._start(done_by)
        if after not in (None, "", []):
            refs = after if isinstance(after, list) else [a for a in re.split(r"\s*(?:,|;| and )\s*", str(after)) if a]
            ids = [self._find_span(r).id for r in refs]
            if span.id in ids:
                raise ToolError("An item can't come after itself.")
            facts.after = sorted(set(facts.after) | set(ids))
        if not_before not in (None, ""):
            facts.not_before = self._start(not_before)
        if daylight not in (None, ""):
            facts.daylight = _as_bool(daylight)
        if stays_put not in (None, ""):
            facts.anchored = _as_bool(stays_put)
        store.set(span.id, facts)
        titles = {s.id: s.title for s in self.day_plan.spans}
        return f"Noted for {span.title}: " + (", ".join(facts.describe(titles)) or "nothing special") + "."

    def _behind(self, now: datetime) -> List[EventSpan]:
        """Planned items whose time has passed with nothing reported (not assumed done)."""
        return [s for s in self.day_plan.active_spans() if s.category in (SpanCategory.ACTIVITY, SpanCategory.TASK)
                and s.status == SpanStatus.PLANNED and not s.tentative and s.end_dt.timestamp() <= now.timestamp()]

    def redraw(self, **_: Any) -> str:
        import json
        plan = self.day_plan
        now = self._now()
        if not (plan.day_start.timestamp() <= now.timestamp() < plan.day_end.timestamp()):
            raise ToolError("Redrawing works on today, from now; for another day, move items directly.")
        from thirties_core.item_facts import redraw_facts
        start_from = thirty_ceil(now)
        facts = redraw_facts(plan.spans, self._facts(), self._lasting(), plan.day_start)  # today's and every day's
        movable = sorted((s for s in plan.active_spans() if self._movable(s) and s.status == SpanStatus.PLANNED
                          and s.category in (SpanCategory.ACTIVITY, SpanCategory.TASK) and not facts[s.id].anchored
                          and (s.start_dt >= start_from or s.end_dt <= now)), key=lambda s: s.start_dt)
        movable = self._in_fact_order(movable, facts)
        if self.assistant is not None:  # a project's pieces back to back, unrelated items before or after
            from thirties_core.project_pieces import group_in_order, project_notes, project_of
            notes = project_notes(self._state_db)
            if notes:
                movable = group_in_order(movable, lambda s: project_of(self.assistant, s, notes))
        # meals first, each at the earliest room inside its window (meals.py); the rest flows around them
        from thirties_core.meals import late_line, window as meal_window
        windows = {s.id: w for s in movable if not facts[s.id].after
                   for w in [meal_window(s.title, plan.day_start)] if w is not None and w[1] > start_from}
        movable = [s for s in movable if s.id in windows] + [s for s in movable if s.id not in windows]
        late: List[str] = []
        ids = {s.id for s in movable}
        original = {s.id: (s.start_dt, s.end_dt) for s in movable}
        blockers = [s for s in plan.active_spans() if s.id not in ids and not s.tentative and s.end_dt > start_from
                    and s.status == SpanStatus.PLANNED]
        from thirties_core.breathing import Pace, gap_spans  # breathing room
        blockers += gap_spans(plan, start_from)
        pace = Pace()
        ends: Dict[str, datetime] = {s.id: s.end_dt for s in plan.spans if s.id not in ids}
        placed: Dict[str, Tuple[datetime, datetime]] = {}
        no_room: List[EventSpan] = []
        cursor = start_from
        for span in movable:
            length = span.end_dt - span.start_dt
            f = facts[span.id]
            partner = next((p for p in movable if p.id in placed and p.id != span.id and length >= timedelta(minutes=30)
                            and original[p.id][0] < span.end_dt and span.start_dt < original[p.id][1]
                            and original[p.id][1] - original[p.id][0] >= timedelta(minutes=30)), None)
            if partner is not None:  # it happens alongside something (an audiobook during dinner): it moves with it
                t = placed[partner.id][0] + (span.start_dt - original[partner.id][0])
                placed[span.id] = (t, t + length)
                ends[span.id] = t + length
                continue
            meal = windows.get(span.id)
            if meal is not None:  # from the window's opening (or now), never from where the rest has got to
                earliest = max([start_from, meal[0]] + ([f.not_before] if f.not_before else []))
            else:
                earliest = max([cursor] + ([span.start_dt] if span.start_dt >= start_from else [])
                               + ([f.not_before] if f.not_before else [])
                               + [ends[a] for a in f.after if a in ends])
            if f.daylight:
                earliest = max(earliest, plan.sunrise)
            t = earliest
            for _ in range(200):
                t, end = self._snap(t, t + length)
                hit = [b for b in blockers if b.start_dt < end and t < b.end_dt]
                hit += [s for s in movable if s.id in placed and placed[s.id][0] < end and t < placed[s.id][1]
                        and (length >= timedelta(minutes=30) or placed[s.id][1] - placed[s.id][0] >= timedelta(minutes=30))]
                if not hit:
                    break
                t = max(b.end_dt if b.id not in placed else placed[b.id][1] for b in hit)
            fits = end <= plan.day_end and not (f.daylight and end > plan.sunset) and not any(
                b.start_dt < end and t < b.end_dt for b in blockers if b.category == SpanCategory.SLEEP)
            if not fits:
                no_room.append(span)
                ends[span.id] = span.end_dt
                continue
            placed[span.id] = (t, end)
            ends[span.id] = end
            if meal is not None:
                if end > meal[1]:  # the window was full: it gives way, and the reply says so
                    late.append(late_line(span.title, meal[1], "no free stretch for it"))
                continue  # a meal doesn't move the rest along: they flow around it
            cursor = pace.next(t, end)
        if self._state_db is not None:
            self._state_db.set_sync_meta(f"redraw_undo:{plan.target_date.isoformat()}", json.dumps(
                {"moved": {s.id: [s.start_dt.isoformat(), s.end_dt.isoformat()] for s in movable if s.id in placed},
                 "removed": [s.to_dict() for s in no_room]}))
        behind = {s.id for s in self._behind(now)}
        for span in movable:
            if span.id in placed:
                span.start_dt, span.end_dt = placed[span.id]
                self._persist(span)
        # --- due today: no room keeps it on today's plan where it was, never off today; overdue too (due_today.py) ---
        from thirties_core.due_today import deadline_words, held_due
        held = {s.id: held_due(self, s.title, s.task_id) for s in no_room}
        due_kept = [s for s in no_room if held[s.id] is not None]
        no_room = [s for s in no_room if s not in due_kept]
        # --- end due today ---
        waiting = self._wait_for_tomorrow(no_room)  # off today's plan, never lost: they wait in the open pool
        for span in no_room:  # it can't stay where it was: something else may be there now
            self._drop(span)
        # --- what waits for another day leaves today's list too (off_today.py) ---
        if no_room:
            from thirties_core.off_today import after_no_room
            after_no_room(self, no_room)
        # --- end today's list ---
        plan.spans.sort(key=lambda s: s.start_dt)
        self._save_plan_after_change()
        from thirties_core.clock import agenda_lines  # things moved together still read as one entry (A + B)
        lines = agenda_lines([(s.start_dt, s.end_dt, s.title, "") for s in movable if s.id in placed])
        out = ["Redrew the rest of today:" if lines else "Nothing to redraw: nothing flexible is left today."] + lines
        if no_room:
            out.append("Doesn't fit before bedtime, so it's off today's plan: " + ", ".join(s.title for s in no_room)
                       + (f". It waits for {waiting} (Before today), where it can be moved or dropped."
                          if waiting and len(no_room) == 1 else
                          f". They wait for {waiting} (Before today), where each can be moved or dropped."
                          if waiting else ". It goes on another day, where there's room."))
        out += [f"{s.title} doesn't fit before bedtime, but it's {deadline_words(held[s.id], self.today())}, so it "
                f"stays on today's plan at {format_clock(s.start_dt)}." for s in due_kept]
        unreported = [s.title for s in movable if s.id in behind and s.id in placed]
        if unreported:
            out.append("Not reported, so kept as still to do: " + ", ".join(unreported) + ".")
        out += late
        return "\n".join(out)

    def _wait_for_tomorrow(self, spans: List[EventSpan]) -> str:
        """Items a redraw couldn't fit, put in the open pool for a later day (carry.py), so nothing it takes off the
        plan is lost: the day the user named, else a later day this week by fit, never tomorrow by itself
        (not_today.py). When they wait, as the answer says it; "" without the app's storage."""
        if self._state_db is None or not spans:
            return ""
        from thirties_core.carry import TODAY, OpenPool
        from thirties_core.not_today import when_words, where_to
        day = self.day_plan.target_date
        recs, days = [], set()
        for s in spans:
            later, named = where_to(self, s.title, int((s.end_dt - s.start_dt).total_seconds() // 60), day)
            days.add((later, named))
            recs.append({"title": s.title, "task_id": s.task_id or "", "horizon": TODAY,
                         "when": later.strftime("%A"), "start": later.isoformat(), "end": later.isoformat(),
                         "why": "didn't fit when the day was redrawn"})
        OpenPool(self._state_db).add(recs, day)
        if len(days) == 1:
            later, named = days.pop()
            return when_words(self, later, named)
        return "later days this week"

    @staticmethod
    def _in_fact_order(spans: List[EventSpan], facts) -> List[EventSpan]:
        """Planned order, except that an item comes after whatever it has to come after (and right after what it
        goes with)."""
        from thirties_core.item_facts import fact_order
        return fact_order(spans, facts)

    def undo_redraw(self, **_: Any) -> str:
        import json
        raw = self._state_db.get_sync_meta(f"redraw_undo:{self.day_plan.target_date.isoformat()}") if self._state_db else None
        if not raw:
            raise ToolError("There's no redraw to undo today.")
        before = json.loads(raw)
        restored = []
        for span in self.day_plan.spans:
            if span.id in before["moved"]:
                span.start_dt, span.end_dt = (datetime.fromisoformat(x) for x in before["moved"][span.id])
                self._persist(span)
                restored.append(span.title)
        back_on = []
        for data in before["removed"]:
            if not any(s.id == data["id"] for s in self.day_plan.spans):
                span = EventSpan.from_dict(data)
                span.exact_time = self._facts().get(span.id).exact_time
                self.day_plan.spans.append(span)
                self._persist(span)
                restored.append(span.title)
                back_on.append(span.title)
        if back_on and self._state_db is not None:  # back on today's plan: no longer waiting for a later day
            from thirties_core.carry import OpenPool
            OpenPool(self._state_db).drop(back_on)
        self.day_plan.spans.sort(key=lambda s: s.start_dt)
        self._state_db.set_sync_meta(f"redraw_undo:{self.day_plan.target_date.isoformat()}", "")
        return "Put back as it was before the redraw: " + (", ".join(restored) or "nothing to restore") + "."

    def list_schedule(self, exact: Any = False, **_: Any) -> str:
        return self.schedule_text(exact=_as_bool(exact))

    def _flags(self, s: EventSpan, upcoming_from: Optional[datetime]) -> List[str]:
        flags = [s.category.value]
        if s.tentative:
            flags.append("UNCONFIRMED invite")
        elif s.is_firm:
            flags.append("fixed calendar commitment")
        if s.shared and s.whose:  # others_events.py: the user's, and someone else's too
            flags.append(f"shared, also on {s.whose}")
        if s.status.value != "planned":
            flags.append(s.status.value)
        elif s.time_source in ("running", "auto_done"):  # in progress, not done (in_progress.py)
            flags.append("in progress" + (", done by itself at " + format_clock(s.expected_end or s.end_dt)
                                          if s.time_source == "auto_done" else ""))
        from thirties_core.under_way import recorded  # under way: when it began, for the record (under_way.py)
        if recorded(s):
            flags.append(f"under way, {recorded(s)}")
        from thirties_core.day_times import recorded_work  # Work keeps its planned times: the real ones are said here
        if recorded_work(s):
            flags.append(f"really {recorded_work(s)}")
        if upcoming_from and s.as_happened().end_dt <= upcoming_from:
            flags.append("already over")
        # --- planned from a block that has begun, and nothing says it started (resize_now.py) ---
        from thirties_core.resize_now import fact as not_started_fact
        known = not_started_fact(self, s)
        if known:
            flags.append(known)
        # --- end planned from a block that has begun ---
        return flags

    def schedule_text(self, upcoming_from: Optional[datetime] = None, exact: bool = False) -> str:
        """The day's spans and free time as plain text, shared by tools and prompts. Items that share time (overlap,
        nest or coincide) are one entry joined with +, so they're told as one ("Garden app dev + Recipe app dev")."""
        plan = self.day_plan
        lines = []
        shown_blocks = set()
        # someone else's events (show-only calendars) are for the Agenda only: the assistant never brings them up (O1)
        in_view = [s for s in plan.spans_in_view() if not s.shown_only]
        # what's marked already (done, skipped) is a line of its own, never a row of what's planned: rows that mixed
        # them read as still to do (two short items, one of them done, shown as one row of the schedule)
        marked = [s for s in in_view if not s.is_envelope and s.status != SpanStatus.PLANNED]
        in_view = [s for s in in_view if s.is_envelope or s.status == SpanStatus.PLANNED]
        clusters: List[List[EventSpan]] = []
        for s in (x for x in in_view if not x.is_envelope):
            if clusters and s.start_dt < max(x.end_dt for x in clusters[-1]):
                clusters[-1].append(s)
            else:
                clusters.append([s])
        shared = {s.id: c for c in clusters if len(c) > 1 for s in c}

        def when(start: datetime, end: datetime) -> str:
            start, end = (start, end) if exact else (thirty_of(start), thirty_ceil(end))
            return f"{format_clock(start)} – {format_clock(end)}"

        def item_when(x: EventSpan) -> str:  # marked to show its clock time: never by its block
            return f"{format_clock(x.start_dt)} – {format_clock(x.end_dt)}" if x.exact_time else when(x.start_dt, x.end_dt)
        from thirties_core.under_way import real_start

        for s in in_view:
            if s.id in shared:
                group = shared[s.id]
                if group[0].id != s.id:
                    continue
                lo, hi = min(x.start_dt for x in group), max(x.end_dt for x in group)
                lines.append(f"- {when(lo, hi)}: " + " + ".join(
                    f"{self._title(x)}" + ("" if (x.start_dt, x.end_dt) == (lo, hi) and not x.exact_time else f" ({item_when(x)})")
                    + f" [{', '.join(self._flags(x, upcoming_from))}] id={x.id}" for x in group)
                    + " (sharing this time: one entry)")
                continue
            if s.duration_minutes < 30 and thirty_of(s.start_dt) == thirty_of(s.end_dt - timedelta(seconds=1)) \
                    and not s.is_envelope and not exact and not s.exact_time and real_start(s) is None:
                block = thirty_of(s.start_dt)
                if block in shown_blocks:
                    continue
                shown_blocks.add(block)
                group = [x for x in in_view if x.duration_minutes < 30 and not x.is_envelope and x.id not in shared
                         and thirty_of(x.start_dt) == block and x.end_dt <= block + timedelta(minutes=30)
                         and not x.exact_time and real_start(x) is None]
                lines.append(f"- {format_clock(block)} – {format_clock(block + timedelta(minutes=30))}: " + ", then ".join(
                    f"{self._title(x)}{' [' + x.status.value + ']' if x.status.value != 'planned' else ''} id={x.id}"
                    for x in group) + " (short items sharing this block, in this order)")
                continue
            lines.append(f"- {item_when(s)}: {self._title(s)} [{', '.join(self._flags(s, upcoming_from))}] "
                         f"id={s.id}")
        windows = self.open_windows(after=upcoming_from)
        free = "; ".join(self.describe_window(s, e) for s, e in windows) or "none"
        scope = "Free time remaining" if upcoming_from else "Free time"
        now = self._now()
        from thirties_core.messages import missed_for, missed_lines  # one per item, not the block the user is in (C2)
        from thirties_core.item_path import labelled, tasks_of  # a nested list item with its parents
        from thirties_core.if_time import text_for as if_time_text
        from thirties_core.not_yours import text_for as not_yours_text
        behind = missed_for(self, now, muted_too=True) if plan.day_start <= now < plan.day_end else []
        marked = [s for s in marked if s.id not in {b.id for b in behind}]  # unknown: not marked yet, never both
        from thirties_core.calendar_engine import unread_text
        unread = unread_text(plan.calendar_unread)
        done_line = ("\nMarked already (not still to do): " + "; ".join(
            f"{self._title(s)} ({s.status.value}, {format_clock(s.start_dt)})" for s in marked) if marked else "")
        return ((unread + " Free time below may not be free.\n" if unread else "")
                + "Scheduled:\n" + ("\n".join(lines) if lines else "- nothing yet") + done_line
                + f"\n{scope}: {free}"
                + (if_time_text(self.assistant) if self.assistant and self.is_current(plan) else "")
                + ("\nNot marked yet (past their time, not assumed done):\n"
                   + "\n".join(missed_lines(labelled(behind, tasks_of(self)))) if behind else "")
                + not_yours_text(plan, self._state_db))  # someone else's: always last, never the user's own

    def _title(self, span) -> str:
        """The short title the chat says (11-06): the headline of a long line, never a raw id."""
        from thirties_core.titles import is_raw_id, resolve_raw, title_of
        if is_raw_id(span.title):
            return title_of(resolve_raw(self.scheduler.state_db if self.scheduler else None, span.title,
                                        self.services.tasks if self.services is not None else []) or "an item")
        from thirties_core.item_path import span_label, tasks_of  # a nested list item with its parents
        named = span_label(span, tasks_of(self))
        return named if named != span.title else title_of(span.title)

    def hide_for_today(self, event: Any = None, **_: Any) -> str:
        """Someone else's event, hidden for today only (not_yours.py)."""
        from thirties_core.not_yours import hide
        return hide(self, event)

    def not_yours_today(self, **_: Any) -> str:
        from thirties_core.not_yours import ids_text
        return ids_text(self.day_plan, self._state_db)

    def resolve_calendar_event(self, event: Any, attend: Any = True, series: Any = None, **_: Any) -> str:
        span = self._find_span(event)
        if span.source != "calendar":
            raise ToolError(f"{span.title} is not a calendar invite.")
        going = _as_bool(attend)
        invite = next((e for e in self.ambiguous_events if e.id == span.source_event_id), None)
        # Obvious default: a decision on someone else's event is about the series (O1: a shared calendar's weekly event came
        # back every week); on the user's own calendar it's about this one time.
        from thirties_core.others_events import default_series  # someone else's: the series, mine or not
        whole = _as_bool(series) if series not in (None, "") else default_series(span, invite)
        if self._state_db and span.source_event_id:
            if whole:
                self._state_db.set_event_decision(series_key(invite or span.source_event_id),
                                                  "attend" if going else "not_mine")
            else:
                self._state_db.set_event_decision(span.source_event_id, "attend" if going else "decline")
        decided = {span.source_event_id}
        if whole:  # the rest of the series on this day, too
            key = series_key(invite or span.source_event_id)
            decided |= {e.id for e in self.ambiguous_events if series_key(e) == key}
        self.ambiguous_events = [e for e in self.ambiguous_events if e.id not in decided]
        every = " (every time it comes up)" if whole else ""
        if whole:  # someone else's event that isn't an invite: the rest of its series on this day too
            decided |= {s.source_event_id for s in self.day_plan.spans if s.source == "calendar" and s.source_event_id
                        and series_key(s.source_event_id) == series_key(invite or span.source_event_id)}
        if going:
            for s in self.day_plan.spans:
                if s.source_event_id in decided:
                    was_theirs = s.shown_only or s.ask  # "that's mine" on someone else's: on the plan, also theirs
                    s.tentative, s.is_firm, s.shown_only = False, True, False
                    if was_theirs:
                        s.ask, s.shared = "", bool(s.whose)
            return f"{self.describe(span)} is confirmed and now fixed on the schedule{every}."
        self.day_plan.spans = [s for s in self.day_plan.spans if s.source_event_id not in decided]
        return f"Declined {self.describe(span)}{every}; that time is free."

    # ------------------------------------------------------------------
    # Dispatch & state tracking
    # ------------------------------------------------------------------

    def _placed_by_user(self, name: str, args: Dict[str, Any]) -> None:
        """The user placed or pinned an item themselves (their words name it, or the app's controls): a run of
        missed days ends (backoff.py)."""
        from thirties_core.backoff import PLACING_TOOLS, MissStreaks, placing_refs
        from thirties_core.item_facts import mentions
        if name not in PLACING_TOOLS or self._state_db is None or not (self.by_hand or self.user_message):
            return
        try:
            streaks = MissStreaks(self._state_db)
            tasks = {t.id: t for t in self.assistant.s.tasks} if self.assistant is not None else {}
            for ref in placing_refs(name, args):
                span = next((s for s in self.day_plan.spans if s.id == ref), None)
                if span is not None:
                    title, task_id = span.title, span.task_id or ""
                elif ref in tasks:
                    title, task_id = tasks[ref].title, ref
                else:
                    title, task_id = ref, ""
                if self.by_hand or mentions(self.user_message, title):
                    streaks.reset(title, task_id)
        except Exception as e:  # never in the way of the change itself
            logger.warning("Couldn't note that the user placed it: %s", e)

    def execute(self, name: str, arguments: Dict[str, Any]) -> str:
        """Run a tool by name. Failures come back as a NOT_DONE sentence; nothing is changed."""
        handlers = {
            "add_event": self.add_event,
            "update_event": self.update_event,
            "remove_event": self.remove_event,
            "swap_events": self.swap_events,
            "clear_time": self.clear_time,
            "find_open_time": self.find_open_time,
            "list_schedule": self.list_schedule,
            "resolve_calendar_event": self.resolve_calendar_event,
            "hide_for_today": self.hide_for_today,
            "not_yours_today": self.not_yours_today,
            "set_item_facts": self.set_item_facts,
            "redraw": self.redraw,
            "undo_redraw": self.undo_redraw,
            "slot_options": self.slot_options,
            "set_sharing": self.set_sharing,
            "push_back": self.push_back,
            "doing_now": self.doing_now,
        }
        if self.assistant:
            handlers.update(self.assistant.handlers())
        handlers.update(MessageTools(self).handlers())
        handler = handlers.get(name)
        if handler is None:
            return f"{NOT_DONE}: unknown tool '{name}'. Available: {', '.join(handlers)}."
        args = dict(arguments or {})
        if "_parse_error" in args:
            return f"{NOT_DONE}: {name} {args['_parse_error']}. Write the arguments as a JSON object."
        from thirties_core.intents import guard  # destructive only on the user's explicit words (intents.py)
        guarded, args, guard_note = guard(name, args, self.user_message)
        if not guarded:
            return guard_note
        from thirties_core.backlog_tickets import ticket_guard  # a ticket goes on only when the user names it
        held = ticket_guard(self, name, args)
        if held:
            return held
        from thirties_core import instruction_lines  # only the lines under a "choose one of these" go on a plan
        held = instruction_lines.held(self, name, args)
        if held:
            return held
        # --- what this turn may change, from the user's words (turn_guards.py) ---
        from thirties_core import turn_guards
        held = turn_guards.refuse(self, name, args, outermost=self._home_plan is None)
        if held:
            return f"{NOT_DONE}: {held}"
        saved = self.day_plan
        outermost = self._home_plan is None
        if outermost:
            self._home_plan = saved
        from thirties_core.plan_log import tool_call
        before: Optional[List[Dict[str, Any]]] = None
        try:
            self.day_plan = self.plan_for(args.pop("day", None))
            before = [s.to_dict() for s in self.day_plan.spans]  # to put the plan back if the tool breaks halfway
            # --- where each item was before this message's first change (clear_of.py) ---
            from thirties_core.clear_of import remember as remember_turn
            remember_turn(self)
            # --- end where each item was ---
            self.titles_seen.update({s.id: s.title for s in self.day_plan.spans})  # a removed item keeps its name
            with tool_call(name, self.user_message):  # every change it makes is logged with its cause (plan_log)
                result = handler(**args)
                if name == "update_event" and self.assistant and not args.get("to_day"):
                    self._learn_routine_move(args.get("event"))
            if name not in READ_ONLY_TOOLS:
                self.successful_changes += 1
            if name in RECORDING_TOOLS:
                self.outcomes_logged += 1  # "I've logged it as done" needs one of these (frontier.py)
            if self.day_plan is not saved:
                result = f"[{self.day_plan.target_date.strftime('%A, %B %d')}] {result}"
            if guard_note and not str(result).startswith(NOT_DONE):
                result = f"{result}{guard_note}"
            if outermost and not str(result).startswith(NOT_DONE):
                self._placed_by_user(name, args)
            return self.shorten(result) if outermost else result  # items by their short titles (11-07)
        except (ToolError, ClockError) as e:
            # a refusal changes nothing: anything the tool changed before it refused is put back
            if before is not None and [s.to_dict() for s in self.day_plan.spans] != before:
                self._roll_back(before)
            return self.shorten(f"{NOT_DONE}: {e}") if outermost else f"{NOT_DONE}: {e}"
        except TypeError as e:
            if before is not None:
                self._roll_back(before)
            return f"{NOT_DONE}: bad arguments for {name}: {e}"
        except Exception as e:  # anything unexpected: the plan as it was, and a plain refusal, never half a change
            logger.exception("Tool %s failed unexpectedly", name)
            if before is not None:
                self._roll_back(before)
            return f"{NOT_DONE}: {name} hit a problem ({type(e).__name__}), so nothing was changed. Try another way."
        finally:
            self.day_plan = saved
            if outermost:
                self._home_plan = None

    def _roll_back(self, before: List[Dict[str, Any]]) -> None:
        """The day's items exactly as they were before a tool that failed: those it added go, the rest are restored
        (in memory and in the database)."""
        try:
            was = {d["id"]: EventSpan.from_dict(d) for d in before}
            exact = {s.id for s in self.day_plan.spans if s.exact_time}  # kept as a fact, not with the item
            for span in was.values():
                span.exact_time = span.id in exact
            for s in list(self.day_plan.spans):
                if s.id not in was:
                    self._drop(s)
            for span in was.values():
                self._persist(span)
            self.day_plan.spans = sorted(was.values(), key=lambda s: s.start_dt)
        except Exception:
            logger.exception("Couldn't put the plan back after a failed tool")

    def shorten(self, text: str) -> str:
        """Long item lines in ``text`` said by their short titles (titles.py): what the model reads and passes on
        never carries a whole raw line."""
        from thirties_core.titles import long_titles, shorten_in
        try:
            texts = [s.title for s in self.day_plan.spans] + [s.title for s in (self._home_plan or self.day_plan).spans]
            if self.services is not None:
                texts += [t.title for t in self.services.tasks]
            return shorten_in(text, long_titles(texts))
        except Exception:
            return text

    def _learn_routine_move(self, event: Any) -> None:
        """A routine step moved by itself is where it usually goes now (routines.RoutineTools.learn_move)."""
        try:
            self.assistant.routines.learn_move(self._find_span(event))
        except Exception as e:  # learning never costs the user the move
            logger.debug("Routine placement not learned from a move: %s", e)

    def capture_snapshot(self) -> PlanSnapshot:
        return PlanSnapshot(
            spans={
                s.id: SpanState(s.title, s.start_dt, s.end_dt, s.category.value, s.status.value, s.tentative, s.is_firm)
                for s in self.day_plan.spans
            },
            ambiguous_event_ids={e.id for e in self.ambiguous_events},
            is_finalized=bool(self.day_plan.is_finalized),
        )

    @staticmethod
    def compute_delta(before: PlanSnapshot, after: PlanSnapshot) -> StateDelta:
        return StateDelta(
            added=[i for i in after.spans if i not in before.spans],
            removed=[i for i in before.spans if i not in after.spans],
            changed=[i for i in after.spans if i in before.spans and after.spans[i] != before.spans[i]],
            resolved_events=list(before.ambiguous_event_ids - after.ambiguous_event_ids),
            finalized_changed=before.is_finalized != after.is_finalized,
        )
