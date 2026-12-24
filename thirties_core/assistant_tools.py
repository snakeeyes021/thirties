"""Tools beyond the day's schedule: outcomes, review, memory, profile, history, statistics.

These sit next to the schedule tools in ``PlanTools`` and share its dispatcher and
contract: natural-language arguments in, short plain-English results out, and a
result starting with ``NOT_DONE`` when nothing changed.
"""

from __future__ import annotations

import functools
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from thirties_core.clock import ClockError, format_clock, format_duration, parse_day, parse_duration_minutes, thirty_ceil, thirty_of
from thirties_core.horizons import HORIZON_READ_ONLY, HORIZON_TOOL_SPECS, horizon_handlers
from thirties_core.memory import (PROFILE_SECTIONS, CheckinMutes, ConversationStore, EnergyLog, MemoryStore,
                                  ProfileStore, ReminderStore)
from thirties_core.item_ids import line_id, new_line_id
from thirties_core.models import EventSpan, SpanCategory, SpanStatus, TaskItem, new_span_id
from thirties_core.kind_tools import KindTools, rollover_question
from thirties_core.kinds import ONCE, ONGOING, put_off_counts
from thirties_core.stats import fact_lines, session_lines, unreviewed_spans

if TYPE_CHECKING:
    from thirties_core.joplin_engine import JoplinEngine
    from thirties_core.plan_tools import PlanTools

logger = logging.getLogger(__name__)


NOT_DONE_PREFIX = "NOT_DONE"  # plan_tools.NOT_DONE (not imported here: plan_tools imports this module)


class ToolError(Exception):
    """A tool call that cannot be carried out; nothing was changed."""


class OtherDaySpan(ToolError):
    """An item named by its id that is on another day's plan (``plan``), not the one the call is on."""

    def __init__(self, message: str, plan: Any) -> None:
        super().__init__(message)
        self.plan = plan


# An id, not a name: a plan item's (models.new_span_id, 12 hex) or a list item's (joplin_engine.item_id, 16 hex).
# 11-02: an item done last night, logged with yesterday's item id and no day, became an unplanned activity
# titled "14d911095040", done at 9:50 PM that evening.
ITEM_ID = re.compile(r"(cal:)?[0-9a-f]{12}([0-9a-f]{4})?")


@dataclass
class Services:
    """Everything beyond the day plan that tools and brains read or write."""
    conversations: ConversationStore
    profile: ProfileStore
    memory: MemoryStore
    energy: EnergyLog
    tasks: List[TaskItem] = field(default_factory=list)
    joplin: Optional["JoplinEngine"] = None
    reminders: Optional[ReminderStore] = None
    mutes: Optional[CheckinMutes] = None

    @classmethod
    def for_db(cls, db, tasks: Optional[List[TaskItem]] = None, joplin=None) -> "Services":
        return cls(ConversationStore(db), ProfileStore(db), MemoryStore(db), EnergyLog(db), list(tasks or []), joplin,
                   ReminderStore(db), CheckinMutes(db))


ASSISTANT_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "log_outcome",
        "description": "Record what happened with a planned item or a backlog task: done, partly done, or skipped. "
                       "Done backlog tasks are checked off in Joplin.",
        "parameters": {
            "event": "The item's id or title (a schedule item, or a backlog task).",
            "status": "'done', 'partial' or 'skipped'.",
            "started": "Clock time it actually started, if known.",
            "finished": "Clock time it actually finished, if known.",
            "duration": "How long it actually took, if known, e.g. '45 minutes'.",
            "estimated": "true if the times are your best guess rather than what the user said.",
            "finished_for_good": "true only when the user says an ongoing thing (project time, something worked on "
                                 "over many sessions) is finished for good; plain done on it means a session.",
            "note": "Optional note.",
            "new": "true when it's not one of the similar items offered: it's recorded as something done that wasn't "
                   "planned.",
        },
        "required": ["event", "status"],
    },
    {
        "name": "log_day_times",
        "description": "Record when the user actually woke, went to sleep, started or finished work (\"started work "
                       "at 9:40\", \"done with work\", an answer to the morning or end-of-work question). Only what "
                       "they said. Work keeps its planned hours, with the real times recorded beside them; Sleep "
                       "moves to the real times. Nothing else on the plan moves unless replan is true.",
        "parameters": {"woke": "Clock time they woke up.", "slept": "Clock time they went to sleep.",
                       "work_started": "Clock time work started.",
                       "work_ended": "Clock time work ended, or 'now' if they're just done.",
                       "estimated": "true if the times are your best guess rather than what the user said.",
                       "replan": "true only when the user asks you to replan the day around when work ended (or "
                                 "started). Left out, only the times are recorded and the plan stays as it is."},
        "required": [],
    },
    {
        "name": "log_energy",
        "description": "Record how energetic the user says they feel, 1 (drained) to 5 (great).",
        "parameters": {"level": "1 to 5.", "note": "Optional note."},
        "required": ["level"],
    },
    {
        "name": "review_day",
        "description": "List planned items that have ended with no outcome recorded, and suggest where unfinished "
                       "backlog tasks could go. Read-only.",
        "parameters": {"day": "Which day to review (default: today)."},
        "required": [],
    },
    {
        "name": "remember",
        "description": "Save a short note about how things work for this user (e.g. 'Probation items are maybes'): what "
                       "they ask you to keep in mind, say holds for them from now on, or a correction to a habit of "
                       "yours (an item you've suggested again after they turned it down). A passing remark about "
                       "today alone is not a rule.",
        "parameters": {"note": "The note."},
        "required": ["note"],
    },
    {
        "name": "forget",
        "description": "Delete a memory note.",
        "parameters": {"note_id": "The note's id."},
        "required": ["note_id"],
    },
    {
        "name": "update_profile",
        "description": "Add to or rewrite a section of the user profile: " + ", ".join(PROFILE_SECTIONS) + ". Only what "
                       "the user asks you to keep, or says is how things are for them for good.",
        "parameters": {
            "section": "Section name.",
            "text": "What to add (one line) or the new section text.",
            "replace": "true to replace the whole section instead of adding a line.",
        },
        "required": ["section", "text"],
    },
    {
        "name": "check_goal",
        "description": "Record the user's answer about a goal from GOALS TO CHECK: still current, done, or dropped.",
        "parameters": {"goal": "The goal, as written in the profile.",
                       "state": "'current' (still a goal), 'done' (finished) or 'dropped' (no longer wanted)."},
        "required": ["goal", "state"],
    },
    {
        "name": "search_history",
        "description": "Search past conversations for a topic. Read-only.",
        "parameters": {"query": "Words to look for."},
        "required": ["query"],
    },
    {
        "name": "list_conversations",
        "description": "List conversations in a date range. Read-only.",
        "parameters": {"from_day": "First day (default: a week ago).", "to_day": "Last day (default: today)."},
        "required": [],
    },
    {
        "name": "read_conversation",
        "description": "Read a past conversation. Read-only.",
        "parameters": {"conversation_id": "The conversation's id."},
        "required": ["conversation_id"],
    },
    {
        "name": "get_statistics",
        "description": "Statistics on completion, real durations, best times of day and energy. Read-only.",
        "parameters": {"days": "How many days back to look (default 60)."},
        "required": [],
    },
    {
        "name": "week_overview",
        "description": "A day-by-day summary of a week: what's planned, what got done, and free time. Read-only.",
        "parameters": {"start_day": "First day (default: today).", "days": "How many days (default 7)."},
        "required": [],
    },
    {
        "name": "add_task",
        "description": "Add a task to one of the user's lists (a Joplin note), on the list and in the section where "
                       "it belongs. Choose yourself; don't ask the user where. A drop box takes only things from its own "
                       "notebook (unless set to cover everything). If no list fits well, use that notebook's drop box or "
                       "the closest general list; only if a new list seems warranted, ask afterward.",
        "parameters": {"title": "The task.", "list": "Which list (note title, or 'drop box').",
                       "section": "The heading within the note it belongs under (leave out for the obvious one; "
                                  "never a someday section for something dated or pressing).",
                       "reason": "Why that list and section, in a few words.",
                       "urgency": "If the user said: 'now', 'soon', 'whenever' or 'someday'.",
                       "due": "A date it must be done by, if they gave one.",
                       "start": "To also schedule it, the clock time it starts, e.g. '7:00 PM'. It's then linked: "
                                "done on the plan means ticked in the list.",
                       "duration": "How long, when scheduling it, e.g. '30 minutes'.",
                       "day": "The day, when scheduling it for another day.",
                       "schedule_as": "A shorter name for the schedule, when the list wording is long.",
                       "kind": "What kind of thing it is, when the user said or it's clear: 'once' (done means "
                               "finished), 'ongoing' (time on a project; never rolls over) or 'daily'. Stored with "
                               "the item.",
                       "because": "The user's exact words this task comes from, quoted from their message."},
        "required": ["title", "list", "because"],
    },
    {
        "name": "break_down_task",
        "description": "Break a task into smaller steps, written into Joplin as subtasks under it. Works on any "
                       "checklist item in the user's lists, including routine notes and ticked items. Propose "
                       "the steps first; call this only after the user agrees.",
        "parameters": {"task": "The task (title or task_id).", "steps": "The steps, as a list of short actions.",
                       "list": "The note it's in, if the same item is in more than one (e.g. 'Morning routine')."},
        "required": ["task", "steps"],
    },
    {
        "name": "rollover_proposal",
        "description": "The morning's one question about yesterday's unmarked one-off to-dos (did any get "
                       "done?). Nothing is moved into today: what wasn't done waits on its list. Read-only.",
        "parameters": {},
        "required": [],
    },
    {
        "name": "propose_leftovers",
        "description": "Your version of this morning's proposal for what's left from before (it starts as Python's "
                       "first guess). Every leftover goes in keep (with a natural 'when': today, tomorrow, this "
                       "week, this weekend, before <day>, by <day>, next week, next month, someday; Python works "
                       "out the days), drop (it has gone moot; drops wait for the user's yes), end or unknown. An "
                       "event, something that could only happen at its own time (a concert, a match with friends), "
                       "simply ends once that time has passed: put it in end with kind \"event\"; it ends "
                       "without a word to the user. Work to finish stays open after its planned slot goes by: the clock "
                       "time on it was a plan, not a deadline, so keep it or leave it in unknown. Neither gets "
                       "tomorrow by itself. Something that took place at a set time (a show, an appointment, a "
                       "planetarium show at 7:30) is an event even when its name reads like an action: it never goes in "
                       "keep. Only work the user can still do later goes in keep, with kind \"task\". When unsure, "
                       "unknown (no day, asked about once).",
        "parameters": {"keep": "A list of {item, when, kind, why}; kind \"task\" is required for a one-time "
                               "item planned for a day now over, whoever chose its time (without it, it stays "
                               "not marked yet).", "drop": "A list of {item, why}.",
                       "end": "A list of {item, kind, why}; kind is required: \"event\" (it could only happen at "
                              "that time; it ends), \"task\" or \"unsure\" (both stay not marked yet).",
                       "unknown": "A list of {item}: not marked yet, asked about."},
        "required": ["keep"],
    },
    {
        "name": "place_leftover",
        "description": "Move an item left open on an earlier day where the user says: a natural horizon (today, "
                       "tomorrow, this week, this weekend, before <day>, next week, next month, someday) or "
                       "'drop' (let go; it stays on its own list).",
        "parameters": {"item": "The item's title.", "horizon": "Where it goes, in natural words, or 'drop'."},
        "required": ["item", "horizon"],
    },
    {
        "name": "set_item_note",
        "description": "Set the longer description of an item (\"add a note to X: ...\"): kept by Thirties, shown "
                       "when the item is expanded in the app, never in the item's title. Joplin isn't changed.",
        "parameters": {"item": "The item (its title or id).", "note": "The description; empty to clear it."},
        "required": ["item", "note"],
    },
    {
        "name": "leftover_action",
        "description": "Act on something left from before, as the user says (the same as the app's Before today "
                       "tab): accept (stands as proposed), done (it got done), drop (stop rolling it over; its "
                       "list in Joplin keeps it, untouched), keep (a proposed drop kept instead), undrop (back from "
                       "the archive), archive (only when the user explicitly wants it gone: \"delete it\", "
                       "\"archive it\", \"I'm never doing that\"; it's ticked and filed in the Dropped note). "
                       "When unsure, drop.",
        "parameters": {"item": "The item's title.", "action": "accept, done, drop, keep, undrop or archive.",
                       "when": "For keep or undrop, where it goes if the user names it (otherwise the horizon the "
                               "proposal showed)."},
        "required": ["item", "action"],
    },
    {
        "name": "still_want",
        "description": "Answer Before today's question about an item missed several days running (\"Still want "
                       "this?\"), as the user says: keep (an option this week again), park (later: a month-level "
                       "horizon) or drop (stop rolling it over; its list in Joplin keeps it, untouched).",
        "parameters": {"item": "The item's title.",
                       "choice": "keep, park or drop; or break, when they want it broken into smaller pieces."},
        "required": ["item", "choice"],
    },
    {
        "name": "restore_old_drops",
        "description": "Answer the one-time offer in the Before today tab about items taken off their lists "
                       "earlier (filed in Dropped notes): put_back true puts an item (or all of them) back on its "
                       "list where it was; false leaves it off. With no item, false leaves them all off for good.",
        "parameters": {"put_back": "true to put back, false to leave off.",
                       "item": "One item's title (optional: without it, all of them)."},
        "required": ["put_back"],
    },
    {
        "name": "apply_rollover",
        "description": "Close the morning's question about yesterday's items. It moves nothing: record what got "
                       "done with log_outcome.",
        "parameters": {"skip": "Titles or words of items to leave out (optional)."},
        "required": [],
    },
    {
        "name": "set_reminder",
        "description": "\"Remind me to X\": puts X on the plan at that time (and on that day's list), with a ping "
                       "when it's time. Almost every reminder is a thing to do, so this is the default. Only for a "
                       "bare message the user asks for as a ping or alarm (\"ping me at 3 that the laundry's done\"), "
                       "set ping_only. If they don't say a time, pick a sensible one and tell them.",
        "parameters": {"text": "The thing to do (or, with ping_only, the message).",
                       "date": "Which day: 'today', 'tomorrow', 'Saturday', 'next week', 'Oct 20' (default today).",
                       "time": "Clock time like '3:00 PM', or 'in 2 hours' (default 9:00 AM).",
                       "task_id": "The list item it is, if it's on a list (it stays linked).",
                       "ping_only": "true for just a ping (an alarm), not an item on the plan.",
                       "details": "What the ping should also say, in the user's words (\"the parcel is with the "
                                  "neighbours\"), kept as the item's description (optional)."},
        "required": ["text"],
    },
    {
        "name": "list_reminders",
        "description": "List upcoming reminders. Read-only.",
        "parameters": {},
        "required": [],
    },
    {
        "name": "cancel_reminder",
        "description": "Cancel an upcoming reminder.",
        "parameters": {"reminder": "Its id or words from it."},
        "required": ["reminder"],
    },
    {
        "name": "mute_checkins",
        "description": "Stop check-in questions: about one item (when the user says there's no need to ask), or "
                       "all of them until a time (default: the end of the day).",
        "parameters": {"event": "The item's id or title (leave empty for all check-ins).",
                       "until": "Clock time, or 'tomorrow' (default: end of the day)."},
        "required": [],
    },
    {
        "name": "unmute_checkins",
        "description": "Turn check-ins back on: all of them, or one item's. When the user asks to resume, or says a "
                       "mute was wrong.",
        "parameters": {"event": "The item's id or title (leave empty for all)."},
        "required": [],
    },
    {
        "name": "set_urgency",
        "description": "Record how pressing an item on the user's lists is, when they say so (\"that's not "
                       "urgent\", \"the thermals are for this winter\", \"the ENT call has to happen this week\"). "
                       "It sticks: guesses never override it.",
        "parameters": {"task": "The task (title or task_id).",
                       "urgency": "'now' (today or tomorrow), 'soon' (a week or two), 'whenever' or 'someday'.",
                       "due": "A date it must be done by, if they gave one, e.g. 'Friday' or 'Nov 3'."},
        "required": ["task"],
    },
    {
        "name": "put_routine",
        "description": "Put one of the user's routines on the plan (one without steps, like lunch, just takes start). "
                       "One with steps goes on as its steps. Each part is "
                       "one thirty and the steps done in it, in the routine's order. On today's plan it also goes on "
                       "today's list, as one item with its steps under it. Never add a routine to a list or as a "
                       "single item.",
        "parameters": {"routine": "Which routine (its note's name), e.g. 'Morning Routine'.",
                       "parts": "The thirties, as a list of {start, items}: e.g. [{\"start\": \"9:00 AM\", \"items\": "
                                "[\"Feed the fish\", \"Make coffee\"]}, {\"start\": \"3:00 PM\", \"items\": [\"Shower\"]}]. "
                                "Items are the routine's steps, worded as in the note.",
                       "start": "Instead of parts: when it starts; Python splits it into its natural parts (a "
                                "thirty each, one after another), or one thirty if it fits.",
                       "day": "The day, if not today.",
                       "alone": "set it only if the user wants just the named steps moved while the others of "
                                "the same part stay put; left out, a part named whole moves as one."},
        "required": ["routine"],
    },
    {
        "name": "add_to_today",
        "description": "Put things on today's list (the user's Today note), when the user says they mean to do them "
                       "today. Each one gets its time on today's plan at once (the first free time that fits); if the "
                       "user named a time, schedule it at that time instead (add_event), or move it there after. "
                       "Nothing on today is left without a time: when the day is full, Python moves the "
                       "lowest-priority item on to the next day with room and says so. Items from their lists "
                       "stay linked: ticking "
                       "either one ticks both. Scheduling a list item for today adds it on its own.",
        "parameters": {"items": "The things, as a list: task titles or task_ids from the lists, or new things in the "
                                "user's words.",
                       "day": "A later day's list ('tomorrow', 'Monday'): it goes on Today that morning.",
                       "because": "For a new thing not on the lists: the user's exact words it comes from, quoted "
                                  "from their message.",
                       "only_if_time": "Set it on the user's explicit ask for no set time today ('if there's "
                                       "time', 'if I get to it', 'on deck', 'no rush', 'pencil it in'): the item "
                                       "goes under If there's time on today's list, off the plan, and is named "
                                       "once when a free stretch fits it."},
        "required": ["items"],
    },
    {
        "name": "if_there_is_time",
        "description": "Act on any item on today's list (the Today note): done; "
                       "schedule (the next free time that fits, or the time the user names); tomorrow; week (later "
                       "this week); or drop (off today's list and today's plan, and it doesn't come back by itself; "
                       "its own list is untouched). The way to take something off today's list that the user skips, "
                       "puts off or takes off today: week or tomorrow when they want it back another day, drop when "
                       "they want it off today and gone (it's filed as dropped for good only on their drop words). "
                       "If they say it happened (done, paid, sent), it's done.",
        "parameters": {"item": "The item, as worded on today's list.",
                       "action": "done, schedule, tomorrow, week or drop.",
                       "time": "For schedule: the time the user named, if any (e.g. '3:30 PM')."},
        "required": ["item", "action"],
    },
    {
        "name": "get_weather",
        "description": "The forecast for a day (default: the rest of today), as plain facts. Read-only.",
        "parameters": {},
        "required": [],
    },
    {
        "name": "match_backlog",
        "description": "Before scheduling something the user names, check whether it's already on their lists: "
                       "returns the same task (schedule it with its task_id), only similar ones (ask), or none (new). "
                       "Read-only.",
        "parameters": {"text": "What the user wants to do, in their words."},
        "required": ["text"],
    },
    {
        "name": "search_backlog",
        "description": "Find backlog tasks by keywords. Read-only.",
        "parameters": {"query": "Words to look for."},
        "required": ["query"],
    },
]

# --- holding every message until the user says it's over (holds.py) ---
from thirties_core.holds import HOLD_TOOL_SPECS  # noqa: E402
ASSISTANT_TOOL_SPECS = ASSISTANT_TOOL_SPECS + HOLD_TOOL_SPECS
# --- end of the holds block ---

ASSISTANT_READ_ONLY = {"review_day", "search_history", "list_conversations", "read_conversation",
                       "get_statistics", "search_backlog", "week_overview", "list_reminders", "rollover_proposal",
                       "match_backlog", "get_weather"}
ASSISTANT_TOOL_SPECS += HORIZON_TOOL_SPECS  # planning across horizons: thirties_core/horizons.py
from thirties_core.sun_notices import SUN_TOOL_SPECS  # noqa: E402
ASSISTANT_TOOL_SPECS += SUN_TOOL_SPECS  # a message at sunrise / sunset: thirties_core/sun_notices.py
from thirties_core.reply_extras import REPLY_EXTRAS_TOOL_SPECS  # noqa: E402
ASSISTANT_TOOL_SPECS += REPLY_EXTRAS_TOOL_SPECS  # what Python adds to replies, on or off: reply_extras.py
from thirties_core.calendar_modes import CALENDAR_MODE_TOOL_SPECS  # noqa: E402
ASSISTANT_TOOL_SPECS += CALENDAR_MODE_TOOL_SPECS  # mine / ask / show / ignore per calendar: calendar_modes.py
from thirties_core.project_tools import PROJECT_READ_ONLY, PROJECT_TOOL_SPECS, ProjectTools  # noqa: E402
ASSISTANT_TOOL_SPECS += PROJECT_TOOL_SPECS  # projects' parts, epics, estimates, new lists, list settings: project_tools.py
from thirties_core.planning_tools import PLANNING_READ_ONLY, PLANNING_TOOL_SPECS  # noqa: E402
ASSISTANT_TOOL_SPECS += PLANNING_TOOL_SPECS  # in progress, traits, days off, leave-by: planning_tools.py
ASSISTANT_READ_ONLY |= PLANNING_READ_ONLY
ASSISTANT_READ_ONLY |= HORIZON_READ_ONLY
ASSISTANT_READ_ONLY |= PROJECT_READ_ONLY
# --- beyond the plan: notes to the engineers, media, people, the sky, tickets (extras.py) ---
from thirties_core.extras import EXTRA_READ_ONLY, EXTRA_TOOL_SPECS, extra_handlers  # noqa: E402
ASSISTANT_TOOL_SPECS += EXTRA_TOOL_SPECS
ASSISTANT_READ_ONLY |= EXTRA_READ_ONLY
# --- end extras ---
# --- on-site work for a day: nothing else during it, Thirties moves what's there (on_site.py) ---
from thirties_core.on_site import ON_SITE_TOOL_SPECS  # noqa: E402
ASSISTANT_TOOL_SPECS += ON_SITE_TOOL_SPECS
# --- end on-site work ---


_STOPWORDS = {"the", "a", "an", "and", "of", "to", "for", "on", "in", "with", "my", "some", "at", "about",
              "it", "is", "do", "that", "this", "i", "me", "up", "out", "from", "by", "or"}


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9']+", text.lower()) if len(w) > 1 and w not in _STOPWORDS]


def _stem(word: str) -> str:
    for suffix in ("ing", "es", "s", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _short(title: str, limit: int = 80) -> str:
    """A long list line said in brief (11-05: whole paragraphs, with links and markup, in the morning's "Also
    pressing"): its markup dropped, cut at its first aside, and at a word under ``limit``."""
    from thirties_core.titles import title_of  # one headline logic for the chat and the app (11-06)
    return title_of(title, limit)


def _stem_words(text: str) -> set:
    return {_stem(w) for w in _words(text)}


@functools.lru_cache(maxsize=65536)
def _wording(x: str) -> str:
    """A wording with case, spacing, quotes and end punctuation set aside. Kept: matching a day's items against a
    long list asks for the same list lines over and over."""
    return re.sub(r"\s+", " ", x.strip().strip("\"'“”‘’").rstrip(".!?").strip()).lower()


def _same_words(a: str, b: str) -> bool:
    """The same wording: case, spacing, quotes and end punctuation aside."""
    return _wording(str(a)) == _wording(str(b)) != ""


def rank_tasks(tasks: List[TaskItem], query: str, limit: int = 8) -> List[TaskItem]:
    """Backlog tasks most relevant to a query (keyword overlap with title, note, notebook and section)."""
    q = {_stem(w) for w in _words(query)}
    if not q:
        return []
    scored = []
    for t in tasks:
        title = {_stem(w) for w in _words(t.title)}
        context = {_stem(w) for w in _words(f"{t.parent_note_title or ''} {t.section} {t.source_notebook}")}
        score = 3 * len(q & title) + len(q & context)
        if score:
            scored.append((score, -len(t.title), t))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [t for _, _, t in scored[:limit]]


def backlog_match(text: str, task: TaskItem) -> str:
    """How a request relates to a backlog task: 'same', 'similar' (shares words but may be a different
    thing, like 'message Riley back' vs 'Message Riley about the book club') or 'none'."""
    q = {_stem(w) for w in _words(text)}
    t = {_stem(w) for w in _words(task.title)}
    if not q or not t or not (q & t):
        return "none"
    if q == t or (q <= t and len(t - q) <= 1) or (t <= q and len(q - t) <= 1):
        return "same"
    return "similar"


def describe_task(t: TaskItem) -> str:
    where = " > ".join(x for x in (t.source_notebook, t.parent_note_title, t.section) if x)
    flags = []
    if t.someday:
        flags.append("someday/maybe")
    if t.deferred_count >= 2:  # a single put-off is no pattern; the count is worked out from real put-offs
        flags.append(f"deferred {t.deferred_count}x")
    return f"{t.title} [{where}]" + (f" ({', '.join(flags)})" if flags else "") + f" task_id={t.id}"


def _checkbox_id(note_id: str, text: str, occurrence: int = 0) -> str:
    """The old id of a checklist item: a hash of its note, wording and copy. Only a fallback now: ids come from
    Thirties' id table, which follows edits and moves (item_ids.py: line_id, new_line_id, keep_id)."""
    import hashlib
    return hashlib.sha256(f"{note_id}|{text.strip()}|{occurrence}".encode("utf-8")).hexdigest()[:16]


def _as_flag(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


class AssistantTools(KindTools):
    """Outcome, review, memory, profile, history and statistics tools."""

    def __init__(self, plan_tools: "PlanTools", services: Services) -> None:
        self.pt = plan_tools
        self.s = services
        self._quiet_today = False  # put_routine lists its steps on Today together, as one group
        self._for_good = False  # an ongoing item's home stays open unless it's finished for good (_tick_twin)
        self.user_notes: List[str] = []  # lines Python adds under the reply, each once (take_user_notes)
        self._today_groups: Dict[tuple, set] = {}  # routine groups written to Today this session (Joplin may lag)
        self._ticked_off: Dict[str, TaskItem] = {}  # items ticked off this session, by id: a reopen puts them back
        self._tick_problems: List[str] = []  # list lines a done couldn't tick this call: log_outcome says so
        self._routine_tools = None
        self._proposal_tools = None

    @property
    def routines(self):
        """Routines, the week, and the morning set-up (routines.py)."""
        if self._routine_tools is None:
            from thirties_core.routines import RoutineTools
            self._routine_tools = RoutineTools(self)
        return self._routine_tools

    @property
    def proposals(self):
        """The day's proposal (day_proposal.py)."""
        if self._proposal_tools is None:
            from thirties_core.day_proposal import DayProposal
            self._proposal_tools = DayProposal(self)
        return self._proposal_tools

    # --- helpers ---

    @property
    def _db(self):
        return self.pt.scheduler.state_db if self.pt.scheduler else None

    def _today(self):
        return self.pt.today()

    def _exact_task(self, ref: str) -> Optional[TaskItem]:
        """The list item this is, by id or by its exact wording (case, spacing and end punctuation aside); never
        a near match. Anything that changes a list goes through this: near matches ticked "Near shelf boxes" for
        "Fish tank filter" and put "The Glass Orchard" on Today for "Dinner"."""
        ref = ref.strip()
        exact = [t for t in self.s.tasks if t.id == ref or _same_words(t.title, ref)]
        if not exact:  # by its short title (what the user and the model see: 11-07), if only one item has it
            from thirties_core.titles import title_of
            short = [t for t in self.s.tasks if title_of(t.title) != t.title.strip() and _same_words(title_of(t.title), ref)]
            if len(short) > 1:  # its Today copies share the title: the item on its own list is the one
                short = [t for t in short if t.list_role != "today"]
            exact = short if len(short) == 1 else []
        if not exact:  # a nested item said back the way Thirties names it ("Moving out › Gas account › …")
            from thirties_core.item_path import resolve
            found = resolve(ref, self.s.tasks)
            exact = [found] if found is not None else []
        if not exact:  # by its name, the line without its notes ("Weed the bed" for "Weed the bed - 45"), if only one
            named = [t for t in self.s.tasks if getattr(t, "name", "") and _same_words(t.name, ref)]
            if len(named) > 1:
                named = [t for t in named if t.list_role != "today"]
            exact = named if len(named) == 1 else []
        if exact and exact[0].list_role == "today" and self._db is not None:  # a Today line twinned with its home
            from thirties_core.titles import title_of                        # item (by its short title): the home
            from thirties_core.today import TodayLinks
            link = TodayLinks(self._db).home_of(exact[0].title)
            home = next((t for t in self.s.tasks if link and t.id == link.get("home_id")), None)
            if home is not None and _same_words(title_of(home.title), exact[0].title):
                return home
        return exact[0] if exact else None

    def _no_exact_match(self, ref: str, what: str = "item") -> ToolError:
        """The refusal when only near matches exist: they're named, with ids, for the model to ask about."""
        near = [t for t in rank_tasks(self.s.tasks, ref, limit=3) if backlog_match(ref, t) != "different"]
        if not near:
            return ToolError(f"There is no {what} matching '{ref}' in the user's lists.")
        return ToolError(f"No list item is exactly '{ref}'. Only similar: " + "; ".join(describe_task(t) for t in near)
                         + ". If the user means one of these, call again with its task_id; if not, it's not on a list.")

    def _find_task(self, ref: str) -> Optional[TaskItem]:
        ref = ref.strip()
        exact = self._exact_task(ref)
        if exact:
            return exact
        q = {_stem(w) for w in _words(ref)}

        def overlap(t: TaskItem) -> int:
            return len(q & {_stem(w) for w in _words(t.title)})

        ranked = rank_tasks(self.s.tasks, ref, limit=2)
        if not ranked or overlap(ranked[0]) == 0:
            return None
        if len(ranked) == 1 or overlap(ranked[0]) > overlap(ranked[1]):
            return ranked[0]
        return None

    def take_user_notes(self) -> List[str]:
        """Lines for the user that Python adds under this turn's reply (or the Day page shows), each once."""
        notes, self.user_notes = list(dict.fromkeys(getattr(self, "user_notes", []))), []
        return notes

    def _writer(self):
        if self.pt.scheduler is None or self.s.joplin is None:
            return None
        from thirties_core.joplin_writeback import JoplinWriter
        return JoplinWriter(self.pt.scheduler.config, self._db, self.s.joplin.api_client)

    def _complete_backlog_task(self, task: TaskItem, for_good: bool = False, on_plan: bool = False) -> str:
        """Tick a list item done. ``on_plan``: log_outcome accepted its done on the plan this turn, so the tick
        follows the plan (write_guard.py)."""
        self._for_good = for_good  # _tick_twin: an ongoing home item stays open unless it's finished for good
        if self._db:
            self._db.record_task_completed(task.id, self.pt.day_plan.target_date)
        if task.id.startswith("media:goodreads:"):  # a finished book: one reminder to export, under the reply
            from thirties_core.media_sources import BOOK_DONE_NOTE
            self.user_notes.append(BOOK_DONE_NOTE)
            return "(Thirties adds a one-line reminder to export from Goodreads under your reply: don't repeat it)"
        if task.id.startswith("media:"):
            return ""
        if task.list_role == "routine":  # a template: the day's tick goes on Today's copy
            self._tick_on_today(task.title, on_plan)
            return ""
        writer = self._writer()
        if writer is None:
            return "(done here; its list line stays open in Joplin, reason: Joplin not connected)"
        from thirties_core.joplin_writeback import complete_op
        status, msg = writer.submit({**complete_op(task), **({"_done_on_plan": True} if on_plan else {})})
        said = {"done": "and checked it off in Joplin",
                "queued": "(it'll be checked off in Joplin as soon as Joplin is open)",
                "not_allowed": "(done here; its list line stays open in Joplin, reason: Thirties has no permission to "
                               "change Joplin; Preferences → Tasks)",
                "failed": f"(done here; its list line stays open in Joplin, reason: {msg.strip().rstrip('.')})"}[status]
        if status in ("done", "queued"):
            self._took_off(lambda t: t.id == task.id)
            self._tick_twin(task, writer)
            from thirties_core.project_pieces import last_piece_note  # the last open piece: the item stays open
            parent = last_piece_note(self, task)
            said += f". {parent}" if parent else ""
        return said

    # --- the day's list: the Today note ---

    def _today_note(self) -> Optional[Dict[str, Any]]:
        from thirties_core.lists import ListCatalog
        from thirties_core.today import notes_with_role
        if self._db is None:
            return None
        found = notes_with_role(ListCatalog(self._db).roles(), self._joplin_notes(), "today")
        return found[0] if found else None

    def _joplin_up(self) -> bool:
        try:
            return bool(self.s.joplin.api_client.ping())
        except Exception:
            return False

    def morning_pending(self) -> bool:
        """The morning reset couldn't run yet (Joplin was closed at wake-up)."""
        return bool(self._db) and self._db.get_sync_meta(f"day_started:{self._today().isoformat()}") == "pending"

    def _tick_twin(self, task: TaskItem, writer) -> None:
        """A done item ticks its twin: the home item of a Today item, or the Today item of a home item."""
        from thirties_core.joplin_writeback import complete_op
        from thirties_core.today import TodayLinks, note_items
        today = self._today_note()
        if today is None or self._db is None:
            return
        links = TodayLinks(self._db)
        if task.parent_note_id == today["id"]:
            link = links.home_of(task.title)
            home = next((t for t in self.s.tasks if link and t.id == link["home_id"]), None)
            if home is not None and self.kind_of(home) == ONGOING and not getattr(self, "_for_good", False):
                return  # today's session is done; the thing itself goes on (B2)
            if home is not None:
                self._db.record_task_completed(home.id, self.pt.day_plan.target_date)  # done is done, on both
                if not home.id.startswith("media:") and home.list_role != "routine":  # nothing to tick in Joplin
                    # (a wishlist item), or nothing to write (a routine is a template)
                    self._note_tick("its list line", *writer.submit({**complete_op(home), "_twin": True}))
                    # judged with its twin (write_guard.py)
                self._took_off(lambda t: t.id == home.id)
            return
        title = links.today_title_of(task.id)
        exact = next((text for text, ticked in note_items(today) if title and text.lower() == title and not ticked), None)
        if exact:
            self._note_tick("its Today line", *writer.submit({"op": "complete", "is_checkbox_item": True,
                                                              "note_id": today["id"], "title": exact,
                                                              "_twin": True}))  # judged with its twin (write_guard.py)
            self._took_off(lambda t: t.parent_note_id == today["id"] and t.title == exact)

    def _note_tick(self, where: str, status: str, msg: str) -> None:
        """A tick that follows a done and wasn't written (refused, line not found, not allowed) is kept, so
        log_outcome tells the user; one queued for when Joplin is open is not a failure."""
        if status == "failed" and msg:
            self._tick_problems.append(f"{where} stays open in Joplin, reason: {msg.strip().rstrip('.')}")
        elif status == "not_allowed":
            self._tick_problems.append(f"{where} stays open in Joplin, reason: Thirties has no permission to "
                                       "change Joplin "
                                       "(Preferences → Tasks)")

    def _took_off(self, gone) -> None:
        """Items ticked off leave the session's lists; they're kept aside, so a reopen can put them back."""
        for t in self.s.tasks:
            if gone(t):
                self._ticked_off[t.id] = t
        self.s.tasks = [t for t in self.s.tasks if not gone(t)]

    def set_sun_notices(self, sunrise: Any = None, sunset: Any = None, **_: Any) -> str:
        from thirties_core.settings import settings_for
        from thirties_core.sun_notices import set_sun_notices
        if self.pt.scheduler is None:
            raise ToolError("There are no settings to change here.")
        return set_sun_notices(self.pt.scheduler.config, settings_for(self._db) if self._db else None, sunrise, sunset)

    def set_reply_extras(self, part: Any = "", show: Any = "", for_today: Any = False, **_: Any) -> str:
        from thirties_core.reply_extras import set_extras
        from thirties_core.settings import settings_for
        if self.pt.scheduler is None:
            raise ToolError("There are no settings to change here.")
        try:
            from thirties_core.reply_extras import asked  # only when the user's message asks; lasting only if it says so
            for_today = asked(self.pt.user_message, str(show), for_today)
            return set_extras(self.pt.scheduler.config, settings_for(self._db) if self._db else None, self._db,
                              self._today(), str(part), str(show), for_today)
        except ValueError as e:
            raise ToolError(str(e))

    def set_calendar_mode(self, calendar: Any = None, mode: Any = None, whose: Any = None, **_: Any) -> str:
        from thirties_core.calendar_modes import CalendarModeError, refresh_calendar_spans, set_calendar_mode
        from thirties_core.settings import settings_for
        if self.pt.scheduler is None:
            raise ToolError("There are no calendars here.")
        try:
            out = set_calendar_mode(self.pt.scheduler, settings_for(self._db) if self._db else None, calendar, mode,
                                    plan=self.pt.day_plan, whose=whose)
        except CalendarModeError as e:
            raise ToolError(str(e))
        if calendar not in (None, ""):
            refresh_calendar_spans(self.pt)
        return out

    def _done_unplanned(self, title: str, started: Any, finished: Any, duration: Any, note: str = "") -> str:
        """Something done that was never planned or listed ("emptied the fish tank"): it goes on the record as done,
        when it was said unless they said when (10-30 sim: a chore was refused because it wasn't on the plan)."""
        title = self.pt._words_for(str(title).strip())[0]  # never a raw id as the record's title
        now = self.pt._now()
        start = self.pt._start(started) if started not in (None, "") else None
        end = self.pt._end(finished, start or self.pt.day_plan.day_start) if finished not in (None, "") else None
        minutes = parse_duration_minutes(duration) if duration not in (None, "") else 30
        # --- times said relative to now ("75 minutes ago", "since 2:15"): Python works them out (relative_times.py) ---
        from thirties_core.relative_times import outcome_times
        start, end, started, finished = outcome_times(self.pt, title, start, end, started, finished, duration,
                                                      timedelta(minutes=minutes))
        # --- end times said relative to now ---
        end = end or (start + timedelta(minutes=minutes) if start else now)
        start = start or end - timedelta(minutes=minutes)
        self._not_in_future(start, end)
        reported = started not in (None, "") and (finished not in (None, "") or duration not in (None, ""))
        span = EventSpan(new_span_id(), title.strip(), start, end, SpanCategory.ACTIVITY, status=SpanStatus.DONE,
                         actual_start=start, actual_end=end, notes=note or "",
                         time_source="reported" if reported else "estimated")
        self.pt.day_plan.spans.append(span)
        self.pt.day_plan.spans.sort(key=lambda x: x.start_dt)
        self.pt._persist(span)
        self._tick_on_today(span.title)
        return (f"Recorded {span.title} done ({format_clock(start)} – {format_clock(end)}, "
                f"{span.time_source}); it wasn't planned.")

    def _not_in_future(self, start: Optional[datetime], end: Optional[datetime]) -> None:
        """Something done can't have finished, or started, later than now (a few minutes' slack for "done at 5"
        said at 4:58). Said of last night with no day, the times land on this day's evening (11-02)."""
        now = self.pt._now()
        late = next((t for t in (start, end) if t is not None and t > now + timedelta(minutes=10)), None)
        if late is not None:
            raise ToolError(f"{format_clock(late)} on {late.strftime('%A')} is later than now ({format_clock(now)}): "
                            "something done can't end in the future. If it happened on another day, give that day "
                            "(day='yesterday').")

    def _live_note_body(self, note: Dict[str, Any], writer) -> str:
        """Fetch live body via API when reachable to avoid SQLite flush lag."""
        api = getattr(writer, "api", None)
        if api is not None:
            try:
                live = api.get_note(note["id"], fields="id,title,body")
                if isinstance(live, dict) and "body" in live:
                    return str(live.get("body") or "")
            except Exception:
                pass
        return str(note.get("body") or "")

    def _today_child(self, title: str, task_id: Optional[str], writer) -> Optional[Tuple[str, int, int, str]]:
        """(Today note id, line index, parent line index, parent line) if an open line for this item is nested
        under a parent on Today; else None."""
        from thirties_core.today import TodayLinks, find_open_child
        today = self._today_note()
        if today is None or writer is None:
            return None
        candidates: List[str] = []
        if task_id and self._db is not None:
            try:
                linked = TodayLinks(self._db).today_title_of(task_id)
                if linked:
                    candidates.append(linked)
            except Exception:
                pass
        candidates.append(title)
        body = self._live_note_body(today, writer)
        hit = find_open_child(body, candidates, match_step_key=True)
        return (str(today["id"]), hit[0], hit[1], hit[2]) if hit is not None else None

    def _mark_skipped_today_child(self, child: Tuple[str, int, int, str], writer) -> bool:
        """Apply SKIPPED_MARK to an indented Today step via JoplinWriter."""
        from thirties_core.today import skipped_child_op
        today = self._today_note()
        if today is None or writer is None or str(today["id"]) != child[0]:
            return False
        op = skipped_child_op(child[0], self._live_note_body(today, writer), child[1])
        if op is None:
            return False
        status, _ = writer.submit(op)
        return status in ("done", "queued")

    def _close_today_parent(self, child: Optional[Tuple[str, int, int, str]], writer) -> None:
        """Every line under the Today parent now done or skipped (with at least one done): tick the parent too."""
        from thirties_core.today import close_parent_op
        if child is None or writer is None:
            return
        today = self._today_note()
        if today is None or str(today["id"]) != child[0]:
            return
        res = close_parent_op(child[0], self._live_note_body(today, writer), child[2], child[3])
        if res is not None:
            writer.submit(res[0])

    def _tick_on_today(self, title: str, on_plan: bool = False) -> None:
        from thirties_core.today import note_items
        today, writer = self._today_note(), self._writer()
        if today is None or writer is None:
            return
        from thirties_core.step_times import key as step_key
        open_lines = [text for text, ticked in note_items(today) if not ticked]
        exact = next((text for text in open_lines if text.lower() == title.strip().lower()), None) or \
            next((text for text in open_lines if step_key(text) == step_key(title)), None)  # written with its time
        if exact:
            self._note_tick("its Today line", *writer.submit({"op": "complete", "is_checkbox_item": True,
                                                              "note_id": today["id"], "title": exact,
                                                              **({"_done_on_plan": True} if on_plan else {})}))

    def sync_today(self) -> List[str]:
        """Catch up with edits made by hand: an item ticked on the Today note ticks its home item, and the other way
        round; a scheduled item taken off the Today note is mentioned once. Returns messages for the user."""
        import json
        from thirties_core.joplin_writeback import complete_op
        from thirties_core.today import TodayLinks, note_items
        today = self._today_note()
        writer = self._writer()
        if today is None or writer is None or self._db is None or not writer.allowed:
            return []
        if not self._joplin_up():
            return []  # nothing to deliver to; and queuing the same tick every two minutes would pile up
        notes = {n["id"]: n for n in self._joplin_notes()}
        on_today = {text.lower(): ticked for text, ticked in note_items(today)}
        links = TodayLinks(self._db)
        routine_ids = {n["id"] for n in self._routines()}
        ctx = self._kind_context()
        for link in links.all():
            home_items = {text.lower(): (text, ticked) for text, ticked in note_items(notes.get(link["home_note_id"]))}
            home = home_items.get(link["home_title"].lower())
            mine = on_today.get(link["today_title"])
            if home is None or mine is None:
                continue
            if mine and not home[1] and link["home_note_id"] not in routine_ids \
                    and self._link_kind(link, ctx) != ONGOING:  # a routine is never written to; ongoing stays open
                writer.submit({"op": "complete", "is_checkbox_item": True, "note_id": link["home_note_id"],
                               "title": home[0]})
            elif mine and link["home_note_id"] in routine_ids:  # a routine step ticked by hand: it was done
                # today (its repeat schedule counts from the last time it was done)
                self._db.record_task_completed(link["home_id"], self._today())
            elif home[1] and not mine:
                exact = next(t for t, _ in note_items(today) if t.lower() == link["today_title"])
                writer.submit({"op": "complete", "is_checkbox_item": True, "note_id": today["id"], "title": exact})
        messages = []
        plan = self.pt.plan_for(self._today())
        gone = []
        for span in plan.spans:
            linked = links.today_title_of(span.task_id) if span.task_id else None
            if linked and linked not in on_today and span.status.value == "planned" and span.end_dt > self.pt._now():
                gone.append(span)
        # --- a line deleted from Today by hand takes its item off today's plan: Joplin wins (full_day.py) ---
        if self.pt.is_current(plan):
            from thirties_core.full_day import hand_deleted, unlisted_by_hand
            gone = hand_deleted(self, today, set(on_today), [(s, links.today_title_of(s.task_id)) for s in gone])
            if gone:
                messages += unlisted_by_hand(self, gone)
                # record each deletion so _gather_since reports it
                try:
                    self._record_today_deletions(gone, notes)
                except Exception as e:
                    logger.warning("Couldn't record Today deletions: %s", e)
        # --- end deleted by hand ---
        # --- hand-added lines on Today: record each once as a corrections row ---
        try:
            self._record_today_additions(today, links, on_today)
        except Exception as e:
            logger.warning("Couldn't record Today additions: %s", e)
        # --- end hand-added ---
        return messages

    def _record_today_additions(self, today: Any, links: Any, on_today: dict) -> None:
        """Record each hand-added Today line (no TodayLinks entry, not ticked) as a corrections row once."""
        if self._db is None or today is None:
            return
        from thirties_core.verbs.journal import ensure_schema
        from thirties_core.item_ids import line_id
        import uuid as _uuid
        linked_titles = {str(lnk.get("today_title") or "").lower() for lnk in links.all()}
        note_id = str(today.get("id") or "")
        db = self._db
        ensure_schema(db)
        now_iso = self.pt._now().isoformat()
        with db._get_connection() as conn:
            seen_ids = {r[0] for r in conn.execute(
                "SELECT item_id FROM corrections WHERE via = 'joplin_hand' AND kind = 'added' "
                "AND at > ? AND item_id LIKE 'l:%'",
                ((self.pt.day_plan.day_start).isoformat(),)).fetchall()}
        for title_lower, ticked in on_today.items():
            if ticked or title_lower in linked_titles:
                continue
            item_id_val = line_id(db, note_id, title_lower)
            if item_id_val in seen_ids:
                continue
            undo_id = str(_uuid.uuid4())[:8]
            with db._get_connection() as conn:
                conn.execute(
                    "INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, user_set) "
                    "VALUES (?, ?, ?, 'added', 'joplin_hand', '', '', ?)",
                    (now_iso, undo_id, item_id_val, title_lower))

    def _record_today_deletions(self, spans: list, notes: dict) -> None:
        """Record hand-deleted Today spans as corrections rows with origin='app' so _gather_since reports them."""
        if self._db is None:
            return
        from thirties_core.verbs.journal import ensure_schema
        from thirties_core.item_ids import line_id
        import uuid as _uuid
        today_note = self._today_note()
        note_id = str(today_note.get("id") or "") if today_note else ""
        db = self._db
        ensure_schema(db)
        now_iso = self.pt._now().isoformat()
        for span in spans:
            item_id_val = f"p:{span.id}" if span.id else line_id(db, note_id, span.title)
            undo_id = str(_uuid.uuid4())[:8]
            with db._get_connection() as conn:
                conn.execute(
                    "INSERT INTO corrections (at, undo_id, item_id, kind, via, field, assistant_set, user_set) "
                    "VALUES (?, ?, ?, 'undo', 'joplin_hand', 'status', 'planned', 'removed')",
                    (now_iso, undo_id, item_id_val))

    def add_to_today(self, items: Any, because: Any = None, only_if_time: Any = None, **_: Any) -> str:
        """The tool: each thing gets its time today (full_day.py); one the user wants only if there's time is kept
        off the plan and the list (if_time.keep)."""
        # --- only if there's time: the model's call; for a single item the plainest words are a fast yes, while
        # with several the flag alone decides, since the words may be about one of them only (if_time.py) ---
        from thirties_core import if_time
        names = [x for x in re.split(r"\s*(?:;|\n|\|)\s*", items) if x.strip()] if isinstance(items, str) \
            else list(items or [])
        if self.pt.is_current(self.pt.day_plan) and (
                str(only_if_time).strip().lower() in ("true", "yes", "1")
                or (len(names) == 1 and if_time.asked_untimed_for(self.pt.user_message, str(names[0])))):
            return if_time.keep(self, names, because)
        # --- end only if there's time ---
        return self._add_to_today(items, "auto", because)

    def _ensure_dropbox_home(self, title: str) -> Optional[TaskItem]:
        """Give a brand-new task a home line, before linking it on Today, on a drop box explicitly set to cover
        everything (never another list the assistant didn't name)."""
        if self._db is None or not str(title or "").strip():
            return None
        clean = str(title).strip()
        low = clean.lower()
        if low in self.routines.daily_titles() or self._routine_of(clean) is not None:
            return None
        from thirties_core.lists import ListCatalog
        from thirties_core.today import note_items, notes_with_role
        roles = ListCatalog(self._db).roles()
        notes = self._joplin_notes()
        if low in {str(n.get("title") or "").strip().lower() for n in notes_with_role(roles, notes, "routine")}:
            return None
        drop = self._home_list_for_unhomed(roles, notes)
        if drop is None:
            return None
        for t in self.s.tasks:
            if t.parent_note_id == drop["id"] and t.title.strip().lower() == low:
                return t
        existing = {text.strip().lower(): text for text, ticked in note_items(drop) if not ticked}
        if low not in existing:
            writer = self._writer()
            if writer is None:
                return None
            status, _msg = writer.submit({"op": "add_task", "note_id": drop["id"], "title": clean})
            if status in ("not_allowed", "failed"):
                return None
        home = TaskItem(
            id=new_line_id(self._db, drop["id"], clean),
            source_notebook=drop.get("source_notebook", ""),
            title=clean, is_checkbox_item=True,
            parent_note_title=str(drop.get("title") or "Drop Box"),
            parent_note_id=drop["id"], list_role="dropbox",
        )
        self.s.tasks.append(home)
        return home

    def _add_to_today(self, items: Any, timing: str = "auto", because: Any = None,
                      *, home_on_dropbox: bool = True) -> str:
        """``timing``: "auto" (a time each; a full day moves its lowest item on, full_day.py) or "none" (plain lines:
        items already on the plan, or the morning reset's, whose plan build places them: full_day.settle_loose)."""
        from thirties_core.today import TodayLinks, note_items
        if isinstance(items, str):
            items = [x for x in re.split(r"\s*(?:;|\n|\|)\s*", items) if x.strip()]
        if self._db is not None and not self.pt.is_current(self.pt.day_plan) and \
                self.pt.day_plan.target_date > self._today():  # a later day's list: kept until that morning (O2)
            from thirties_core.day_lists import add_ahead
            return add_ahead(self, list(items or []))
        note = self._today_note()
        if note is None:
            raise ToolError("There's no Today note yet: make a note for today's list in Joplin, or mark one as "
                            "Today in Profile → Lists.")
        writer = self._writer()
        if writer is None:
            raise ToolError("Thirties isn't connected to Joplin, so it can't change your lists yet. "
                            "Connect it in Preferences → Tasks.")
        if isinstance(items, str):
            items = [x for x in re.split(r"\s*(?:;|\n|\|)\s*", items) if x.strip()]
        on_today = {text.lower() for text, _ in note_items(note)}
        on_today |= {t.title.lower() for t in self.s.tasks if t.parent_note_id == note["id"]}
        # --- a new thing, not from the lists, cites the user's words it comes from (add_source.py) ---
        from thirties_core.add_source import refused as uncited
        for name in items or []:
            if self._exact_task(str(name)) is None and str(name).strip().lower() not in on_today:
                why = uncited(self.pt, "add_to_today", str(name).strip(), because)
                if why:
                    raise ToolError(why)
        # --- end cites the user's words ---
        added, already, queued, homeless = [], [], False, []
        from thirties_core import if_time
        homes: Dict[str, Any] = {}  # each line's home item, by its Today wording
        for name in items or []:
            task = self._exact_task(str(name))  # only the same item links; anything else is new, as worded
            # a long or marked-up list line goes on Today by its short title (no raw markdown or links on screen);
            # the link keeps it tied to the full line on its list
            from thirties_core.titles import title_of
            from thirties_core.project_pieces import piece_title  # a nested item keeps its parent: "Item: piece"
            title = title_of(piece_title(self.s.tasks, task)) if task is not None else str(name).strip()
            homes[title.lower()] = task
            if title.lower() in on_today:
                already.append(title)
                continue
            if task is None and home_on_dropbox:
                task = self._ensure_dropbox_home(title)
                if task is not None:
                    homes[title.lower()] = task
                else:
                    homeless.append(title)
            op = {"op": "add_task", "note_id": note["id"], "title": title}
            status, msg = writer.submit(op)
            if status in ("not_allowed", "failed"):
                raise ToolError(msg)
            queued = queued or status == "queued"
            if task is not None and task.parent_note_id != note["id"]:
                TodayLinks(self._db).link(title, task)
            today_lid = new_line_id(self._db, note["id"], title)
            if self._db is not None and task is None and not home_on_dropbox:
                try:
                    from thirties_core.verbs.provenance import mark_app_written
                    mark_app_written(self._db, today_lid, note["id"], title)
                except Exception:
                    pass
            self.s.tasks.append(TaskItem(id=today_lid,
                                         source_notebook=note.get("source_notebook", ""),
                                         title=title, is_checkbox_item=True, parent_note_title=note["title"],
                                         parent_note_id=note["id"], list_role="today", urgency="now"))
            on_today.add(title.lower())
            added.append(title)
        if added and self._db is not None:  # today's, never a leftover of an earlier day (carry.py)
            from thirties_core.carry import note_added_today
            note_added_today(self._db, self._today(), added)
        timed, overflow, moves = [], [], []
        if (added or already) and timing == "auto" and self.pt.is_current(self.pt.day_plan):
            # --- every item on today gets a time; a full day moves its lowest item on (full_day.py) ---
            from thirties_core.full_day import place_or_move
            for title in added + list(already):  # each gets its time now, placed by Python
                home = homes.get(title.lower()) or self._exact_task(title)  # the item it was added for
                if if_time.on_plan_today(self.pt, title, home) is not None:
                    continue  # already on today's plan (scheduled first): it keeps that time
                spot, doubled, said = place_or_move(self, title, home, protected=True)
                moves += said
                if title in already:
                    already.remove(title)
                if spot is None:
                    overflow.append(title)
                else:
                    timed.append(f"{title} at {format_clock(spot)}" + (" (alongside another item)" if doubled else ""))
            # --- end every item gets a time ---
        parts = []
        later = " (Joplin will get it when it's open)" if queued else ""
        plain = [t for t in added if t not in overflow and not any(x.startswith(t + " at ") for x in timed)]
        if plain:
            parts.append("Added to today's list: " + ", ".join(plain) + later + ".")
        if timed:
            parts.append("On today's plan: " + ", ".join(timed) + later + ".")
        parts += moves
        if already:
            parts.append("Already on it: " + ", ".join(already) + ".")
        parts += [self.no_home_fact(title) for title in homeless]
        return " ".join(p for p in parts if p) or "Nothing to add."

    def no_home_fact(self, title: str) -> str:
        """For the model, after a new to-do got no list line: the lists it could name. "" when it needs none."""
        low = str(title).strip().lower()
        if self._db is None or low in self.routines.daily_titles() or self._routine_of(str(title)) is not None:
            return ""
        from thirties_core.placement_lists import Placement
        choices = Placement.for_assistant(self).home_choices()
        if not choices:
            return ""
        return (f"No home list yet for {title}: put it on the fitting list with add_task, without asking first. "
                f"A drop box takes only things from its own notebook. Lists: {choices}.")

    def _day_begun(self, adding: Any = (), *, keep_unhomed: bool = False) -> None:
        """Before the first write to Today for the day being planned, that day's morning reset (start_the_day).
        ``adding``: titles the caller is about to put on Today itself (the reset leaves them to it).
        Never places routines behind the assistant's back."""
        plan = self.pt.day_plan
        if self._db is not None and self.pt.is_current(plan):
            from thirties_core.carry import settle
            settle(self, plan.target_date)  # what's left from before, sorted before anything is added today
        if self._db is not None and self.pt.is_current(plan) and \
                self._db.get_sync_meta(f"day_started:{plan.target_date.isoformat()}") != "done":
            self._adding = {str(t).strip().lower() for t in adding}
            try:
                self.start_the_day(plan.target_date, keep_unhomed=keep_unhomed)
            finally:
                self._adding = set()

    def list_today(self, span: EventSpan) -> str:
        """Everything on today's plan is on today's list (10-29: the plan and the Today note had drifted apart): a list
        item as its linked copy, a routine's step under the routine's name, anything else as it's worded. Work, sleep
        and calendar events stay off. Quietly: returns a note for the tool result, or ''."""
        if span.is_envelope or span.source == "calendar" or self._quiet_today:
            return ""
        task = next((t for t in self.s.tasks if span.task_id and t.id == span.task_id), None)
        if task is not None and task.list_role == "today":
            return ""
        self._day_begun({span.title}, keep_unhomed=True)
        try:
            routine = self._routine_of(task.title if task is not None else span.title)
            if routine is not None:
                out = self._routine_on_today(routine[0], [routine[1]])
            else:
                # Only tasks (not ephemeral one-day activities like meals or breaks) get homed on Drop Box.
                out = self._add_to_today(
                    [task.title if task is not None else span.title], "none",
                    home_on_dropbox=(span.category == SpanCategory.TASK),
                )  # it has its time
                if span.category == SpanCategory.ACTIVITY and not span.task_id and task is None and self._db is not None:
                    from thirties_core.carry import note_ephemeral_today
                    note_ephemeral_today(self._db, self._today(), [span.title])
                if span.category == SpanCategory.TASK and not span.task_id and self._db is not None:
                    from thirties_core.today import TodayLinks
                    link = TodayLinks(self._db).home_of(span.title)
                    if link and link.get("home_id"):
                        span.task_id = link["home_id"]
                        self.pt._persist(span)
        except ToolError:
            return ""
        said = "(also added to today's list)" if out.startswith("Added") else ""
        if routine is None and span.category == SpanCategory.TASK and not span.task_id:
            fact = self.no_home_fact(span.title)
            said = f"{said} {fact}".strip() if fact else said
        return said

    def _routines(self) -> List[Dict[str, Any]]:
        from thirties_core.lists import ListCatalog
        from thirties_core.today import notes_with_role
        if self._db is None:
            return []
        return notes_with_role(ListCatalog(self._db).roles(), self._joplin_notes(), "routine")

    def _routine_of(self, title: str) -> Optional[Tuple[Dict[str, Any], str]]:
        """The routine note a step belongs to, and the step's exact wording; only the same wording counts."""
        from thirties_core.today import note_items
        from thirties_core.step_times import key as step_key
        want = step_key(str(title))  # a time typed before a step is its time, not its wording (step_times.py)
        for note in self._routines():
            for text, _ in note_items(note):
                if step_key(text) == want:
                    return note, text
        return None

    def _routine_on_today(self, routine: Dict[str, Any], steps: List[str]) -> str:
        """A routine goes on today's list as one item named after its note, with its steps nested under it, each
        linked to its step in the routine note (10-26: it went on as one made-up line naming the routine's steps,
        which was then written into the routine note itself)."""
        from thirties_core.today import TodayLinks, group_items
        note = self._today_note()
        if note is None:
            raise ToolError("There's no Today note yet.")
        writer = self._writer()
        if writer is None:
            raise ToolError("Thirties isn't connected to Joplin.")
        from thirties_core.step_times import clean_title, key as step_key
        name = routine["title"].strip()
        key = (self._today().isoformat(), name.lower())
        have = self._today_groups.get(key)
        if have is None:
            found = group_items(note, name)
            have = None if found is None else {step_key(t) for t in found}
        raw = {step_key(s): s for s in steps}  # the note's wording, for each step's id
        steps = list(dict.fromkeys(clean_title(s) for s in steps))  # by name: no leading time (step_times.py)
        missing = [s for s in steps if have is None or step_key(s) not in have]
        if not missing:
            return "Already on it."
        ops = ([] if have is not None else [{"op": "add_task", "note_id": note["id"], "title": name}]) + \
              [{"op": "break_down", "note_id": note["id"], "parent_title": name, "steps": missing, "ticked_too": True}]
        for op in ops:
            status, msg = writer.submit(op)
            if status in ("not_allowed", "failed"):
                raise ToolError(msg)
        self._today_groups[key] = (have or set()) | {step_key(s) for s in missing}
        links = TodayLinks(self._db)
        for step in missing:
            links.link(step, TaskItem(id=line_id(self._db, routine["id"], raw.get(step_key(step), step)),
                                      source_notebook=routine.get("source_notebook", ""),
                                      title=step, is_checkbox_item=True, parent_note_title=name,
                                      parent_note_id=routine["id"], list_role="routine"))
        return f"Added to today's list: {name} ({', '.join(missing)})."

    def put_routine(self, routine: str = "", parts: Any = None, start: Any = None, day: Any = None, alone: Any = False,
                    **_: Any) -> str:
        """Put a routine on the plan as its steps: each part is one thirty holding the steps listed for it, in order.
        On today's plan the routine also goes on today's list, as one item with its steps nested."""
        import json
        from thirties_core.routines import _as_list as _as_parts, is_own
        from thirties_core.today import note_items
        routines = self._routines()
        want = {_stem(w) for w in _words(routine)}
        if not any(_same_words(n["title"], routine) for n in routines):  # one without steps, by its name
            routines = [n for n in self.routines.everything()
                        if is_own(n) and _same_words(n["title"], routine)] or routines
        found = [n for n in routines if _same_words(n["title"], routine)] or \
            [n for n in routines if not routine or want & {_stem(w) for w in _words(n["title"])}]  # two routines
        # share "routine": the exact name wins
        if len(found) != 1:
            names = ", ".join(n["title"] for n in routines) or "none yet (mark a note as a routine in Profile → Lists)"
            raise ToolError(f"Which routine? Routines: {names}.")
        note = found[0]
        if is_own(note):
            first = next((p for p in _as_parts(parts) if isinstance(p, dict)), {})
            return self.routines.put_own(note, start if start not in (None, "") else first.get("start"), day)
        steps = [text for text, _ in note_items(note)]
        from thirties_core import step_times  # a time typed before a step is its time, not its name
        if isinstance(parts, str) and parts.strip():
            try:
                parts = json.loads(parts)
            except ValueError:
                raise ToolError("parts must be a list of {start, items}.")
        if not parts:
            if start in (None, ""):
                raise ToolError("Give start (its parts go on one thirty after another from there) or parts (a start "
                                "and the steps for each thirty).")
            from thirties_core.routines import natural_parts, step_minutes  # its natural parts, one thirty each
            first = self.pt._start(start)
            # each step as long as the user said, else as long as it really takes them (routines.step_minutes)
            minutes_of = step_minutes(self.pt._lasting(), self._history()[0] if self.pt.scheduler else ())
            parts = [{"start": format_clock(first + timedelta(minutes=30 * k)), "items": group}
                     for k, group in enumerate(natural_parts(note, minutes_of))]
        by_text = {step_times.key(s): s for s in reversed(steps)}  # by name; the note's wording for its id
        placed, already, lines, extra, learned = [], [], [], [], []
        plan = self.pt.plan_for(day) if day not in (None, "") else self.pt.day_plan
        from thirties_core import routine_parts  # a part moves whole, whatever kind each step is stored as
        parts = routine_parts.widen(self.pt, note, plan, parts, str(alone).lower() in ("true", "yes", "1"))
        moved = self.routines.unplace_for_move(plan, note, parts)  # placed already, it moves (routines.py)
        on_plan = {step_times.key(sp.title) for sp in plan.spans
                   if sp.status == SpanStatus.PLANNED or sp.status == SpanStatus.DONE}
        # --- said from where each step landed; a step that can't go back where it was (routine_moves.py) ---
        from thirties_core import routine_moves
        from thirties_core.routine_times import leave, left
        gone = list(getattr(self.routines, "unplaced", []) or [])
        leaving = leave(gone)  # where a step is moving from is never read as a time the user gave for it
        where: List[Tuple[str, datetime, datetime]] = []
        refused: List[Tuple[str, Optional[datetime], str]] = []
        # --- end said from where it landed ---
        self._quiet_today = True
        try:
            for part in parts:
                names = part.get("items") or steps
                extra += [step_times.clean_title(str(n)) for n in names if step_times.key(str(n)) not in by_text]
                todo = [by_text.get(step_times.key(str(n)), str(n).strip()) for n in names]  # extras as said
                typed = {step_times.key(str(n)): str(n) for n in names}  # a time typed before a step (stated_times.py)
                learned.append({**part, "items": [step_times.clean_title(t) for t in todo]})
                already += [step_times.clean_title(t) for t in todo if step_times.key(t) in on_plan]
                todo = [t for t in todo if step_times.key(t) not in on_plan]
                if not todo:
                    continue
                first = self.pt._start(part.get("start"))
                if not self.pt.by_hand:  # an early time is this morning's; one long gone isn't planned (day_edges.py)
                    from thirties_core.day_edges import refuse_gone
                    why = refuse_gone(self.pt, ", ".join(todo), first)
                    if why:
                        raise ToolError(why)

                def own_time(text: str, near: datetime) -> Optional[datetime]:
                    """The step's own time, on this day only (its early morning included)."""
                    t = step_times.step_start(text, near)
                    return t if t is not None and plan.reaches_from <= t < plan.day_end else None
                at = [first + timedelta(minutes=30 * k // len(todo)) for k in range(len(todo) + 1)]
                # A step with its own time goes there; the others stay where the part was placed, in order, and
                # never start before the step listed ahead of them ends (a timed step never pulls the part).
                cursor, prev_end = first, None
                for k, text in enumerate(todo):
                    length = at[k + 1] - at[k]
                    mine = own_time(typed.get(step_times.key(text), text), first) or own_time(text, first)
                    # --- a time the user gave for the step goes first (routine_times.py) ---
                    if mine is None:
                        from thirties_core.routine_times import said_time
                        mine = said_time(self.pt, plan, step_times.clean_title(text), first,
                                         [note["title"]] + [step_times.clean_title(s) for s in steps])
                    # --- end a time the user gave ---
                    if mine is not None:
                        begin = mine
                    else:
                        begin = cursor if prev_end is None else max(cursor, prev_end)
                        cursor = begin + length
                    finish = prev_end = begin + length
                    args = {"title": step_times.clean_title(text), "start": format_clock(begin),
                            "end": format_clock(finish), "alongside": True}
                    if step_times.key(text) in by_text:
                        args.update(category="task", task_id=line_id(self._db, note["id"], text))
                    if day not in (None, ""):
                        args["day"] = day
                    from thirties_core.routine_times import alongside as said_with, own_placing
                    ids_before = [sp.id for sp in plan.spans]
                    with own_placing(), said_with([note["title"]] + [step_times.clean_title(s) for s in steps]):
                        out = self.pt.execute("add_event", args)
                    if out.startswith(NOT_DONE_PREFIX):
                        was = routine_moves.put_back(self.pt, plan, gone, text)
                        refused.append((args["title"], was, out[len(NOT_DONE_PREFIX):].lstrip(": ")))
                        continue
                    span_now = routine_moves.landed(plan, ids_before, args["title"])
                    where.append((args["title"], span_now.start_dt if span_now is not None else begin, first))
                    routine_moves.settled(gone, text)
                    # --- a step's own time the user gave is theirs, shown as said (stated_times.py) ---
                    if mine is not None:
                        from thirties_core.stated_times import keep_step_time
                        keep_step_time(self.pt, plan, args["title"], mine)
                    # --- end a step's own time ---
                    placed.append(text)
        except Exception:
            routine_moves.put_all_back(self.pt, plan, gone)  # a step taken off is never lost to an error
            raise
        finally:
            self._quiet_today = False
            left(leaving)
        lines = routine_moves.lines(where)
        if not placed and refused:
            raise ToolError(routine_moves.refusal(refused))
        if not placed:
            return f"{note['title']} is already on the plan."
        known = self.routines.known_extras(note)  # extras the user always places with it (Brush teeth): no asking
        known = known | routine_parts.placed_with(self.routines.db, plan.target_date, note["id"])  # or placed today
        extra = [x for x in extra if x.lower() not in known and step_times.key(x) not in known]
        routine_parts.record(self.routines.db, plan.target_date, note["id"], learned or parts)  # one part, as placed
        if not refused:  # a move that only partly happened isn't how the user places it
            # how the user places it becomes its usual placement (routines.py)
            self.routines.learn(note, learned or parts)
        listed = ""
        if self.pt.is_current(plan):
            self._day_begun([step_times.clean_title(t) for t in placed], keep_unhomed=True)
            try:
                listed = " " + self._routine_on_today(note, placed)
            except ToolError:
                listed = ""
        out = (f"Moved {note['title']}: " if moved else f"Put {note['title']} on the plan: ") + "; ".join(lines) + "."
        if already:
            out += f" Already planned: {', '.join(already)}."
        if refused:
            out += " " + routine_moves.not_moved(refused)
        if extra:  # the template only changes when the user asks (10-30: the model wrote Brush teeth into it)
            out += (f" {', '.join(extra)} isn't in the {note['title']} note: it's planned with it today only. Ask "
                    "the user whether to add it to the routine itself.")
        return out + listed

    # --- changing the backlog in Joplin (only when the user asked or agreed) ---

    def _joplin_notes(self) -> List[Dict[str, Any]]:
        """The Joplin notes Thirties reads, with their bodies (empty if Joplin isn't connected). While a tool runs
        for a model that sets hidden_notes, the notes the person set to be
        ignored are left out."""
        try:
            notes = self.s.joplin.fetch_active_notes() if self.s.joplin is not None else []
        except Exception:
            return []
        notes = notes if isinstance(notes, list) else []
        hidden = getattr(self, "hidden_notes", None)
        return [n for n in notes if n.get("id") not in hidden] if hidden is not None else notes

    def _notes(self) -> Dict[str, str]:
        """Note titles by id (horizons.py; add_task now goes through placement_lists.Placement)."""
        notes = {n["id"]: n["title"] for n in self._joplin_notes()}  # routine notes too, all ticked or not
        notes.update({t.parent_note_id: t.parent_note_title for t in self.s.tasks if t.parent_note_id and t.parent_note_title})
        notes.update({t.id: t.title for t in self.s.tasks if not t.is_checkbox_item and not t.id.startswith("media:")})
        return notes

    def _note_item(self, ref: str, list_name: str = "") -> Optional[TaskItem]:
        """A checklist line, open or ticked, in any note: routine notes keep their items ticked between days,
        so those aren't backlog tasks, but the user can still have them changed."""
        from thirties_core.joplin_engine import CHECKBOX_REGEX, DONE_CHECKBOX_REGEX
        want = ref.strip().lower()
        in_list = {_stem(w) for w in _words(list_name)}
        hits = []
        for note in self._joplin_notes():
            if in_list and not in_list & {_stem(w) for w in _words(note["title"])}:
                continue
            for line in (note.get("body") or "").splitlines():
                m = CHECKBOX_REGEX.match(line) or DONE_CHECKBOX_REGEX.match(line)
                if m and m.group(2).strip().lower() == want:
                    hits.append(TaskItem(id=line_id(self._db, note["id"], m.group(2).strip()), title=m.group(2).strip(),
                                         source_notebook=note.get("source_notebook", ""), is_checkbox_item=True,
                                         parent_note_title=note["title"], parent_note_id=note["id"]))
                    break
        if len(hits) > 1:
            raise ToolError(f"'{ref}' is in more than one list ({', '.join(h.parent_note_title for h in hits)}). "
                            "Which one? Give it as list.")
        return hits[0] if hits else None

    def refuse_routine_as_item(self, title: str) -> None:
        """A routine never goes on as one item named after it ("Morning Routine" with no steps): it goes on as
        its parts, with put_routine."""
        try:
            routines = self._routines()
        except Exception:
            return
        for note in routines:
            if _same_words(note["title"], title) or _same_words(note["title"] + " routine", title):
                raise ToolError(f"{note['title']} is a routine: put it on with put_routine, as its parts (each a "
                                "thirty with its steps), never as one item.")

    def add_task(self, title: str, list: str = "", section: str = "", start: Any = None, duration: Any = None,
                 day: Any = None, schedule_as: str = "", reason: str = "", urgency: str = "", due: Any = None,
                 kind: Any = None, because: Any = None, **_: Any) -> str:
        self.refuse_routine_as_item(str(title))
        # --- a new item cites the user's words it comes from (add_source.py) ---
        from thirties_core.add_source import refused as uncited
        why = uncited(self.pt, "add_task", str(title).strip(), because)
        if why:
            raise ToolError(why)
        # --- end cites the user's words ---
        if kind not in (None, ""):  # the item's kind, stored when it's made (the wording only ever suggests one)
            from thirties_core.kinds import KINDS
            if str(kind).strip().lower() not in KINDS:
                raise ToolError("kind must be 'once', 'ongoing' or 'daily'.")
            if self._db is not None:
                from thirties_core.item_facts import Lasting, LastingFacts, item_name
                store = LastingFacts(self._db)
                facts = store.get(title) or Lasting(name=item_name(title))
                facts.title, facts.kind = facts.title or str(title).strip(), str(kind).strip().lower()
                store.set(facts)
        # Which list and section: Python lists and checks, the model picks; never the user's job (placement_lists).
        from thirties_core.placement_lists import Placement
        placement = Placement.for_assistant(self)
        try:
            note = placement.resolve(list) if str(list or "").strip() else None
        except ToolError as e:
            note, why = None, str(e)
        else:
            why = "" if note is not None else "No list given."
        if note is None:
            raise ToolError(f"{why} Pick the list (and section) '{title}' belongs on and call add_task again with "
                            f"a short reason; don't ask the user. {placement.candidates_text(title)}")
        note_id, note_title = note["id"], note["title"]
        refused = placement.refusal(note) if placement.role(note) != "routine" else None
        if refused:
            raise ToolError(f"{refused} Pick another list. {placement.candidates_text(title)}")
        said = (self.pt.user_message or "").lower()
        asked = re.search(r"\b(add|put|include|make)\b[^.?!]*\b(to|in|into|part of)\b[^.?!]*\b(routine|"
                          + re.escape(note_title.lower()) + r")\b", said)  # "add brush teeth to my morning routine"
        if any(n["id"] == note_id for n in self._routines()) and self.pt.user_message is not None and not asked:
            raise ToolError(f"{note_title} is a routine, and the user didn't ask to change it. To plan a step with it "
                            "today only, give it to put_routine; ask before adding it to the routine itself.")
        if start not in (None, "") and any(n["id"] == note_id for n in self._routines()):
            # A routine is a template: scheduling it is put_routine, never a new line in it (10-26: a made-up
            # line for the routine's steps was written into the routine's own note).
            raise ToolError(f"{note_title} is a routine. To put it on the plan, use put_routine; its note only changes "
                            "when the user asks to change the routine itself.")
        writer = self._writer()
        if writer is None:
            raise ToolError("Thirties isn't connected to Joplin, so it can't change your lists yet. "
                            "Connect it in Preferences → Tasks.")
        if note.get("body") is None and self._joplin_up():  # known only from its items: read its sections
            live = self.s.joplin.api_client.get_note(note_id, fields="id,body")
            note["body"] = live.get("body") if live else None
        urgency = str(urgency or "").strip().lower()
        due_day = parse_day(str(due), self._today()) if due not in (None, "") else None
        dated = start not in (None, "") or day not in (None, "") or due_day is not None or urgency == "now"
        place, where = placement.choose_section(note, section or None, title, dated)
        op = {"op": "add_task", "note_id": note_id, "title": title.strip(), "place": place,
              "reason": str(reason or "")[:200]}
        if place is None:  # the note's sections weren't known (Joplin closed): the safe one when it's delivered
            op.update(safe=True, someday=[*placement.someday])  # (``list`` is the argument here)
        status, msg = writer.submit(op)
        if status in ("not_allowed", "failed"):
            raise ToolError(msg)
        notebook = note.get("source_notebook") or next((t.source_notebook for t in self.s.tasks
                                                        if t.parent_note_id == note_id), "")
        new_id = new_line_id(self._db, note_id, title)
        new = TaskItem(id=new_id, source_notebook=notebook, title=title.strip(), is_checkbox_item=True,
                       parent_note_title=note_title, parent_note_id=note_id, section=place or "",
                       list_role=placement.role(note))
        self.s.tasks.append(new)
        today = self._today_note()
        if self._db is not None and today is not None and today["id"] != note_id:
            from thirties_core.today import TodayLinks, note_items
            if new.title.lower() in {text.lower() for text, _ in note_items(today)}:
                TodayLinks(self._db).link(new.title, new)  # ticking either ticks both
        if (urgency or due_day) and self._db is not None:
            from thirties_core.lists import URGENCIES, ListCatalog
            urgency = urgency if urgency in URGENCIES else ("now" if due_day and (due_day - self._today()).days <= 1
                                                            else "soon")
            ListCatalog(self._db).set_urgency(new_id, urgency, due_day, note_id=note_id, title=new.title, source="user")
            new.urgency, new.due = urgency, due_day.isoformat() if due_day else ""
        added = f"Added '{title.strip()}' to {note_title}{where}" + (" (Joplin will get it when it's open)"
                                                                     if status == "queued" else "")
        if start in (None, ""):
            from thirties_core.today_times import place_new_item  # asked for today: a real time now
            timed = place_new_item(self, new, day, due_day)
            return added + (f".{timed}" if timed else f". To schedule it, use task_id={new_id}.")
        # Added and scheduled in one call, so the plan item is linked: two parallel calls in one reply couldn't
        # pass the task_id along, and ticking the plan item then left the list item open (10-24).
        args = {"title": (schedule_as or title).strip(), "start": start, "duration": duration or "30 minutes",
                "category": "task", "task_id": new_id}
        if day not in (None, ""):
            args["day"] = day
        out = self.pt.execute("add_event", args)
        if out.startswith(NOT_DONE_PREFIX):
            return f"{added}, but it isn't scheduled: {out[len(NOT_DONE_PREFIX):].lstrip(': ')} To schedule it, use task_id={new_id}."
        return f"{added}. {out}"

    def break_down_task(self, task: str, steps: Any, list: str = "", **_: Any) -> str:
        found, ticked_too = self._exact_task(str(task)), False
        if found is not None and list and not {_stem(w) for w in _words(list)} & \
                {_stem(w) for w in _words(found.parent_note_title or found.title)}:
            found = None
        if found is None:
            found, ticked_too = self._note_item(str(task), list), True
        if found is None:
            raise ToolError(f"There is no item matching '{task}' in the user's lists.")
        if isinstance(steps, str):
            steps = [s for s in re.split(r"\s*(?:;|\n|\|)\s*", steps) if s.strip()]
        steps = [str(s).strip() for s in steps if str(s).strip()]
        if len(steps) < 2:
            raise ToolError("Give at least two steps.")
        writer = self._writer()
        if writer is None:
            raise ToolError("Thirties isn't connected to Joplin, so it can't change your lists yet. "
                            "Connect it in Preferences → Tasks.")
        from thirties_core.joplin_writeback import break_down_op
        status, msg = writer.submit(dict(break_down_op(found, steps), ticked_too=ticked_too))
        if status in ("not_allowed", "failed"):
            raise ToolError(msg)
        note_id = found.parent_note_id if found.is_checkbox_item else found.id
        for step in steps:
            self.s.tasks.append(TaskItem(id=new_line_id(self._db, note_id, step), source_notebook=found.source_notebook,
                                         title=step, is_checkbox_item=True,
                                         parent_note_title=found.parent_note_title or found.title,
                                         parent_note_id=note_id, section=found.section,
                                         parent_task_id=found.id if found.is_checkbox_item else None))
        return (f"Broke '{found.title}' into {len(steps)} steps in Joplin: " + "; ".join(steps)
                + (" (Joplin will get them when it's open)." if status == "queued" else "."))

    # --- outcomes ---

    def log_outcome(self, event: Any, status: str, started: Any = None, finished: Any = None, duration: Any = None,
                    estimated: Any = False, note: str = "", finished_for_good: Any = False, new: Any = False, **_: Any) -> str:
        """An item's outcome, as said. A done whose words may also name something else, also say it's under way or
        fine, or ask not to tick something they don't name, carries a line saying so (done_reference.also_said_note,
        write_guard.going_note, write_guard.told_not_note)."""
        self._also_said = ""
        self._tick_problems = []
        out = self._log_outcome(event, status, started, finished, duration, estimated, note, finished_for_good, new)
        said, self._also_said = self._also_said, ""
        # --- a done whose Today line (or twin) left open says so, never silently (write_guard.py) ---
        problems, self._tick_problems = list(dict.fromkeys(self._tick_problems)), []
        if problems:
            said = " ".join(n for n in (said, "Marked done here; " + "; ".join(problems) + ".") if n)
        # --- end a tick that wasn't written ---
        return f"{out} {said}" if said else out

    def _log_outcome(self, event: Any, status: str, started: Any = None, finished: Any = None, duration: Any = None,
                     estimated: Any = False, note: str = "", finished_for_good: Any = False, new: Any = False) -> str:
        # --- reported as open again ("open", "not done"): a reopen, on the user's named ask (reopen.py) ---
        from thirties_core.reopen import is_reopen_status
        if is_reopen_status(status):
            return self.lists.reopen_item(event)
        # --- end reported as open ---
        try:
            st = SpanStatus(str(status).strip().lower())
        except ValueError:
            raise ToolError("status must be 'done', 'partial' or 'skipped'.")
        for_good = str(finished_for_good).strip().lower() in ("true", "1", "yes")
        if st in (SpanStatus.PLANNED, SpanStatus.UNKNOWN):
            raise ToolError("status must be 'done', 'partial' or 'skipped'.")

        span = None
        try:
            span = self.pt._find_span(event)
        except OtherDaySpan as e:
            # Named by an id that's on another day's plan ("last night"): ids are unique, so that's where it goes
            saved = self.pt.day_plan
            self.pt.day_plan = e.plan
            try:
                result = self.log_outcome(event, status, started, finished, duration, estimated, note,
                                          finished_for_good, new)
            finally:
                self.pt.day_plan = saved
            return f"[{e.plan.target_date.strftime('%A, %B %d')}] {result}"
        except ToolError as e:
            bookkeeping = bool(getattr(getattr(getattr(self.pt.scheduler, "config", None), "assistant", None),
                                       "turn_bookkeeping", False))
            if bookkeeping and "matches several items" in str(e):
                raise  # which one is the user's to say: never a new "done" item beside the real ones
            span = None
        except Exception:
            span = None
        if span is not None and str(event).strip() != span.id and span.source != "calendar":
            # Named by title while yesterday's copy is still open: which one isn't Python's guess to make (10-28:
            # clearing yesterday's open copy of an item marked today's copy skipped).
            yesterday = self.pt.plan_for(self.pt.day_plan.target_date - timedelta(days=1))
            older = [s for s in yesterday.spans if s.status == SpanStatus.PLANNED and s.id != span.id
                     and s.title.strip().lower() == span.title.strip().lower()]
            if older:
                raise ToolError(f"{span.title} is on this day's plan ({self.pt.describe(span)} [id {span.id}]) and still "
                                f"open on the day before ({self.pt.describe(older[0])} [id {older[0].id}, day "
                                f"{yesterday.target_date.strftime('%b %d')}]). Which one? Use the id (and that day).")
        task, passed_over = None, ()
        # --- a name matching only an item settled earlier: the open list item it names (done_on_lists.py) ---
        if span is not None and st == SpanStatus.DONE:
            from thirties_core.done_on_lists import instead_of_settled
            task = instead_of_settled(self, str(event), span)
            span, passed_over = (None, (span.title,)) if task is not None else (span, ())
        # --- end settled earlier ---
        task = task or (None if span else self._exact_task(str(event)))
        if span is None and task is not None:  # named by its list wording: it may be planned (10-30 sim: an
            # email item, named with quotes the plan's lookup missed, was ticked in Joplin but nagged for hours as unmarked)
            span = next((s for s in self.pt.day_plan.spans if s.task_id == task.id
                         and s.status == SpanStatus.PLANNED), None)
            if span is not None:
                task = None
        if st == SpanStatus.DONE and not getattr(self.pt, "by_hand", False):
            # "the dishwasher's going", "I'm in the shower now": begun, not finished (release check, simulated
            # days: both were marked done). It's doing_now until the user says it's over.
            from thirties_core.started import not_finished
            name = span.title if span is not None else (task.title if task is not None else str(event))
            others = [s.title for s in self.pt.day_plan.spans if span is None or s.id != span.id]
            words = getattr(self.pt, "user_message", None)
            # --- which item a done is for is the model's reading: what else the words say is a note
            # (done_reference.done_reading) ---
            if span is not None or task is not None:
                from thirties_core.done_reference import done_reading
                self._also_said, words = done_reading(self.pt, name, [x.id for x in (span, task) if x is not None],
                                                      passed_over)
            # --- end which item ---
            # --- clearing isn't finishing: "clear X from the list" is no done (off_today.py) ---
            from thirties_core.off_today import clear_not_done
            cleared = clear_not_done(self.pt, name)
            if cleared:
                raise ToolError(cleared)
            # --- end clearing isn't finishing ---
            said = not_finished(words, name, others)
            if said == "begun":
                raise ToolError(f"The user said {name} has started, not that it's finished, so it isn't done yet. "
                                "Record it with doing_now.")
            if said == "not":
                raise ToolError(f"The user said {name} hasn't happened, so it isn't done. Leave it as it is.")
            # --- said plainly not done is no done; going or fine beside a done is a note (write_guard.py) ---
            from thirties_core.write_guard import state_not_done
            going = state_not_done(words, name, others)
            if going:
                raise ToolError(going)
            from thirties_core.write_guard import going_note, told_not_note
            self._also_said = " ".join(n for n in (self._also_said, going_note(words, name, others),
                                                   told_not_note(words, name, others)) if n)
            # --- end going or fine ---
            # --- a question, a pointer at an item's parts, or no done said: no done (said_for_it.py) ---
            from thirties_core.said_for_it import held_done
            why = held_done(self.pt, name, [o for o in others if o not in passed_over], words, event,
                            spanned=started not in (None, "") and finished not in (None, ""))
            if why:
                raise ToolError(why)
            # --- end a question, parts, or no done said ---
        # --- a skip only for what the user's words point to, as a done (done_reference.skip_check) ---
        if st == SpanStatus.SKIPPED and (span is not None or task is not None):
            from thirties_core.done_reference import skip_check
            held = skip_check(self.pt, span.title if span is not None else task.title,
                              None if span is None else span.planned_start or span.start_dt)
            if held:
                raise ToolError(held)
        # --- end a skip ---
        if span is None and task is None and st == SpanStatus.DONE and not ITEM_ID.fullmatch(str(event).strip()):
            # --- a done that's an open item on the user's lists ticks that item, never a new one (done_on_lists.py) ---
            from thirties_core.done_on_lists import on_the_lists
            task = on_the_lists(self, str(event))  # several: the model picks the likeliest and says so
            if task is not None:
                span = next((s for s in self.pt.day_plan.spans if s.task_id == task.id
                             and s.status == SpanStatus.PLANNED), None)
                task = None if span is not None else task
            # --- end a done on the lists ---
        if span is None and task is None:
            if ITEM_ID.fullmatch(str(event).strip()):
                raise ToolError(f"No item on any day's plan or list has the id {event}. Name it by its title, or "
                                "use an id from the schedule.")
            if st == SpanStatus.SKIPPED:
                raise ToolError(f"There is no schedule item or backlog task matching '{event}'.")
            if rank_tasks(self.s.tasks, str(event), limit=1) and not _as_flag(new):
                raise ToolError(str(self._no_exact_match(str(event), "schedule item or list item"))
                                + " If it's something else, call again with new=true to record it as done.")
            return self._done_unplanned(str(event), started, finished, duration, note)

        start_dt = self.pt._start(started) if started not in (None, "") else None
        end_dt = self.pt._end(finished, start_dt or self.pt.day_plan.day_start) if finished not in (None, "") else None
        if start_dt and end_dt is None and duration not in (None, ""):
            end_dt = start_dt + timedelta(minutes=parse_duration_minutes(duration))
        if end_dt and start_dt is None and duration not in (None, ""):
            start_dt = end_dt - timedelta(minutes=parse_duration_minutes(duration))
        guessed = str(estimated).strip().lower() in ("true", "1", "yes")
        # a time the model passes stands, from a clock or from words relative to another item ("20 minutes after the
        # kiln check"): Python only checks it below (not in the future, start before end) and estimates only when
        # the model passes none (said_or_estimated.py)
        # --- times said relative to now ("75 minutes ago", "since 2:15"): Python works them out (relative_times.py) ---
        if st != SpanStatus.SKIPPED:
            from thirties_core.relative_times import outcome_times
            named = span.title if span is not None else (task.title if task is not None else str(event))
            start_dt, end_dt, started, finished = outcome_times(
                self.pt, named, start_dt, end_dt, started, finished, duration,
                (span.end_dt - span.start_dt) if span is not None else None)
        # --- end times said relative to now ---
        if st != SpanStatus.SKIPPED:
            self._not_in_future(start_dt, end_dt)
            from thirties_core.said_or_estimated import start_before_end
            start_before_end(start_dt, end_dt)
        said_start, said_end = started not in (None, ""), finished not in (None, "")
        # --- working on it isn't finishing it (work_sessions.py) ---
        session = ""
        if st == SpanStatus.DONE and not (span is not None and (span.source == "calendar" or span.is_envelope)):
            from thirties_core.work_sessions import is_session
            if is_session(self, span, task, started not in (None, "") and finished not in (None, "") and not guessed):
                for_good = False  # finished only when the user says so
                if self.kind_of(span if span is not None else task) != ONGOING:
                    st = SpanStatus.PARTIAL  # the time is on the record; the item stays open, nothing is ticked
                    session = " (a session on it: it stays open on its list)"
        # --- end working on it ---
        if span is not None and span.source == "calendar" and not span.tentative:
            # An event is something you'd mark done (soak 1): the outcome is Thirties', the calendar is untouched.
            from thirties_core.calendar_outcomes import log_calendar_outcome
            return log_calendar_outcome(self.pt, span, st, start_dt, end_dt, note, guessed)
        if (span is not None and st != SpanStatus.SKIPPED and start_dt is None and end_dt is None
                and duration in (None, "")):
            # Said with no time ("fish are fed", a tick in the Agenda): it finished when it was said, as an
            # estimate (10-25: fed at 10:44, stored at the planned 10:00). Long after its time, nobody knows when:
            # the planned times stay, marked as planned. Ticked before its time, Thirties picks the times: on
            # blocks, and back to back with other early ticks (soak 3); on the day being lived that's however early
            # it's ticked, since something done is never recorded later than now.
            now = self.pt._now()
            soon = now >= span.start_dt - timedelta(hours=3) or self.pt.is_current(self.pt.day_plan)  # never ahead
            if now < span.start_dt and soon and not span.is_envelope:
                from thirties_core.placement import early_tick_times
                start_dt, end_dt = early_tick_times(self.pt.day_plan, span, now)
            # --- a tick in the app on an item whose time is over: it stays in its planned block ---
            # (a tick is no report of when it finished: two past items ticked together later landed in the block
            # of the tick, as if done then). One under way when ticked comes with its finish time (the app's own).
            elif getattr(self.pt, "by_hand", False) and now >= span.end_dt:
                pass
            # --- end a tick on a past item ---
            elif span.start_dt - timedelta(hours=3) <= now <= span.end_dt + timedelta(hours=2):
                end_dt = now

        if span is None:
            # A backlog task done outside the plan: record it on the schedule if we know when.
            result = f"Marked '{task.title}' {st.value}"
            kind = self.kind_of(task)
            writer = self._writer()
            child = self._today_child(task.title, task.id, writer) if st == SpanStatus.DONE else None
            if st == SpanStatus.DONE and kind == ONGOING and not for_good:
                result += " " + self._worked_on(task, on_plan=True)
                end_dt = end_dt or (None if start_dt else self.pt._now())  # the session is recorded, as said
            elif st == SpanStatus.DONE:
                result += " " + self._complete_backlog_task(task, for_good, on_plan=True)
                if child is not None and not self._tick_problems:
                    self._close_today_parent(child, writer)
            # (an item that wasn't on any plan was not put off: put_offs.py)
            if st == SpanStatus.SKIPPED:  # skipped for today: its line leaves today's list too (leave_today.py)
                from thirties_core.leave_today import after_task_skip
                result += after_task_skip(self, task)
            if start_dt or end_dt:
                usual = self.pt._lasting().for_item(task.title).minutes if self._db else 0
                end_dt = end_dt or start_dt + timedelta(minutes=usual or 30)
                start_dt = start_dt or end_dt - timedelta(minutes=usual or 30)
                logged = EventSpan(new_span_id(), task.title, start_dt, end_dt, SpanCategory.TASK, task_id=task.id,
                                   status=st, actual_start=start_dt, actual_end=end_dt, notes=note,
                                   time_source="estimated" if guessed or not (started and finished) else "reported")
                self.pt.day_plan.spans.append(logged)
                self.pt._persist(logged)
                self._capture_context(logged)
                result += f"; logged it {format_clock(start_dt)} – {format_clock(end_dt)}"
            return result + session + "."

        if span.source == "calendar" or span.is_envelope:
            raise ToolError(f"Outcomes are tracked for planned activities, not for {span.title}.")
        planned_end = span.end_dt  # to see whether the user says it ran past it (project_pieces.py)
        span.status = st
        if note:
            span.notes = note
        if st != SpanStatus.SKIPPED:
            planned_minutes = span.duration_minutes
            if start_dt and not end_dt:
                end_dt = start_dt + timedelta(minutes=planned_minutes)
            if end_dt and not start_dt:
                # "Done at 5:30" (an estimate, marked as one): ending within twice its planned length of the
                # planned start, it started on time and ran long; ending later, it started late and took as long
                # as planned. Always "on time" made a planned half-hour shower 3:00 – 5:50 (10-20).
                ran_long = span.start_dt < end_dt <= span.start_dt + timedelta(minutes=2 * planned_minutes)
                start_dt = span.start_dt if ran_long else end_dt - timedelta(minutes=planned_minutes)
            span.actual_start = start_dt or span.start_dt
            span.actual_end = end_dt or span.end_dt
            if (span.actual_start, span.actual_end) != (span.start_dt, span.end_dt):
                # The item now sits where it really happened, at its real times (the day view and lists show it
                # in the blocks it touched); the original plan stays on the record for statistics.
                if span.planned_start is None:
                    span.planned_start, span.planned_end = span.start_dt, span.end_dt
                span.start_dt, span.end_dt = span.actual_start, span.actual_end
            if started not in (None, "") and (finished not in (None, "") or duration not in (None, "")) and not guessed:
                span.time_source = "reported"
            elif start_dt or end_dt:
                span.time_source = "estimated"
            else:
                span.time_source = "planned"
        self.pt._persist(span)
        self._capture_context(span)
        result = f"Marked {span.title} {st.value}"
        if span.actual_start and st != SpanStatus.SKIPPED:
            result += f" ({format_clock(span.actual_start)} – {format_clock(span.actual_end)}, {span.time_source})"
            from thirties_core.said_or_estimated import which_times  # which times were the user's (said_or_estimated.py)
            result += which_times(span.actual_start, span.actual_end, said_start, said_end, guessed)
        said_end =finished not in (None, "") or (started not in (None, "") and duration not in (None, ""))
        credited = ""
        # a tick in the app's own controls gives the click as the end: when it was ticked, not a reported finish,
        # so it is never an overrun counted as time on the item
        if (st in (SpanStatus.DONE, SpanStatus.PARTIAL) and said_end and not guessed and not self.pt.by_hand
                and span.end_dt > planned_end):
            from thirties_core.project_pieces import credit_overrun  # the user kept going: progress, not a miss
            credited = credit_overrun(self, span, planned_end)
        if not span.task_id and span.category in (SpanCategory.TASK, SpanCategory.ACTIVITY):
            same = self._exact_task(span.title)  # scheduled without its link, but worded exactly as a list item
            if same is not None:
                span.task_id = same.id
                self.pt._persist(span)
        kind = self.kind_of(span)
        writer = self._writer()
        child = (self._today_child(span.title, span.task_id, writer)
                 if st in (SpanStatus.DONE, SpanStatus.SKIPPED) else None)
        if span.task_id:
            task = next((t for t in self.s.tasks if t.id == span.task_id), None)
            if st == SpanStatus.DONE and (self._routine_of(span.title) is not None
                                          or (task is not None and task.list_role == "routine")):
                # a routine note is a template: the day's ticks go on Today's copy, never into the routine
                self._tick_on_today(span.title, on_plan=True)
                if self._db:
                    self._db.record_task_completed(span.task_id, self.pt.day_plan.target_date)
            elif st == SpanStatus.DONE and task and kind == ONGOING and not for_good:
                result += " " + self._worked_on(task, on_plan=True)  # a session: the list item stays open
            elif st == SpanStatus.DONE and task:
                result += " " + self._complete_backlog_task(task, for_good, on_plan=True)
            elif st == SpanStatus.SKIPPED:  # only the user's own skip of a planned item counts (put_offs.py)
                from thirties_core import put_offs
                count = put_offs.record_skip(self.pt, self._db, span, span.task_id, put_off_counts(kind))
                said = put_offs.count_words(count or 0)
                result += f"; it has now been {said}" if said else ""
        elif st == SpanStatus.DONE and kind == ONGOING and not for_good:
            result += " (a session on it; it carries on)"
        elif st == SpanStatus.DONE:  # not on any list (a routine's extra step, a meal): its Today line is ticked too
            self._tick_on_today(span.title, on_plan=True)
        if st == SpanStatus.DONE and child is not None and not self._tick_problems:
            self._close_today_parent(child, writer)
        if st == SpanStatus.DONE and kind == ONCE:
            self._settle_copies(span)
        # --- skipped for today, it leaves today's list too (leave_today.py) ---
        if st == SpanStatus.SKIPPED:
            if child is not None:
                if self._mark_skipped_today_child(child, writer):
                    self._close_today_parent(child, writer)
            else:
                from thirties_core.leave_today import after_skip
                result += after_skip(self.pt, span)
        # --- end skipped for today ---
        return result + session + "." + (f" {credited}" if credited else "")

    def _settle_copies(self, span: EventSpan) -> None:
        """A one-off done is done: its other copies on the day's plan whose time has passed (an earlier session
        that didn't happen as planned, then planned again) are settled as unknown, not left "not marked yet" all
        day. Copies still ahead stay: those are the user's to keep or take off."""
        now = self.pt._now()
        for other in self.pt.day_plan.spans:
            same = (span.task_id and other.task_id == span.task_id) or \
                other.title.strip().lower() == span.title.strip().lower()
            if other.id != span.id and same and other.status == SpanStatus.PLANNED and other.end_dt <= now:
                other.status = SpanStatus.UNKNOWN
                self.pt._persist(other)

    def _capture_context(self, span: EventSpan) -> None:
        """B7: what surrounded the outcome, kept as it is now (the plan changes later). Never blocks the outcome."""
        if self._db is None:
            return
        try:
            from thirties_core.day_times import night_sleep, wake_time
            from thirties_core.outcome_context import OutcomeContextStore
            plan = self.pt.day_plan
            history = self._db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_start)
            bed = night_sleep(plan, history)
            OutcomeContextStore(self._db).record(plan, span, self.pt._now(), wake_time(plan, history),
                                                 bed.start_dt if bed else None)
        except Exception as e:
            logger.warning("Couldn't capture the outcome's context: %s", e)

    def log_day_times(self, woke: Any = None, slept: Any = None, work_started: Any = None, work_ended: Any = None,
                      estimated: Any = False, replan: Any = False, **_: Any) -> str:
        """B6: actual wake, sleep and work times, on the day's Sleep and Work (thirties_core.day_times)."""
        # the rest of the day follows work's new times only with ``replan``; without it nothing else moves
        from thirties_core.day_times import DayTimesError, record_day_times
        plan = self.pt.day_plan
        history = self._db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_end) if self._db else None
        guessed = str(estimated).strip().lower() in ("true", "1", "yes")
        from thirties_core.day_times import replan_after_work, work_span  # the day follows work
        work = work_span(plan)
        before = work.as_happened() if work is not None else None
        work_was = (before.start_dt, before.end_dt) if before is not None else None
        # --- times said relative to now ("got up an hour ago"): Python works them out (relative_times.py) ---
        from thirties_core.relative_times import day_times
        said_now = day_times(self.pt, {"woke": woke, "slept": slept, "work_started": work_started,
                                       "work_ended": work_ended})
        woke, slept, work_started, work_ended = (said_now[k] for k in ("woke", "slept", "work_started", "work_ended"))
        # --- end times said relative to now ---
        try:
            changed, said = record_day_times(plan, self.pt._now(), woke=woke, slept=slept, work_started=work_started,
                                             work_ended=work_ended, source="estimated" if guessed else "reported",
                                             history=history)
        except DayTimesError as e:
            raise ToolError(str(e))
        for span in changed:
            self.pt._persist(span)
            if plan.get_span(span.id) is None and span.overlaps(plan.day_start, plan.day_end):
                plan.spans.append(span)  # a late wake now reaches into this day: its morning isn't open time
                plan.spans.sort(key=lambda s: s.start_dt.timestamp())
        if woke not in (None, "") and self._db is not None:  # up before sunrise: the day begins there
            from thirties_core.day_edges import set_reach
            set_reach(self._db, plan)
        replanned = ""
        if work is not None and work_was is not None and work in changed:
            replanned = replan_after_work(self.pt, work, work_was, work_started not in (None, ""),
                                          work_ended not in (None, ""), replan=_as_flag(replan))
            if _as_flag(replan):  # after its own lines: they're part of the replan, a later offer isn't
                from thirties_core.replanned import mark
                mark(self._db, self.pt._now())
        return "Recorded: " + ", ".join(said) + "." + (f" {replanned}" if replanned else "")

    def log_energy(self, level: Any, note: str = "", **_: Any) -> str:
        try:
            value = int(str(level).strip())
        except ValueError:
            raise ToolError("level must be a number from 1 (drained) to 5 (great).")
        self.s.energy.record(value, at=self.pt._now(), note=note)
        return f"Noted energy {max(1, min(5, value))}/5."

    def review_day(self, **_: Any) -> str:
        plan = self.pt.day_plan
        now = self.pt._now()
        pending = unreviewed_spans(plan.spans, now, plan.reaches_from)
        if not pending:
            return "Everything that has ended so far has an outcome recorded."
        lines = [f"- {format_clock(s.start_dt)} – {format_clock(s.end_dt)}: {s.title} id={s.id}" for s in pending]
        out = "No outcome recorded yet for:\n" + "\n".join(lines)
        ctx = self._kind_context()
        tasks = [s for s in pending if s.task_id and self.carries(s, ctx)]
        if tasks and self.pt.scheduler:
            tomorrow = plan.target_date + timedelta(days=1)
            next_plan, _ = self.pt.scheduler.build_day_plan(tomorrow)
            proposals = []
            for s in tasks:
                need = s.duration_minutes
                slot = next(((a, b) for a, b in self.pt.open_windows_for(next_plan)
                             if (b - a).total_seconds() // 60 >= need), None)
                if slot:
                    proposals.append(f"- {s.title}: tomorrow {format_clock(slot[0])} ({format_duration(need)}), "
                                     "or back to the backlog")
                else:
                    proposals.append(f"- {s.title}: no {format_duration(need)} gap tomorrow; back to the backlog")
            out += "\nIf unfinished, suggested rollover:\n" + "\n".join(proposals)
        return out

    # --- rollover: yesterday's unfinished items, as one proposal ---

    def rollover_plan(self) -> List[Dict[str, Any]]:
        """Yesterday's one-off items that ended with no outcome and haven't gone moot, each placed today: at the
        same time if that's open and still ahead, else in the first open stretch after that time long enough, else
        the first one at all (10-27: a 9 PM item was offered at 3); no start if nothing fits."""
        from datetime import datetime as _dt
        today = self._today()
        if self.pt.day_plan.target_date != today:
            return []
        yesterday = self.pt.plan_for(today - timedelta(days=1))
        now = self.pt._now()
        ctx = self._kind_context()
        done_ids = self._db.completed_since(today - timedelta(days=1)) if self._db else set()
        done_titles = {s.title.strip().lower() for p in (yesterday, self.pt.day_plan) for s in p.spans
                       if s.status == SpanStatus.DONE}
        pending = [s for s in unreviewed_spans(yesterday.spans, now, yesterday.reaches_from)
                   if self._carries_over(s, ctx) and not self.pt._is_fixed(s)
                   and s.task_id not in done_ids and s.title.strip().lower() not in done_titles]  # done another way
        floor = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0) + timedelta(minutes=30)
        windows = [(max(a, floor), b) for a, b in self.pt.open_windows() if b > floor]
        plan = []
        for s in pending:
            need = timedelta(minutes=max(30, s.duration_minutes))
            same = _dt.combine(today, s.start_dt.timetz())
            slot = next(((a, b) for a, b in windows if a <= same and same + need <= b), None)
            start = same if slot else None
            if slot is None:
                slot = next(((a, b) for a, b in windows if b > same and b - max(a, thirty_ceil(same)) >= need), None)
                start = max(slot[0], thirty_ceil(same)) if slot else None
            if slot is None:
                slot = next(((a, b) for a, b in windows if b - a >= need), None)
                start = slot[0] if slot else None
            if slot:
                i = windows.index(slot)
                windows[i:i + 1] = [w for w in ((slot[0], start), (start + need, slot[1])) if w[1] - w[0] >= timedelta(minutes=30)]
            plan.append({"span_id": s.id, "title": s.title, "minutes": int(need.total_seconds() // 60),
                         "start": start.isoformat() if start else None})
        return plan

    def _carries_over(self, span: EventSpan, ctx: Optional[Dict[str, Any]] = None) -> bool:
        """Only one-off things carry over: daily things (routines and their steps, meals) and time on a
        project ("Garden app dev", a backlog's time) come round again anyway (kinds.rolls_over; 10-18, 10-27, 10-30)."""
        if span.title.strip().lower() in self.routines.daily_titles():  # routines happen again by themselves
            return False
        return self.carries(span, ctx)

    def _rollover_key(self) -> str:
        return f"rollover:{self._today().isoformat()}"

    def today_carryover(self) -> Dict[str, List[str]]:
        """For the morning: what's still open on the Today note ("keep"), and pressing list items that aren't on it
        yet ("add": now, or due within two days; at most three)."""
        from thirties_core.backlog import DONE_HIDES_DAYS
        from thirties_core.today import note_items, with_done
        note = self._today_note()
        if note is None:
            return {"keep": [], "add": []}
        done = self._db.completed_since(self._today() - timedelta(days=DONE_HIDES_DAYS)) if self._db else set()
        routine = {n["title"].strip().lower() for n in self._routines()}
        routine |= {text.lower() for n in self._routines() for text, _ in note_items(n)}
        from thirties_core.step_times import key as _step_key  # a step by name, without a leading time
        routine |= {_step_key(text) for n in self._routines() for text, _ in note_items(n)}
        routine |= self.routines.daily_titles()  # ones without steps and extra steps don't carry over either
        done_on_plan = {t.lower() for t in self._done_on_plan(note)}
        ctx = self._kind_context()
        recent = [self._plan_peek(self._today() - timedelta(days=1)), self._plan_peek(self._today())]
        self.settle_moot(recent[0], ctx=ctx)
        moot = {s.title.strip().lower() for p in recent for s in p.spans if s.status == SpanStatus.UNKNOWN}
        keep = [text for text, ticked in with_done(note, done, self._db) if not ticked and text.lower() not in routine
                and text.lower() not in done_on_plan and text.lower() not in moot
                and self.carries(text, ctx)]  # never daily things, project time or a line that only says what to do
        from thirties_core.today import group_items
        children = {c.lower() for k in keep for c in (group_items(note, k) or [])}
        keep = [k for k in keep if k.lower() not in children]  # 11-05: a group and each of its steps, as five lines
        on = {k.lower() for k in keep}
        today = self._today()
        from thirties_core.day_proposal import _guess_check
        guessed = _guess_check(self._db)  # "now" only as the sorter's guess isn't pressing

        def pressing(t: TaskItem) -> bool:
            if t.someday or t.id.startswith("media:") or t.list_role in ("today", "routine", "reference") \
                    or not self.carries(t, ctx):
                return False
            if t.due:
                try:
                    return (date.fromisoformat(t.due) - today).days <= 2
                except ValueError:
                    return False
            return t.urgency == "now" and not guessed(t)
        add = [t.id for t in self.s.tasks if pressing(t) and t.title.lower() not in on][:3]
        return {"keep": keep, "add": add}

    def _done_on_plan(self, today: Dict[str, Any], day: Optional[date] = None) -> List[str]:
        """Open top-level lines on the Today note whose item is done on yesterday's or today's plan (10-25: an item
        done the evening before was offered again because its line was never ticked)."""
        from thirties_core.today import note_items
        day = day or self._today()
        recent = [self.pt.plan_for(day - timedelta(days=1)), self.pt.plan_for(day)]
        titles = {s.title.strip().lower() for p in recent for s in p.spans if s.status == SpanStatus.DONE}
        return [text for text, ticked in note_items(today) if not ticked and text.lower() in titles
                and re.search(r"^-\s*\[ \]\s*" + re.escape(text) + r"\s*$", today.get("body") or "", re.M)]

    def _home_list_for_unhomed(self, roles: Dict[str, Any], notes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Where Python's fallback homes an ad-hoc task or offline unhomed Today line: only a drop box explicitly set
        to cover everything, since Python can't know which notebook the thing belongs to."""
        from thirties_core.placement_lists import DropBoxScopes, Placement
        scopes = DropBoxScopes(self._db).all() if self._db is not None else {}
        return Placement(notes, roles, scopes=scopes).dropbox_for()

    def unhomed_today_lines(self) -> List[str]:
        """Open user-typed lines currently on Today that have no copy on any other list yet.
        Skips routines, lines already homed/linked, and app-placed ephemeral activities today."""
        if self._db is None:
            return []
        today = self._today_note()
        if today is None:
            return []
        from thirties_core.lists import ListCatalog
        from thirties_core.today import TodayLinks, note_items, notes_with_role
        roles = ListCatalog(self._db).roles()
        notes = self._joplin_notes()
        daily = self.routines.daily_titles() | {
            n["title"].strip().lower() for n in notes_with_role(roles, notes, "routine")
        }
        other_open = {
            t.title.strip().lower() for t in self.s.tasks
            if t.parent_note_id != today["id"] and getattr(t, "list_role", "") != "today"
        }
        for n in notes:
            nid = n.get("id")
            if not nid or nid == today["id"] or (roles.get(nid) or {}).get("role") in ("today", "routine", "ignore"):
                continue
            for t_text, ticked in note_items(n):
                if not ticked:
                    other_open.add(t_text.strip().lower())
        tasks_by_id = {t.id: t for t in self.s.tasks if getattr(t, "list_role", "") != "today"}
        links = TodayLinks(self._db)
        added_today: set = set()
        try:
            import json
            raw_added = self._db.get_sync_meta(f"today_added:{self._today().isoformat()}") or "[]"
            added_today = {str(t).strip().lower() for t in json.loads(raw_added)}
        except (ValueError, TypeError):
            added_today = set()
        ephemeral_today = {
            s.title.strip().lower() for s in getattr(self.pt.day_plan, "spans", ())
            if not s.task_id and s.category in (SpanCategory.ACTIVITY, SpanCategory.WORK, SpanCategory.SLEEP)
        }
        out: List[str] = []
        for text, ticked in note_items(today):
            if ticked:
                continue
            low = text.strip().lower()
            if not low or low in daily or low in other_open or low in added_today or low in ephemeral_today:
                continue
            link = links.home_of(text)
            if link and link.get("home_id") in tasks_by_id:
                continue
            out.append(text.strip())
        return out

    def file_unhomed_to_dropbox(self, day: Optional[date] = None) -> str:
        """Offline fallback: move remaining unhomed Today lines onto a drop box set to cover everything; with none,
        they stay on Today."""
        writer = self._writer()
        if writer is None or self._db is None or not writer.allowed or not self._joplin_up():
            return ""
        today = self._today_note()
        if today is None:
            return ""
        from thirties_core.lists import ListCatalog
        from thirties_core.today import TodayLinks, note_items
        day = day or self._today()
        roles, notes = ListCatalog(self._db).roles(), self._joplin_notes()
        dest = self._home_list_for_unhomed(roles, notes)
        if dest is None:
            return ""
        from thirties_core import if_time
        from thirties_core.if_time_days import key as _if_key
        todays = if_time.for_today(self, today, day)  # under If there's time today: it stays there
        unhomed = [t for t in self.unhomed_today_lines() if _if_key(t) not in todays]
        if not unhomed:
            return ""
        until = {"valid_until": self.valid_until(day)}
        dest_existing = {t.strip().lower() for t, ticked in note_items(dest) if not ticked}
        removes: List[Dict[str, Any]] = []
        done: List[str] = []
        links = TodayLinks(self._db)
        from thirties_core.joplin_engine import item_id as _item_id
        from thirties_core.models import TaskItem as _TaskItem
        for text in unhomed:
            if text.strip().lower() not in dest_existing:
                state, _msg = writer.submit({**until, "op": "add_task", "note_id": dest["id"], "title": text})
                if state != "done":
                    continue
                dest_existing.add(text.strip().lower())
                self.s.tasks.append(_TaskItem(
                    id=_item_id(dest["id"], text), source_notebook="", title=text, is_checkbox_item=True,
                    parent_note_id=dest["id"], parent_note_title=str(dest.get("title") or "Drop Box"),
                    list_role="dropbox",
                ))
            removes.append({"title": text, "state": "open"})
            self.s.tasks = [t for t in self.s.tasks if not (t.parent_note_id == today["id"] and t.title == text)]
            links.unlink(text)
            done.append(f"moved {text} from {today['title']} to {dest['title']}")
        if removes:
            writer.submit({**until, "op": "today_reset", "note_id": today["id"], "title": today["title"],
                           "removes": removes, "clear_only": []})
        return "; ".join(done)

    def start_the_day(self, day: Optional[date] = None, *, keep_unhomed: bool = False) -> str:
        """Each morning, before the proposal: routine notes start unticked (if the user allows it) and the Today
        note drops what was ticked off (the record keeps it). It runs once per day, at sunrise or before the first
        write to Today for that day, whichever is first (10-30: planned at 6:32 on a dark morning, the group
        written then was taken off at sunrise as "yesterday's").
        When ``keep_unhomed`` is True (an online turn is about to run), unhomed lines typed directly on Today stay
        untouched so the assistant sees them first and decides where to file them. When False (offline fallback),
        unhomed lines are filed to Drop Box only (never an arbitrary list). Returns what was done, for the log."""
        from thirties_core.lists import ListCatalog
        from thirties_core.today import notes_with_role
        writer = self._writer()
        if writer is None or self._db is None or not writer.allowed:
            return ""
        day = day or self._today()
        key = f"day_started:{day.isoformat()}"
        if self._db.get_sync_meta(key) == "done":
            return ""
        from thirties_core.carry import settle
        from thirties_core import if_time
        from thirties_core.if_time_days import key as _if_key
        # put under If there's time for this day already: those lines stay, a copy elsewhere on the note goes as ever
        todays = if_time.for_today(self, self._today_note(), day)

        def not_todays(text: str) -> Dict[str, Any]:
            return {"outside": if_time.HEADING} if _if_key(text) in todays else {}
        leftovers = settle(self, day)  # before anything changes: what the morning asks about (carry.py)
        if not self._joplin_up():
            # Never queued: delivered later it would wipe ticks made since. Tried again while Joplin is closed.
            self._db.set_sync_meta(key, "pending")
            return ""
        self._db.set_sync_meta(key, "done")
        roles, notes = ListCatalog(self._db).roles(), self._joplin_notes()
        until = {"valid_until": self.valid_until(day)}  # this morning's housekeeping is for this day only
        done = []
        if getattr(self.pt.scheduler.config.joplin, "reset_routines", True):
            for note in notes_with_role(roles, notes, "routine"):
                if re.search(r"^\s*-\s*\[[xX]\]", note.get("body") or "", re.M):
                    writer.submit({**until, "op": "untick_all", "note_id": note["id"], "title": note["title"]})
                    done.append(f"unticked {note['title']}")
        today = self._today_note()
        removes: List[Dict[str, Any]] = []  # the morning's change to Today, written once at the end
        clear_only: List[str] = []
        to_file: List[str] = []
        if today:
            from thirties_core.today import TodayLinks as _Links, note_items as _items
            _links = _Links(self._db)
            _daily = self.routines.daily_titles() | {n["title"].strip().lower()
                                                     for n in notes_with_role(roles, notes, "routine")}
            ticked_now = [t for t, ticked in _items(today) if ticked]

            def kept_elsewhere(text: str) -> bool:
                """Its record lives on: a home list item it's linked to, or a daily thing (done means today)."""
                return bool(_links.home_of(text)) or text.strip().lower() in _daily
        if today:
            from thirties_core.today import group_items
            mine = self.routines.on_today_for(day)  # put on for this day already (Joplin was closed till now)
            elsewhere = {text.lower() for text, _, _, under in if_time.lines(today) if not under}
            for note in notes_with_role(roles, notes, "routine"):  # routines never carry over: yesterday's group goes
                if group_items(today, note["title"]) is not None and note["title"].strip().lower() not in mine and not (
                        _if_key(note["title"]) in todays and note["title"].strip().lower() not in elsewhere):
                    removes.append({"title": note["title"].strip(), **not_todays(note["title"])})
                    done.append(f"took yesterday's {note['title']} off {today['title']}")
            daily = self.routines.daily_titles() - mine - {
                n["title"].strip().lower() for n in notes_with_role(roles, notes, "routine")}
            # yesterday's Lunch and a routine's extra steps happen again: they don't stay
            done_lines = set(self._done_on_plan(today, day))  # those go below
            for text, ticked, top, under in if_time.lines(today):
                if top and not ticked and text.lower() in daily and text not in done_lines \
                        and not (under and _if_key(text) in todays):
                    removes.append({"title": text, "state": "open", "top": True,
                                    **(if_time.SECTION if under else not_todays(text))})
                    if _if_key(text) not in todays:
                        self.s.tasks = [t for t in self.s.tasks
                                        if not (t.parent_note_id == today["id"] and t.title == text)]
                    done.append(f"took yesterday's {text} off {today['title']}")
        if today:  # done on the plan is done, even where its line was never ticked
            for text in self._done_on_plan(today, day):
                if kept_elsewhere(text):
                    removes.append({"title": text})
                    done.append(f"took {text} (done) off {today['title']}")
                elif text in ticked_now:
                    pass  # ticked already: it is filed in the next step
                else:  # only on Today: ticked, then filed into Done, so the record is in Joplin too
                    writer.submit({**until, "op": "complete", "is_checkbox_item": True, "note_id": today["id"],
                                   "title": text})
                    to_file.append(text)
        if today:  # yesterday's leftovers wait on their own lists, or are filed onto Dropbox/a list before Today resets
            from thirties_core.today import TodayLinks, note_items
            handled = {t.lower() for t in self._done_on_plan(today, day)} | self.routines.daily_titles() | {
                n["title"].strip().lower() for n in notes_with_role(roles, notes, "routine")}
            open_now = {t for t, ticked, _, under in if_time.lines(today)
                        if not ticked and not (under and _if_key(t) in todays)}
            links = TodayLinks(self._db)
            unhomed = set(leftovers.get("unhomed_today", []))
            dest = None if keep_unhomed else (self._home_list_for_unhomed(roles, notes) if unhomed else None)
            dest_existing = ({t.strip().lower() for t, ticked in note_items(dest) if not ticked}
                             if dest is not None else set())
            under_it = list(leftovers.get("under_if_time") or [])  # of these, the line under the heading, no other copy
            for text in leftovers.get("off_today", []):
                if text.lower() in handled or text.lower() in getattr(self, "_adding", set()) or text not in open_now:
                    continue
                taking = {"title": text, "state": "open", **not_todays(text)}
                if text in under_it:
                    under_it.remove(text)
                    if _if_key(text) in todays:
                        continue  # put there again since, for today
                    taking.update(top=True, **if_time.SECTION)
                if text in unhomed:
                    if keep_unhomed or dest is None:
                        continue  # online turn: assistant sees it first; offline without Drop Box: never drop or guess a list
                    if text.strip().lower() not in dest_existing:
                        state, _msg = writer.submit({**until, "op": "add_task", "note_id": dest["id"], "title": text})
                        if state != "done":
                            continue  # keep on Today if filing didn't land
                        dest_existing.add(text.strip().lower())
                        from thirties_core.joplin_engine import item_id as _item_id
                        from thirties_core.models import TaskItem as _TaskItem
                        self.s.tasks.append(_TaskItem(
                            id=_item_id(dest["id"], text), source_notebook="", title=text, is_checkbox_item=True,
                            parent_note_id=dest["id"], parent_note_title=str(dest.get("title") or "Drop Box"),
                            list_role="dropbox",
                        ))
                    removes.append(taking)
                    if _if_key(text) not in todays:
                        self.s.tasks = [t for t in self.s.tasks
                                        if not (t.parent_note_id == today["id"] and t.title == text)]
                        links.unlink(text)
                    done.append(f"moved {text} from {today['title']} to {dest['title']}")
                    continue
                removes.append(taking)
                if _if_key(text) not in todays:
                    self.s.tasks = [t for t in self.s.tasks
                                    if not (t.parent_note_id == today["id"] and t.title == text)]
                    links.unlink(text)
                done.append(f"took {text} off {today['title']} (left from before)")
        if today:
            # what's ticked: kept on its home list (or a daily thing), it's simply cleared; only on Today, it's filed
            # into Done first, and a line whose filing doesn't land stays where it is: nothing vanishes
            for text in ticked_now:
                if kept_elsewhere(text):
                    clear_only.append(text)
                elif text not in to_file:
                    to_file.append(text)
            if getattr(writer.cfg, "file_done", True):
                from thirties_core.done_log import file_done_op
                for text in to_file:
                    writer.submit({**until, **file_done_op(today["id"], text, today.get("title", ""),
                                                           day - timedelta(days=1))})  # done the day before
                    done.append(f"filed {text} from {today['title']} into Done")
            if removes or clear_only:  # the rest of the morning's change to Today: one version-checked write
                writer.submit({**until, "op": "today_reset", "note_id": today["id"], "title": today["title"],
                               "removes": removes, "clear_only": clear_only})
                if clear_only:
                    done.append(f"cleared what was done from {today['title']}")
        if today:  # what was planned ahead for this day reaches Today now, never before (O2)
            from thirties_core.day_lists import onto_today
            done += onto_today(self, day)
            if_time.line_days(self, self._today_note(), day)  # read as the reset left it: what's gone is noted as gone
        return "; ".join(done)

    def valid_until(self, day: Optional[date] = None) -> str:
        """When a change to Today made for ``day`` stops making sense: the end of that diurnal day (a queued
        change for one day never runs on the next)."""
        day = day or self._today()
        plan = getattr(self.pt, "day_plan", None)
        if plan is not None and plan.target_date == day:
            end = plan.day_end
        else:
            end = datetime.now().astimezone() + timedelta(hours=18)
        return end.astimezone().isoformat()

    @property
    def before(self):
        from thirties_core.before_today import BeforeToday
        return BeforeToday(self)

    def rollover_proposal(self, **_: Any) -> str:
        """The leftovers' notice (_rollover_notice), then the one question about items missed several days running
        (backoff.py): one line each, asked once, answered in Before today or the chat (still_want)."""
        text = self._rollover_notice()
        if self._db is None:
            return text
        from thirties_core.backoff import MissStreaks, question_lines
        streaks = MissStreaks(self._db)
        still = streaks.to_ask()
        from thirties_core.break_down import morning_question  # breaking it down is offered too
        question = morning_question(self, still, _short)
        if not question:
            return text
        streaks.mark_asked([r["title"] for r in still], self._today())
        if text.startswith("Nothing from yesterday"):
            return question
        return text.rstrip() + "\n" + question

    def _rollover_notice(self) -> str:
        """The morning's proposal for what's left from before (carry.py, before_today.py; 11-06: it takes effect
        by itself). Each one-off with no outcome gets Python's first guess, a natural horizon; a Keep for today
        goes on today's schedule now, the others wait at their horizon. The morning model may revise it
        (propose_leftovers), proposing drops; a drop is applied by itself once the day is over. Returns a short
        notice of what was done; the one question is only for what doesn't fit today. Never again per item."""
        import json
        from thirties_core.carry import OpenPool, default_when, mark_asked, settle, still_unknown
        if self._db is None:
            return "Nothing from yesterday is waiting: everything has an outcome or simply ended."
        day = self._today()
        left = settle(self, day)
        # --- what's on today's list with no time gets one; a full day moves its lowest item on (full_day.py) ---
        from thirties_core.full_day import settle_loose
        moved_on = settle_loose(self)
        list_overflow: List[Dict[str, Any]] = []
        # --- end today's list gets its times ---
        ask = still_unknown(self, day, left["ask"])
        spread = "".join(f"\n{_short(r['title'])}: {r['why']}." for r in left.get("respread", []))  # ongoing time moved
        spread += "".join(f"\n{line}" for line in moved_on)
        if left.get("deadlines_moved"):  # a repeating deadline that passed: its next one, its work planned back
            from thirties_core.deadlines import moved_text
            spread += "\n" + moved_text(left["deadlines_moved"], day, short=_short)
        try:  # pins let go because their item is on no list any more: said once
            from thirties_core.horizons import HorizonPlanner
            planner = HorizonPlanner(self.pt)
            planner.tidy_pins()
            lost = planner.lost_pins_text()
            spread += ("\n" + lost) if lost else ""
        except Exception as e:
            logger.warning("Couldn't tidy the plan's pins: %s", e)
        if not ask:
            if list_overflow:
                from thirties_core.carry import notice_text
                return notice_text(0, 0, 0, [_short(o["title"]) for o in list_overflow]) + spread
            if spread:
                return spread.strip()
            return "Nothing from yesterday is waiting: everything has an outcome or simply ended."
        mark_asked(self._db, ask, day)  # proposed now: never again
        week_start = getattr(self.pt.scheduler.config.general, "week_start", "mon") if self.pt.scheduler else "mon"
        by_title = {i["title"].lower(): i for i in left.get("pool_items", [])}
        keep = []
        for t in ask:
            item = by_title.get(t.lower()) or {"title": t, "task_id": "", "horizon": "week", "due": ""}
            when = default_when(item.get("horizon", "week"), item.get("due", ""), day, week_start)
            if item.get("start"):  # the day replanning found for it (replan.py) wins over the horizon's window
                when = {"when": item.get("when") or when.get("when", ""), "start": item["start"], "end": item["end"]}
            # --- its day and time are over: no day by itself, it's asked about (past_one_offs.py) ---
            if item.get("unknown"):
                when = {"when": item.get("when") or "not marked yet", "start": "", "end": ""}
            # --- end no day by itself ---
            keep.append({**item, **when, "why": item.get("why", ""), "proposed_on": day.isoformat()})
        from thirties_core.past_one_offs import record_offered  # offered once, never again
        record_offered(self._db, ask, day)
        OpenPool(self._db).add(keep, day - timedelta(days=1))
        placed, overflow = self.before.place_today(keep)  # today's Keeps are on the schedule now
        overflow += list_overflow
        self._db.set_sync_meta(self._rollover_key(), json.dumps({
            "plan": [], "today": {"keep": [], "add": []}, "asked": ask, "state": "offered",
            "leftovers": {"keep": keep, "drop": []}, "overflow": [o["title"] for o in overflow],
            "offered_at": self.pt._now().isoformat()}))
        return self.leftover_notice() + spread

    def leftover_notice(self) -> str:
        """The morning's word on the leftovers, as Python says it (the model says it in its own words)."""
        # --- from the plan as it stands, never from the windows the items were kept for (leftover_facts.py) ---
        from thirties_core.leftover_facts import notice
        return notice(self)
        # --- end from the plan ---

    def leftover_brief(self) -> str:
        """For the morning model: each leftover as proposed, with what it carries, and what doesn't fit today."""
        import json
        raw = self._db.get_sync_meta(self._rollover_key()) if self._db else None
        data = json.loads(raw) if raw else {}
        lo = data.get("leftovers") or {}
        from thirties_core.deadlines import estimates_wanted
        wanted = estimates_wanted(self)
        ask = ("WORK TO ESTIMATE (a deadline that repeats; how much work it needs isn't known, so one session holds "
               "its place): " + ", ".join(_short(t) for t in wanted) + ". Estimate each and save it with "
               "set_item_facts (effort, effort_is_estimate=true), unless the user says.") if wanted else ""
        if not lo.get("keep") and not lo.get("drop"):
            return ask
        tasks = {t.id: t for t in self.s.tasks}
        lines = []
        from thirties_core import leftover_facts  # where each one is now, on the plan (leftover_facts.py)
        now_facts = leftover_facts.facts(self)
        where = leftover_facts.where_now(now_facts)
        for k in lo.get("keep", []):
            t = tasks.get(k.get("task_id") or "")
            facts = [f"kept: {where.get(k['title'].lower()) or k.get('when')}"] + ([f"due {t.due[:10]}"] if t is not None and t.due else []) + (
                [f"urgency {t.urgency}"] if t is not None and t.urgency else []) + (
                [f"list {t.parent_note_title}"] if t is not None and t.parent_note_title else ["no list"]) + (
                ["DOESN'T FIT TODAY"] if k["title"] in data.get("overflow", [])
                and leftover_facts.span_of(self.pt.day_plan, k) is None else [])
            # --- what it carries: planned at a time on a past day, whose time, home, kind, offers, dates ---
            from thirties_core.past_one_offs import line as carried
            facts = (["NOT MARKED YET: no day given; in the one question"] if k.get("unknown") else facts[:1]) \
                + facts[1:] + carried(k.get("facts") or {}, self._today())
            # --- end what it carries ---
            from thirties_core.item_path import named  # a nested list item with its parents
            lines.append(f"- {named(tasks, k['title'], k.get('task_id'), 200)} ({'; '.join(facts)})")
        lines += [f"- {d['title']} (proposed drop: {d.get('why') or 'no reason given'})" for d in lo.get("drop", [])]
        lines += [f"- {e['title']} (ended: {e.get('why') or 'its day is over'})" for e in lo.get("end", [])]
        from thirties_core.past_one_offs import RULE as past_rule  # a one-time thing whose day is over
        # --- the coming week's holidays, as facts: whether an item has to be done before one is the model's call ---
        from thirties_core.holidays import ahead_text
        holidays = ahead_text(self.pt, self._today())
        ask = "\n".join(x for x in (holidays, ask) if x)
        # --- end holidays ---
        return ("LEFTOVERS FROM BEFORE (unmarked: status unknown; Python's first guess, already in effect; where each "
                "one is now):\n" + "\n".join(lines) + "\n" + past_rule + "\nAS THE PLAN STANDS NOW "
                + leftover_facts.for_model(now_facts, names=False) + ("\n" + ask if ask else ""))

    def propose_leftovers(self, keep: Any = None, drop: Any = None, end: Any = None, unknown: Any = None,
                          **_: Any) -> str:
        """The model's version of the morning's leftover proposal: each item kept at a natural horizon (Python
        works out the days) or dropped. Kept items wait there at once; drops wait for the user's yes."""
        import json
        from thirties_core.carry import OpenPool, resolve_when
        raw = self._db.get_sync_meta(self._rollover_key()) if self._db else None
        data = json.loads(raw) if raw else {}
        pending = (data.get("leftovers") or {}).get("keep", []) + (data.get("leftovers") or {}).get("drop", [])
        if not pending:
            raise ToolError("There's no leftover proposal this morning.")
        by_title = {p["title"].lower(): p for p in pending}

        def find(name: Any) -> Dict[str, Any]:
            low = str(name or "").strip().lower()
            hit = by_title.get(low) or next((p for t, p in by_title.items() if low and (low in t or t in low)), None)
            if hit is None:
                raise ToolError(f"'{name}' isn't one of this morning's leftovers: " +
                                ", ".join(p["title"] for p in pending) + ".")
            return hit
        week_start = getattr(self.pt.scheduler.config.general, "week_start", "mon") if self.pt.scheduler else "mon"
        day, new_keep, new_drop, seen = self._today(), [], [], set()
        held_unknown = []
        for k in (keep if isinstance(keep, list) else []):
            k = k if isinstance(k, dict) else {"item": k, "when": "this week"}
            item = find(k.get("item") or k.get("title"))
            # --- a one-off whose own time is over is kept only as a task; otherwise unknown, no day ---
            from thirties_core.due_today import must_stay as _due
            from thirties_core.past_one_offs import keeps, past_one_off
            from thirties_core.occasion_helper import STILL_NEEDED, agrees
            facts = item.get("facts") or {}
            from thirties_core.past_one_offs import named_by_user
            if not _due(self.pt, item["title"], item.get("task_id") or None, item.get("due")) \
                    and not named_by_user(self, item) and (
                    not keeps(facts, day, k.get("kind"))
                    or (past_one_off(facts, day) and not agrees(self, item, day, STILL_NEEDED))):  # both agree
                held_unknown.append({**item, "when": "not marked yet", "start": "", "end": "", "unknown": True,
                                     "pending_drop": False})
                seen.add(item["title"].lower())
                continue
            # --- end kept only as a task ---
            try:
                window = resolve_when(k.get("when") or "this week", day, week_start)
            except ValueError as e:
                raise ToolError(f"{item['title']}: {e}")
            # --- due today: Thirties' own proposal keeps it today, overdue too (due_today.py) ---
            from thirties_core.due_today import must_stay
            if must_stay(self.pt, item["title"], item.get("task_id") or None, item.get("due")):
                window = resolve_when("today", day, week_start)
            # --- end due today ---
            # --- unmarked is unknown: today only on the user's word (carry.not_today_unasked) ---
            from thirties_core.carry import not_today_unasked
            window = not_today_unasked(self, item, window, day)
            # --- end unmarked is unknown ---
            # --- tomorrow only on the user's word: otherwise a later day this week, by fit (not_today.py) ---
            from thirties_core.not_today import window_unasked
            window = window_unasked(self.pt, window, item["title"])
            # --- end tomorrow ---
            # --- a holiday only on the user's word: otherwise the next day with room (holidays.py) ---
            from thirties_core.holidays import off_holiday
            window = off_holiday(self.pt, window, item["title"])
            # --- end holiday ---
            new_keep.append({**item, **window, "why": str(k.get("why") or ""), "pending_drop": False,
                             "unknown": False})
            seen.add(item["title"].lower())
        # --- ended (its day is over: not carried, never done) or left unknown (asked about, no day) ---
        new_end, new_unknown = [], held_unknown
        for e in (end if isinstance(end, list) else []):
            e = e if isinstance(e, dict) else {"item": e}
            item = find(e.get("item") or e.get("title"))
            from thirties_core.due_today import deadline_words, held_due
            held = held_due(self.pt, item["title"], item.get("task_id") or None, item.get("due"))
            if held is not None:
                raise ToolError(f"{item['title']} is {deadline_words(held, day)}: keep it today, not ended.")
            # --- only an event whose own time is over ends; a task, or no or an unsure kind, stays unknown ---
            from thirties_core.past_one_offs import ends
            from thirties_core.occasion_helper import OCCASION_PASSED, agrees
            if ends(item.get("facts") or {}, day, e.get("kind")) and agrees(self, item, day, OCCASION_PASSED):
                new_end.append({**item, "why": str(e.get("why") or "its day is over"), "pending_drop": False,
                                "ended_as": "event"})
            else:
                new_unknown.append({**item, "when": "not marked yet", "start": "", "end": "", "unknown": True,
                                    "pending_drop": False})
            seen.add(item["title"].lower())
            # --- end only an event ends ---
        for u in (unknown if isinstance(unknown, list) else []):
            u = u if isinstance(u, dict) else {"item": u}
            item = find(u.get("item") or u.get("title"))
            new_unknown.append({**item, "when": "not marked yet", "start": "", "end": "", "unknown": True,
                                "pending_drop": False})
            seen.add(item["title"].lower())
        # --- end ended or unknown ---
        for d in (drop if isinstance(drop, list) else []):
            d = d if isinstance(d, dict) else {"item": d}
            item = find(d.get("item") or d.get("title"))
            # --- due today: never proposed for dropping by Thirties, overdue too (due_today.py) ---
            from thirties_core.due_today import deadline_words, held_due
            held = held_due(self.pt, item["title"], item.get("task_id") or None, item.get("due"))
            if held is not None:
                raise ToolError(f"{item['title']} is {deadline_words(held, day)}: keep it today, not as a drop.")
            # --- end due today ---
            new_drop.append({**item, "why": str(d.get("why") or ""), "pending_drop": True})
            seen.add(item["title"].lower())
        missing = [p["title"] for p in pending if p["title"].lower() not in seen]
        if missing:
            raise ToolError("Say what to do with each one; missing: " + ", ".join(missing) + ".")
        pool = OpenPool(self._db)
        for d in new_drop:
            d["proposed_on"] = day.isoformat()
        pool.add(new_keep + new_drop + new_unknown, day - timedelta(days=1))
        recs = pool.all()
        for r in new_drop + new_unknown + new_end + [k for k in new_keep if k["end"] > day.isoformat()
                                                     or k["start"] > day.isoformat()]:
            rec = recs.get(r["title"].lower())
            if rec is not None and rec.get("slot"):
                self.before.take_off_today(rec)  # not today's any more: its slot goes
        placed, overflow = self.before.place_today([recs.get(k["title"].lower(), k) for k in new_keep])
        for k in new_keep:
            self._someday_in_joplin(recs.get(k["title"].lower(), k), k.get("when") == "someday")
        # --- ended now: archived, off Today by the guarded path, never ticked (past_one_offs.end_now) ---
        if new_end:
            from thirties_core.past_one_offs import end_now
            end_now(self, new_end, day)
        ended = [e for e in (data.get("leftovers") or {}).get("end", [])
                 if e["title"].lower() not in seen] + new_end
        # --- end ended now ---
        data["leftovers"] = {"keep": new_keep + new_unknown, "drop": new_drop, "end": ended}
        data["overflow"] = [o["title"] for o in overflow]
        self._db.set_sync_meta(self._rollover_key(), json.dumps(data))
        # --- what's in effect, read from the plan after these placements (leftover_facts.py) ---
        from thirties_core.leftover_facts import tool_result
        return tool_result(self)
        # --- end in effect ---

    def apply_rollover(self, skip: Any = None, **_: Any) -> str:
        """Apply the last rollover proposal; items in ``skip`` (titles or words) go back to the lists (and off the
        Today note)."""
        import json
        from thirties_core.today import TodayLinks
        raw = self._db.get_sync_meta(self._rollover_key()) if self._db else None
        if not raw:
            raise ToolError("There's no rollover proposal for today; ask for one first.")
        data = json.loads(raw)
        if data.get("state") == "applied":
            return "Yesterday's items were already rolled over."
        if "leftovers" in data or (not data.get("plan") and not (data.get("today") or {}).get("keep")
                                   and not (data.get("today") or {}).get("add")):
            dropped = self._drop_leftovers((data.get("leftovers") or {}).get("drop", []))
            from thirties_core.carry import OpenPool  # a yes accepts the rest as they stand: settled, not re-offered
            for k in (data.get("leftovers") or {}).get("keep", []):
                OpenPool(self._db).set(k["title"], settled=True, placed_by="user")
            self._db.set_sync_meta(self._rollover_key(), json.dumps({**data, "state": "applied"}))
            return (("Dropped: " + ", ".join(_short(t) for t in dropped) + ". " if dropped else "") +
                    "The rest wait where proposed.")  # copy-madlibs T3-009, T3-010
        skip_words = _stem_words(" ".join(skip) if isinstance(skip, list) else str(skip or ""))

        def skipped(title: str) -> bool:
            return bool(skip_words & _stem_words(title))
        from datetime import datetime as _dt
        yesterday = (self._today() - timedelta(days=1)).isoformat()
        moved, back = [], []
        for p in data["plan"]:
            if p["start"] and not skipped(p["title"]):
                start = _dt.fromisoformat(p["start"])
                out = self.pt.execute("update_event", {"event": p["span_id"], "day": yesterday, "to_day": "today",
                                                       "start": format_clock(start)})
                if not out.startswith(NOT_DONE_PREFIX):
                    moved.append(f"{format_clock(start)} – {p['title']}")
                    continue
            self.pt.execute("log_outcome", {"event": p["span_id"], "day": yesterday, "status": "skipped"})
            back.append(p["title"])
        carry = data.get("today") or {"keep": [], "add": []}
        homeless, dropped = [], []
        note = self._today_note() if carry["keep"] else None
        writer = self._writer() if note else None
        for title in carry["keep"]:
            if not skipped(title) or writer is None:
                continue
            writer.submit({"op": "remove", "note_id": note["id"], "title": title})
            self.s.tasks = [t for t in self.s.tasks if not (t.parent_note_id == note["id"] and t.title == title)]
            links = TodayLinks(self._db)
            (dropped if links.home_of(title) else homeless).append(title)
            links.unlink(title)
        tasks = {t.id: t for t in self.s.tasks}
        add = [tasks[t].title for t in carry["add"] if t in tasks and not skipped(tasks[t].title)]
        try:
            added = self.add_to_today(add) if add else ""
        except ToolError as e:  # the plan part is done already: say why the list part isn't
            added = f"(Couldn't put {', '.join(add)} on today's list: {e})"
        self._db.set_sync_meta(self._rollover_key(), json.dumps({**data, "state": "applied"}))
        parts = []
        if moved:
            parts.append("Rolled into today:\n" + "\n".join(f"- {m}" for m in moved))
        if back or dropped:
            parts.append("Back to your lists: " + ", ".join(back + dropped) + ".")
        if added:
            parts.append(added)
        if homeless:
            parts.append("Off today's list, with no other list to go back to: " + ", ".join(homeless)
                         + ". Want me to put " + ("it" if len(homeless) == 1 else "them") + " on one of your lists, "
                         "or let " + ("it" if len(homeless) == 1 else "them") + " go?")
        return "\n".join(parts) or "Today's list stays as it is."

    def place_leftover(self, item: str = "", horizon: str = "", **_: Any) -> str:
        """The user moved a leftover: to a natural horizon (today, tomorrow, this weekend, before friday, next
        month, someday) or dropped. Their word stands."""
        from thirties_core.carry import OpenPool, resolve_when
        text = str(horizon or "").strip().lower()
        pool = OpenPool(self._db) if self._db is not None else None
        if pool is None:
            raise ToolError("There's nothing waiting here.")
        if text in ("drop", "dropped", "let it go", "forget it"):
            rec = pool.place(str(item), "dropped")
            if rec is None:
                raise ToolError(f"'{item}' isn't waiting from an earlier day.")
            self._drop_leftovers([rec])
            return f"Dropped {rec['title']} (it stays on its own list)."
        week_start = getattr(self.pt.scheduler.config.general, "week_start", "mon") if self.pt.scheduler else "mon"
        try:
            window = resolve_when({"week": "this week", "deadline": "this month"}.get(text, text), self._today(),
                                  week_start)
        except ValueError as e:
            raise ToolError(str(e))
        # --- tomorrow only on the user's word: otherwise a later day this week, by fit (not_today.py) ---
        from thirties_core.not_today import window_unasked
        window = window_unasked(self.pt, window, str(item))
        # --- end tomorrow ---
        # --- a holiday only on the user's word: the model's own pick goes to the next day with room (holidays.py) ---
        from thirties_core.holidays import off_holiday
        window = off_holiday(self.pt, window, str(item), given=self.pt.user_message is None)
        # --- end holiday ---
        h = "someday" if window["when"] == "someday" else ("today" if window["end"] == self._today().isoformat()
                                                            else "window")
        # --- due today: it leaves today only on a clear word, which the answer names (due_today.py) ---
        from thirties_core.due_today import window_check
        waiting = pool.all().get(str(item).strip().lower()) or {}
        due = window_check(self.pt, waiting.get("title") or str(item), waiting.get("task_id") or None, window,
                           waiting.get("due")) if waiting else ""
        # --- end due today ---
        rec = pool.place(str(item), h, window)
        if rec is None:
            raise ToolError(f"'{item}' isn't waiting from an earlier day. To plan it, add it to the plan instead.")
        if h == "today":  # on today's plan, or on today's list without a time; the answer says which (before_today.py)
            return self.before.place_asked_today(rec)
        if rec.get("slot"):
            self.before.take_off_today(rec)  # not today's any more
        self._someday_in_joplin(rec, h == "someday")
        return f"{rec['title']}: {window['when']}.{due}"

    def _drop_leftovers(self, items: List[Dict[str, Any]]) -> List[str]:
        """A drop means "stop rolling it over" (decided 11-11): Thirties records that, and the item's home list in
        Joplin is never touched; the normal planning can pick the item up again. Only its copy on the Today note
        goes, and only when it has a home list to stay on. Ticking and filing happen only on an explicit archive
        (_archive_in_joplin)."""
        from thirties_core.carry import OpenPool
        from thirties_core.done_log import FILED_ROLES
        from thirties_core.today import TodayLinks, note_items
        titles = [i["title"] for i in items]
        if not titles or self._db is None:
            return []
        pool = OpenPool(self._db)
        recs = pool.all()
        for t in titles:
            if recs.get(t.lower()) is not None:
                pool.place(t, "dropped")
        note, writer = self._today_note(), self._writer()
        if note is None or writer is None or not getattr(writer, "allowed", True):
            return titles
        open_today = {x for x, ticked in note_items(note) if not ticked}
        links = TodayLinks(self._db)
        for t in titles:
            if t not in open_today:
                continue
            has_home = links.home_of(t) is not None or any(
                x.title.strip().lower() == t.strip().lower() and x.list_role in FILED_ROLES for x in self.s.tasks)
            if not has_home:
                continue  # it's only on Today: it stays there, so nothing is lost
            writer.submit({"op": "remove", "note_id": note["id"], "title": t})  # its Today copy, not the item
            self.s.tasks = [x for x in self.s.tasks if not (x.parent_note_id == note["id"] and x.title == t)]
            links.unlink(t)
        return titles

    def _archive_in_joplin(self, items: List[Dict[str, Any]], drop_asked: bool = False) -> List[str]:
        """An explicit archive ("delete it", "archive it", "I'm never doing that"): the item is ticked and filed in
        the month's Dropped note beside the Done notes, with the reason, from its home list (or from Today, when
        that's its only place). Undrop puts it back where it was. ``drop_asked``: the user's own drop of a leftover
        (Before today's drop action) is the ask, whatever words came with it (write_guard.py)."""
        from thirties_core.carry import OpenPool
        from thirties_core.done_log import FILED_ROLES, file_dropped_op
        from thirties_core.today import TodayLinks, note_items
        titles = [i["title"] for i in items]
        writer = self._writer()
        if not titles or self._db is None or writer is None or not getattr(writer, "allowed", True):
            return []
        pool = OpenPool(self._db)
        recs = pool.all()
        note = self._today_note()
        open_today = {x for x, ticked in note_items(note) if not ticked} if note is not None else set()
        links = TodayLinks(self._db)
        done = []
        for t in titles:
            rec = recs.get(t.lower()) or {"title": t}
            if rec.get("filed_key"):
                continue  # filed already
            link = links.home_of(t)
            home_id = rec.get("task_id") or (link or {}).get("home_id") or ""
            home = next((x for x in self.s.tasks if x.id == home_id and x.list_role in FILED_ROLES), None) or \
                next((x for x in self.s.tasks if x.title.strip().lower() == t.strip().lower()
                      and x.list_role in FILED_ROLES and not x.id.startswith("media:")), None)
            op = None
            if home is not None:
                op = file_dropped_op(home.parent_note_id, home.title, home.parent_note_title or "", self._today(),
                                     0, rec.get("why") or "")
            elif note is not None and t in open_today:
                op = file_dropped_op(note["id"], t, note.get("title", ""), self._today(), 0, rec.get("why") or "")
            if op is not None:
                if drop_asked:
                    op["_drop_asked"] = True
                status, _ = writer.submit(op)
                if status in ("done", "queued"):
                    pool.set(t, filed_key=op["key"])
                    self.s.tasks = [x for x in self.s.tasks if not (home is not None and x.id == home.id)]
                    done.append(t)
                else:
                    continue  # not filed: nothing else about it is written, so its Today line stays too
            if note is not None and t in open_today and (op is None or op["note_id"] != note["id"]):
                writer.submit({"op": "remove", "note_id": note["id"], "title": t})  # its Today copy
                self.s.tasks = [x for x in self.s.tasks if not (x.parent_note_id == note["id"] and x.title == t)]
                links.unlink(t)
        return done

    def _someday_in_joplin(self, rec: Dict[str, Any], someday: bool) -> None:
        """Where the list already has a someday section, an item's place there follows its horizon (11-06): put
        to someday, it moves under that section; taken off someday, it moves back to the top. No new sections."""
        writer = self._writer()
        task = next((t for t in self.s.tasks if rec.get("task_id") and t.id == rec["task_id"]), None)
        if writer is None or task is None or task.list_role == "today" or bool(task.someday) == someday:
            return
        if someday:
            names = [n.lower() for n in getattr(self.pt.scheduler.config.joplin, "someday_sections", [])] \
                if self.pt.scheduler else []
            note = next((n for n in self._joplin_notes() if n["id"] == task.parent_note_id), None)
            from thirties_core.note_ops import _headings
            heading = next((h for h in _headings((note or {}).get("body") or "") if h.lower() in names), None)
            if heading is None:
                return
            writer.submit({"op": "move", "note_id": task.parent_note_id, "title": task.title, "section": heading,
                           "open_only": True})
        else:
            writer.submit({"op": "move", "note_id": task.parent_note_id, "title": task.title, "section": "",
                           "open_only": True})

    def set_item_note(self, item: str = "", note: str = "", **_: Any) -> str:
        """A description the user gives an item (11-06): in Thirties' records, by the item's id when it's on a list
        (so it follows the item), else by its wording."""
        from thirties_core.titles import ItemNotes, title_of
        if self._db is None:
            raise ToolError("Notes can't be kept here.")
        task = self._exact_task(str(item)) or next((t for t in self.s.tasks if t.id == str(item)), None)
        span = next((s for s in self.pt.day_plan.spans if s.id == str(item) or s.title.strip().lower()
                     == str(item).strip().lower()), None)
        title = task.title if task is not None else (span.title if span is not None else str(item))
        ItemNotes(self._db).set(note, task.id if task is not None else (span.task_id if span is not None and
                                                                          span.task_id else ""), title)
        return f"Noted for {title_of(title)}." if str(note).strip() else f"Cleared the note on {title_of(title)}."

    def _undrop_in_joplin(self, rec: Dict[str, Any]) -> str:
        """An applied drop taken back: the item goes back to its list, where it was, open again."""
        writer = self._writer()
        if not rec.get("filed_key") or writer is None:
            return ""
        status, msg = writer.submit({"op": "unfile_dropped", "key": rec["filed_key"], "title": rec["title"]})
        if status in ("done", "queued"):
            from thirties_core.carry import OpenPool
            OpenPool(self._db).set(rec["title"], filed_key="")
            return ""
        return f"(couldn't put it back in Joplin: {msg})"

    def rollover_pending(self) -> bool:
        """A proposal was offered today and not yet applied or declined."""
        import json
        raw = self._db.get_sync_meta(self._rollover_key()) if self._db else None
        if not raw:
            return False
        data = json.loads(raw)
        if data.get("state") != "offered":
            return False
        offered = data.get("offered_at")  # a morning offer left unanswered doesn't catch a "yes" at night
        return not offered or self.pt._now() - datetime.fromisoformat(offered) < timedelta(hours=4)

    def decline_rollover(self) -> None:
        import json
        raw = self._db.get_sync_meta(self._rollover_key()) if self._db else None
        if raw:
            self._db.set_sync_meta(self._rollover_key(), json.dumps({**json.loads(raw), "state": "declined"}))

    # --- memory & profile ---

    def remember(self, note: str, **_: Any) -> str:
        if not str(note or "").strip():
            raise ToolError("The note is empty.")
        saved = self.s.memory.add(str(note))
        return f"Remembered: {saved.text} (note id {saved.id})."

    def forget(self, note_id: str, **_: Any) -> str:
        if not self.s.memory.forget(str(note_id)):
            raise ToolError(f"No memory note with id '{note_id}'.")
        return f"Forgot note {note_id}."

    def update_profile(self, section: str, text: str, replace: Any = False, **_: Any) -> str:
        name = next((s for s in self.s.profile.sections() if s.lower() == str(section).strip().lower()), None)
        if name is None:
            name = next((s for s in PROFILE_SECTIONS if str(section).strip().lower() in s.lower()), None)
        if name is None:
            raise ToolError(f"Unknown profile section '{section}'. Sections: {', '.join(PROFILE_SECTIONS)}.")
        from thirties_core.goals import GOAL_SECTIONS, dated, stamp_new_lines
        if str(replace).strip().lower() in ("true", "1", "yes"):
            content = str(text)
            if name in GOAL_SECTIONS:  # goals carry the day they were last known current (A7)
                content = stamp_new_lines(self.s.profile.sections().get(name, ""), content, self._today())
            self.s.profile.set_section(name, content)
            return f"Rewrote the '{name}' section of the profile."
        self.s.profile.append(name, dated(str(text), self._today()) if name in GOAL_SECTIONS else str(text))
        return f"Added to '{name}' in the profile."

    def check_goal(self, goal: str, state: str = "current", **_: Any) -> str:
        """A7: the user's answer about a stale goal: still current (dated today), done or dropped (taken out)."""
        from thirties_core.goals import check_goal
        try:
            section, content, said = check_goal(self.s.profile.sections(), str(goal), str(state), self._today())
        except ValueError as e:
            raise ToolError(str(e))
        self.s.profile.set_section(section, content)
        return said

    # --- history ---

    def _summarize_finished(self) -> None:
        try:
            self.s.conversations.summarize_finished(self._today())
        except Exception as e:
            logger.warning("Summarizing conversations failed: %s", e)

    def search_history(self, query: str, **_: Any) -> str:
        self._summarize_finished()
        hits = self.s.conversations.search(str(query))
        if not hits:
            return f"Nothing in past conversations mentions '{query}'."
        return "Matches:\n" + "\n".join(
            f"- {h['date']} ({h['role']}, conversation {h['conversation_id']}): {h['text'][:200]}" for h in hits)

    def list_conversations(self, from_day: Any = None, to_day: Any = None, **_: Any) -> str:
        today = self._today()
        start = parse_day(from_day, today) if from_day else today - timedelta(days=7)
        end = parse_day(to_day, today) if to_day else today
        self._summarize_finished()
        convs = self.s.conversations.between(start, end)
        if not convs:
            return "No conversations in that range."
        return "\n".join(f"- {c.plan_date.isoformat()} id={c.id}: {c.title or '(untitled)'} "
                         f"({c.user_turns} messages){' — ' + c.summary if c.summary else ''}" for c in convs)

    def read_conversation(self, conversation_id: str, **_: Any) -> str:
        conv = self.s.conversations.get(str(conversation_id))
        if conv is None:
            raise ToolError(f"No conversation with id '{conversation_id}'.")
        lines = [f"{m['role']}: {m.get('content', '')}" for m in conv.messages if m.get("role") in ("user", "assistant")]
        return f"Conversation from {conv.plan_date.isoformat()}:\n" + "\n".join(lines[-40:])

    # --- statistics & backlog ---

    def statistics_facts(self, days: int = 60) -> List[str]:
        if not self.pt.scheduler:
            return []
        now = self.pt._now()
        db = self.pt.scheduler.state_db
        spans = db.get_spans_between(now - timedelta(days=days), now + timedelta(days=1))
        ctx = self._kind_context()
        deferred = sorted(((t.title, t.deferred_count) for t in self.s.tasks if t.deferred_count >= 2
                           and put_off_counts(self.kind_of(t, ctx))), key=lambda x: -x[1])
        facts = fact_lines(spans, now, self.s.energy.entries(since=now - timedelta(days=days)), deferred)
        kinds: Dict[tuple, str] = {}  # one reading per item, not per session (this runs for every prompt)

        def ongoing(s: EventSpan) -> bool:
            key = (s.title.strip().lower(), s.task_id)
            if key not in kinds:
                kinds[key] = self.kind_of(s, ctx)
            return kinds[key] == ONGOING
        facts += session_lines(spans, ongoing)
        from thirties_core.day_times import day_time_facts
        facts += day_time_facts(spans)
        note = self.capacity_note()
        return ([note] if note else []) + facts

    def _history(self, days: int = 90):
        now = self.pt._now()
        return self.pt.scheduler.state_db.get_spans_between(now - timedelta(days=days), now + timedelta(days=1)), now

    def typical_duration(self, title: str) -> Optional[int]:
        """Minutes this kind of thing really takes the user (reliable times only), or None if unknown."""
        if not self.pt.scheduler:
            return None
        from thirties_core.stats import typical_minutes
        spans, _ = self._history()
        return typical_minutes(spans, title)

    def capacity_note(self) -> str:
        """A heads-up when today's plan is well beyond what the user usually gets through; else ''."""
        if not self.pt.scheduler:
            return ""
        from thirties_core.stats import daily_capacity_minutes, planned_minutes
        spans, now = self._history(60)
        capacity = daily_capacity_minutes([s for s in spans if s.start_dt.date() < self.pt.day_plan.target_date], now)
        planned = planned_minutes(self.pt.day_plan.active_spans())
        if capacity is None or planned < capacity * 1.25 or planned - capacity < 60:
            return ""
        return (f"Heads-up: about {format_duration(planned)} of activities are planned for this day; on a good day "
                f"you get through about {format_duration(capacity)}.")

    def get_statistics(self, days: Any = 60, **_: Any) -> str:
        try:
            n = int(str(days))
        except ValueError:
            n = 60
        facts = self.statistics_facts(n)
        return "\n".join(f"- {f}" for f in facts) if facts else "Not enough history yet for statistics."

    def week_overview(self, start_day: Any = None, days: Any = 7, **_: Any) -> str:
        if not self.pt.scheduler:
            raise ToolError("No schedule store available.")
        today = self._today()
        first = parse_day(start_day, today) if start_day else today
        try:
            count = max(1, min(14, int(str(days))))
        except ValueError:
            count = 7
        lines = []
        for offset in range(count):
            d = first + timedelta(days=offset)
            plan = d == self.pt.day_plan.target_date and self.pt.day_plan or self.pt.scheduler.build_day_plan(d)[0]
            items = [s for s in plan.spans_in_view() if not s.is_envelope and not s.tentative]
            done = sum(1 for s in items if s.status == SpanStatus.DONE)
            work = next((s for s in plan.active_spans() if s.category == SpanCategory.WORK), None)
            free = sum((b - a).total_seconds() for a, b in self.pt.open_windows_for(plan)
                       if (b - a).total_seconds() >= 1800 and a.hour >= 6) / 3600
            head = f"{d.strftime('%a %b %d')}: " + (f"work {format_clock(work.start_dt)}–{format_clock(work.end_dt)}; "
                                                    if work else "no work; ")
            head += f"{len(items)} planned" + (f", {done} done" if done else "") + f"; ~{free:.0f}h free"
            if items:
                head += " — " + ", ".join(s.title for s in items[:6]) + ("…" if len(items) > 6 else "")
            lines.append(head)
        return "\n".join(lines)

    # --- weather ---

    def _weather(self):
        if not self.pt.scheduler:
            return None
        from thirties_core.weather import weather_for
        return weather_for(self.pt.scheduler.config, self._db)

    def weather_facts(self) -> List[str]:
        """The rest of the day being planned (all of it, for another day)."""
        weather = self._weather()
        if weather is None:
            return []
        plan, now = self.pt.day_plan, self.pt._now()
        start = max(now, plan.begins) if plan.holds(now) else plan.begins
        sleep = next((s.start_dt for s in plan.active_spans() if s.is_envelope and s.category.value == "sleep"
                      and s.start_dt > start), plan.day_end)
        try:
            return weather.facts(start, sleep)
        except Exception as e:
            logger.info("No weather: %s", e)
            return []

    def weather_warning(self, span) -> Optional[str]:
        """'rain likely (70%) around 6 PM' when an outdoor-sounding item lands in bad weather, else None."""
        from thirties_core.weather import OUTDOOR_RE
        if not OUTDOOR_RE.search(span.title):
            return None
        weather = self._weather()
        try:
            return weather.bad_for_outdoors(span.start_dt, span.end_dt) if weather else None
        except Exception:
            return None

    def get_weather(self, **_: Any) -> str:
        facts = self.weather_facts()
        return "\n".join(facts) if facts else "No forecast available right now."

    def match_backlog(self, text: str, **_: Any) -> str:
        """Is the thing the user wants to schedule already on their lists? Decided here, not guessed."""
        ranked = rank_tasks(self.s.tasks, str(text), limit=6)
        same = [t for t in ranked if backlog_match(str(text), t) == "same"]
        similar = [t for t in ranked if backlog_match(str(text), t) == "similar"]
        if same:
            t = same[0]
            return f"Same task: {describe_task(t)}. Schedule it with this task_id."
        if similar:
            return ("No exact match; these are only similar and may be different things (ask the user, in your own "
                    "words, whether they mean one of them or something new):\n"
                    + "\n".join(f"- {describe_task(t)}" for t in similar[:3]))
        return "Nothing on the lists matches: treat it as a new item."

    def search_backlog(self, query: str, **_: Any) -> str:
        found = rank_tasks(self.s.tasks, str(query))
        if not found:
            return f"No backlog tasks match '{query}'."
        return "\n".join(f"- {describe_task(t)}" for t in found)

    # --- reminders and check-ins ---

    def reminder_due(self, date: Any = None, time: Any = None) -> "datetime":
        """When a reminder is due, from a day ('Saturday', 'next week') and a time ('3 PM', 'in 2 hours')."""
        from datetime import datetime as _dt, time as _time
        now = self.pt._now()
        time_text = str(time or "").strip().lower()
        m = re.match(r"^in\s+(.+)$", time_text)
        if m:
            return now + timedelta(minutes=parse_duration_minutes(m.group(1)))
        day_text = str(date or "").strip().lower()
        if day_text in ("next week", "next wk"):
            target = self._today() + timedelta(days=7 - self._today().weekday())
        else:
            target = parse_day(day_text or "today", self._today())
        if time_text:
            from thirties_core.clock import parse_clock
            t = parse_clock(time_text)
        elif target == self._today():  # "sometime today": a couple of hours from now, on the half hour
            soon = now + timedelta(hours=2)
            return soon.replace(minute=0 if soon.minute < 30 else 30, second=0, microsecond=0)
        else:
            t = _time(9, 0)
        due = _dt.combine(target, t, tzinfo=self.pt.day_plan.day_start.tzinfo)
        if not day_text and due <= now:
            due += timedelta(days=1)
        return due

    def set_reminder(self, text: str, date: Any = None, time: Any = None, ping_only: Any = False,
                     task_id: str = "", details: str = "", **_: Any) -> str:
        from thirties_core.day_lists import explicit_ping
        if self.s.reminders is None:
            raise ToolError("Reminders aren't available here.")
        try:
            due = self.reminder_due(date, time)
        except (ClockError, ValueError) as e:
            raise ToolError(f"I couldn't read when: {e}")
        if due <= self.pt._now():
            raise ToolError(f"{format_clock(due)} on {due.strftime('%A')} has already passed.")
        when = f"{due.strftime('%A, %B %d')} at {format_clock(due)}"
        if str(ping_only).strip().lower() in ("true", "1", "yes") and explicit_ping(self.pt.user_message):
            rem = self.s.reminders.add(due, str(text))
            self._reminder_details(details, "", rem.text)  # the ping says them too (background.reminders)
            return f"Ping set for {when}: {rem.text} (id {rem.id})."
        # A thing to do (B5; 10-23: a reminder for a task should be trackable to completion): it goes on the plan,
        # linked to its list item if it is one, as a short item alongside whatever's there if the block is taken.
        # A bare ping is only for one asked for in those words. On a later day it reaches that day's list that morning.
        args = {"title": str(text).strip(), "start": format_clock(due), "duration": "15 min",
                "day": due.date().isoformat()}
        task = self._exact_task(str(task_id)) if str(task_id or "").strip() else None
        if task is not None and not task.id.startswith("media:"):
            args.update(category="task", task_id=task.id)
        out = self.pt.execute("add_event", args)
        if out.startswith(NOT_DONE_PREFIX):
            out = self.pt.execute("add_event", {**args, "alongside": True})
        if out.startswith(NOT_DONE_PREFIX):
            raise ToolError(out[len(NOT_DONE_PREFIX):].lstrip(": "))
        span_id = re.search(r"\[id (\w+)\]", out).group(1)
        listed = " and on today's list" if "also added to today's list" in out else ""
        if due.date() == self._today() and not listed:
            try:
                listed = " and on today's list" if self.add_to_today(
                    [task.title if task is not None else str(text).strip()]).startswith("Added") else ""
            except ToolError:
                pass
        rem = self.s.reminders.add(due, str(text), span_id=span_id)
        self._reminder_details(details, task.id if task is not None else "", str(text).strip())
        return f"On the plan for {when}{listed}, with a ping when it's time: {rem.text} (item id {span_id})."

    def _reminder_details(self, details: Any, task_id: str, title: str) -> None:
        """A reminder's details are the item's description (titles.ItemNotes), so the ping, the start notice and
        the app all show them."""
        if str(details or "").strip() and self._db is not None:
            from thirties_core.titles import ItemNotes
            ItemNotes(self._db).set(str(details).strip(), task_id, title)

    def list_reminders(self, **_: Any) -> str:
        pending = self.s.reminders.pending() if self.s.reminders else []
        if not pending:
            return "No upcoming reminders."
        tz = self.pt.day_plan.day_start.tzinfo
        return "\n".join(f"- {r.due.astimezone(tz).strftime('%a %b %d')} {format_clock(r.due.astimezone(tz))}: "
                         f"{r.text} (id {r.id})" for r in pending)

    def cancel_reminder(self, reminder: str, **_: Any) -> str:
        pending = self.s.reminders.pending() if self.s.reminders else []
        q = {_stem(w) for w in _words(str(reminder))}
        found = [r for r in pending if r.id == str(reminder).strip()] or \
            [r for r in pending if q and q <= {_stem(w) for w in _words(r.text)}] or \
            [r for r in pending if q & {_stem(w) for w in _words(r.text)}]
        if len(found) != 1:
            raise ToolError("Which reminder? " + (self.list_reminders() if pending else "There are none."))
        self.s.reminders.set_state(found[0].id, "cancelled")
        return f"Cancelled the reminder: {found[0].text}."

    def mute_checkins(self, event: Any = None, until: Any = None, **_: Any) -> str:
        if self.s.mutes is None:
            raise ToolError("Check-ins aren't available here.")
        now = self.pt._now()
        span = self.pt._find_span(event) if event not in (None, "") else None
        if until in (None, ""):
            end = now + timedelta(days=2) if span else self.pt.day_plan.day_end
        elif str(until).strip().lower() == "tomorrow":
            end = self.pt.day_plan.day_end
        else:
            end = self.pt._end(until, now)
        self.s.mutes.mute(end, span.id if span else "")
        if span:
            return (f"I won't ask about {span.title} again; say \"ask about {span.title} again\" to turn that back "
                    "on.")
        return (f"Check-ins paused until {format_clock(end)}" + (" tomorrow" if end.date() > now.date() else "")
                + "; say \"resume check-ins\" to turn them back on.")

    def unmute_checkins(self, event: Any = None, **_: Any) -> str:
        if self.s.mutes is None:
            raise ToolError("Check-ins aren't available here.")
        now = self.pt._now()
        span = self.pt._find_span(event) if event not in (None, "") else None
        ended = self.s.mutes.unmute(now, span.id if span else None)
        if span:
            return f"I'll ask about {span.title} again." if ended else f"Check-ins about {span.title} weren't off."
        return "Check-ins are back on." if ended else "Check-ins weren't paused."

    def checkins_paused(self) -> str:
        """A quiet line for the app while every check-in is paused: "Check-ins paused until 6:30 AM"."""
        if self.s.mutes is None:
            return ""
        now = self.pt._now()
        until = self.s.mutes.paused_until(now)
        if until is None:
            return ""
        until = until.astimezone(now.tzinfo)  # stored in UTC: said in the user's own time
        return f"Check-ins paused until {format_clock(until)}" + (" tomorrow" if until.date() > now.date() else "")

    def set_urgency(self, task: str, urgency: str = "", due: Any = None, **_: Any) -> str:
        from thirties_core.lists import URGENCIES, ListCatalog, urgency_label
        found = self._exact_task(str(task))
        if found is None:
            raise self._no_exact_match(str(task))
        if self._db is None:
            raise ToolError("Urgency can't be saved here.")
        due_day = parse_day(str(due), self._today()) if due not in (None, "") else None
        urgency = str(urgency or "").strip().lower() or ("now" if due_day and (due_day - self._today()).days <= 1
                                                          else "soon" if due_day else "")
        if urgency not in URGENCIES:
            raise ToolError("urgency must be 'now', 'soon', 'whenever' or 'someday'.")
        ListCatalog(self._db).set_urgency(found.id, urgency, due_day, note_id=found.parent_note_id or found.id,
                                          title=found.title, source="user")
        from thirties_core.deadlines import restart_series
        restart_series(self._db, found.id, due_day)  # a repeating deadline goes on from the user's new date
        found.urgency, found.due, found.someday = urgency, due_day.isoformat() if due_day else "", urgency == "someday"
        return f"Noted: '{found.title}' is {urgency_label(found)}."

    def handlers(self) -> Dict[str, Any]:
        return {
            "log_outcome": self.log_outcome,
            "log_energy": self.log_energy,
            "log_day_times": self.log_day_times,
            "review_day": self.review_day,
            "remember": self.remember,
            "forget": self.forget,
            "update_profile": self.update_profile,
            "check_goal": self.check_goal,
            "search_history": self.search_history,
            "list_conversations": self.list_conversations,
            "read_conversation": self.read_conversation,
            "get_statistics": self.get_statistics,
            "search_backlog": self.search_backlog,
            "add_task": self.add_task,
            "match_backlog": self.match_backlog,
            "get_weather": self.get_weather,
            "rollover_proposal": self.rollover_proposal,
            "apply_rollover": self.apply_rollover,
            "place_leftover": self.place_leftover,
            "propose_leftovers": self.propose_leftovers,
            "set_item_note": self.set_item_note,
            "leftover_action": lambda item="", action="", when="", **_: self.before.action(item, action, when),
            "still_want": lambda item="", choice="", **_: self.before.still_want(item, choice),
            "restore_old_drops": lambda put_back=True, item="", **_: self.before.restore_old_drops(put_back, item),
            "set_reminder": self.set_reminder,
            "list_reminders": self.list_reminders,
            "cancel_reminder": self.cancel_reminder,
            "mute_checkins": self.mute_checkins,
            "unmute_checkins": self.unmute_checkins,
            "set_urgency": self.set_urgency,
            "add_to_today": self.add_to_today,
            "if_there_is_time": lambda item="", action="", time=None, **_: __import__(
                "thirties_core.if_time", fromlist=["act"]).act(self, item, action, time),
            "put_routine": self.put_routine,
            "break_down_task": self.break_down_task,
            "week_overview": self.week_overview,
            **self.routines.handlers(),
            **self.proposals.handlers(),
            **horizon_handlers(self),
            "set_sun_notices": self.set_sun_notices,
            "set_reply_extras": self.set_reply_extras,
            "set_calendar_mode": self.set_calendar_mode,
            **self.lists.handlers(),  # list structure, drop box, done items, triage, pencilled in (list_tools.py)
            **__import__("thirties_core.holds", fromlist=["HoldTools"]).HoldTools(self).handlers(),  # holds.py
            **extra_handlers(self),  # beyond the plan (extras.py)
            "work_on_site": lambda on_site=True, day=None, **_: __import__(
                "thirties_core.on_site", fromlist=["tool"]).tool(self.pt, on_site, day),  # on_site.py
            **ProjectTools(self).handlers(),  # projects' parts, epics, estimates, new lists (project_tools.py)
            **__import__("thirties_core.planning_tools", fromlist=["handlers"]).handlers(self.pt),  # planning_tools.py
        }

    @property
    def lists(self):
        from thirties_core.list_tools import ListTools
        return ListTools(self)


__all__ = ["AssistantTools", "Services", "ASSISTANT_TOOL_SPECS", "ASSISTANT_READ_ONLY", "rank_tasks",
           "describe_task", "ToolError", "ClockError"]
