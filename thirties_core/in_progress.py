"""Still doing it: an item the user says is going on, and one that finishes by itself after a length the user gave.

The user says "still in the shower, out in five": the item is marked **in progress**. That is a fact to record, not
a request: noting it never stretches the item, never moves, parks or drops any other item and never changes the
plan (a replan comes only when the user asks for one). It isn't done (starting isn't finishing), it isn't late, and
it isn't skipped; it keeps the times it has on the plan. What is kept is the fact itself: ``last_going`` (the last
time the user said it was going: a known time the activity was occurring, for the log and the statistics) and
``expected_end`` (the end they said, if they said one). A replan comes only from the user's own ask (push_back,
the replan button, redraw and the rest).

A length given with a done-by-itself ask makes it **finish by itself**: at its expected end it's logged done,
with the times the user gave, unless they said otherwise first. That is an ask of the user's, and it moves nothing
either.

The state lives on the item itself, so it syncs with it: ``actual_start`` is when it started, ``actual_end`` stays
empty, and ``time_source`` is ``running`` (in progress) or ``auto_done`` (finishes by itself at its expected
end); the plan it had is kept in ``planned_start`` / ``planned_end``. Logging an outcome ends the state
(log_outcome sets its own time_source).

Other modules call ``start_now`` (the user says they're doing something now, before its time), ``still_doing`` (it
runs long) and ``tick`` (each check: the background service and each turn, via the assistant's settle_moot; it
only finishes what was asked to finish by itself).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import logging

from thirties_core.clock import format_clock
from thirties_core.models import EventSpan, SpanCategory, SpanStatus

if TYPE_CHECKING:
    from thirties_core.plan_tools import PlanTools

logger = logging.getLogger(__name__)

RUNNING, AUTO_DONE = "running", "auto_done"

IN_PROGRESS_TOOL_SPECS: List[Dict[str, Any]] = [{
    "name": "still_doing",
    "description": "The user says something on the plan is going on (\"still in the shower\", \"I'm doing the dishes "
                   "now\", \"not done yet\"): it's in progress, not done. This only notes that it was going; it "
                   "changes nothing on the plan, so the item keeps its times and nothing else moves (a replan "
                   "happens only when the user asks for one). Also for \"mark it done by itself in 3 hours\" "
                   "(auto_done). Never log_outcome for something still going.",
    "parameters": {"event": "The item's id or title.",
                   "until": "When they expect to finish (a clock time), if said.",
                   "length": "How much longer, or how long it takes in all from when it started (e.g. '3 hours'), "
                             "if said.",
                   "auto_done": "true when the user says to mark it done by itself at that time."},
    "required": ["event"],
}]


def is_running(span: EventSpan) -> bool:
    return span.status == SpanStatus.PLANNED and span.time_source in (RUNNING, AUTO_DONE)


def in_progress(plan) -> List[EventSpan]:
    return [s for s in plan.spans if is_running(s)]


def _keep_plan(span: EventSpan) -> None:
    if span.planned_start is None:
        span.planned_start, span.planned_end = span.start_dt, span.end_dt


def _expected_end(tools: "PlanTools", began: datetime, now: datetime, until: Any, length: Any
                  ) -> Optional[datetime]:
    """The end the user said, if they said one (a clock time, or a length from when it began); recorded only."""
    from thirties_core.clock import parse_duration_minutes
    if until not in (None, ""):
        end = tools._end(until, max(began, now - timedelta(hours=12)))
        if end <= now:
            from thirties_core.assistant_tools import ToolError
            raise ToolError(f"{format_clock(end)} has already gone by; when do they expect to finish?")
        return end
    if length not in (None, ""):
        minutes = timedelta(minutes=parse_duration_minutes(length))
        end = began + minutes
        return end if end > now else now + minutes  # "another 20 minutes" said after its start: from now
    return None


# --- done by itself only when the user asked for it (said_for_it.py) ---
def _finish_asked(tools: "PlanTools", auto_done: Any) -> bool:
    """Whether the item is marked done by itself at its end: the caller asked, and during a turn the user's words
    ask for it too ("mark it done after that"). Otherwise it's only in progress, and done when the user says so."""
    wanted = str(auto_done).strip().lower() in ("true", "yes", "1") if isinstance(auto_done, str) else bool(auto_done)
    from thirties_core.said_for_it import auto_done_asked
    return wanted and auto_done_asked(tools)
# --- end done by itself only when asked ---


def _note_going(span: EventSpan, now: datetime, finish: bool, expected: Optional[datetime]) -> None:
    """Record the fact and nothing else: it was going at ``now``, and the end the user expects (if they said one).
    The item keeps its times; no other item is touched."""
    span.time_source = AUTO_DONE if finish or span.time_source == AUTO_DONE else RUNNING  # never undone by saying it again
    span.last_going = now
    if expected is not None:
        span.expected_end = expected
    elif finish and span.expected_end is None:
        span.expected_end = span.end_dt  # done by itself with no end said: at its end on the plan


def still_doing(tools: "PlanTools", event: Any = None, until: Any = None, length: Any = None, auto_done: Any = None,
                **_: Any) -> str:
    """Note that ``event`` is under way: marked in progress, the time recorded, the plan untouched."""
    from thirties_core.assistant_tools import ToolError
    span = tools._find_span(event)
    if span.is_envelope or span.source == "calendar" or span.category not in (SpanCategory.ACTIVITY,
                                                                                 SpanCategory.TASK):
        raise ToolError(f"{span.title} isn't something to mark as in progress.")
    if span.status != SpanStatus.PLANNED:
        raise ToolError(f"{span.title} is already marked {span.status.value}.")
    now = tools._now()
    if span.start_dt > now:
        return start_now(tools, span, until=until, length=length, auto_done=auto_done)
    finish = _finish_asked(tools, auto_done)
    if finish and until in (None, "") and length in (None, ""):
        raise ToolError("Say when it's done by itself: until (a time) or length.")
    _keep_plan(span)
    if span.actual_start is None:
        from thirties_core.relative_times import begun_at  # "since 2", "started an hour ago": as said
        span.actual_start = begun_at(tools, span.title) or span.start_dt
    _note_going(span, now, finish, _expected_end(tools, span.actual_start, now, until, length))
    tools._persist(span)
    return _said(span, finish, started=False)


def start_now(tools: "PlanTools", span: EventSpan, until: Any = None, length: Any = None, auto_done: Any = None) -> str:
    """The user says they're doing ``span`` now, before its planned time: its start is recorded as now (or as they
    said). It keeps its place on the plan and nothing else moves; to plan around it, the user asks for that."""
    now = tools._now().replace(second=0, microsecond=0)
    finish = _finish_asked(tools, auto_done)
    _keep_plan(span)
    from thirties_core.relative_times import begun_at  # "started 20 minutes ago": it began then, not now
    began = begun_at(tools, span.title) or span.actual_start or now
    span.actual_start = began
    _note_going(span, now, finish, _expected_end(tools, began, now, until, length))
    tools._persist(span)
    return _said(span, finish, started=True)


def _said(span: EventSpan, finish: bool, started: bool) -> str:
    out = (f"Noted: {span.title} started at {format_clock(span.actual_start)}" if started and span.actual_start
           else f"Noted: {span.title} is {'going now' if started else 'still going'}")
    if span.expected_end is not None:
        out += f", expected to end about {format_clock(span.expected_end)}"
    out += (" (it's marked done by itself then)." if finish else " (in progress, not done).")
    return out + " The plan is unchanged. Say so if you want it replanned."


# --- each check: what finishes by itself, finishes; what's still going is left as it is ---

def tick(tools: "PlanTools", plan, now: Optional[datetime] = None) -> List[str]:
    """Run on every check (the background service, each turn). An item the user asked to finish by itself is logged
    done once its expected end has passed. Nothing else happens here: an item that is still going is never
    stretched and no other item moves, whatever the clock says. Returns a line per change, for the log."""
    now = now or tools._now()
    out: List[str] = []
    saved = tools.day_plan
    tools.day_plan = plan
    try:
        for span in sorted(in_progress(plan), key=lambda s: s.start_dt):
            if span.time_source != AUTO_DONE or (span.expected_end or span.end_dt) > now:
                continue
            try:
                out.append(_finish(tools, span))
            except Exception as e:  # one that can't be logged never stops the others
                logger.warning("Couldn't mark %s done by itself: %s", span.title, e)
    finally:
        tools.day_plan = saved
    return out


def _finish(tools: "PlanTools", span: EventSpan) -> str:
    """Log it done at its expected end, as the user asked, through the one way outcomes are recorded (list items
    are ticked off as any done is). Not a tool call of the turn: it isn't counted as one the model made."""
    if tools.assistant is None:
        raise ValueError("outcomes can't be recorded here")
    said, by_hand = tools.user_message, tools.by_hand
    tools.user_message, tools.by_hand = None, False
    end = span.expected_end or span.end_dt
    try:
        result = tools.assistant.log_outcome(span.id, "done", started=format_clock(span.actual_start or span.start_dt),
                                             finished=format_clock(end))
    finally:
        tools.user_message, tools.by_hand = said, by_hand
    return f"{span.title} done by itself at {format_clock(end)}: {result}"


__all__ = ["IN_PROGRESS_TOOL_SPECS", "still_doing", "start_now", "tick", "is_running", "in_progress", "RUNNING",
           "AUTO_DONE"]
