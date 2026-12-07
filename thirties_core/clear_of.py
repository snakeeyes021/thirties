"""A placement that lands on an item given its time earlier in the same message is told when it is clear of it.

The calls of one round are written before any result is read. One call gives an item a new length, and Python moves
what came after it along (resize_now.py, PlanTools._push_following), so the next item now starts where the first one
now ends. Another call puts something "after" the first item, at its new end: right on the item that was just moved
there. The sharing note (PlanTools._place) offered only to move the other item away. It didn't say that the other
item got that time this very turn, or when the placed item would be clear of it, which is what shows that "after the
first one" may now mean after the other one too.

What Python supplies (AGENTS.md §3: facts and arithmetic; what the user meant is the model's reading):

- **Where things were before this message** (``remember``): taken before the first model call for the user's
  message changes anything, whichever path moves an item afterwards (the model's own call, a push of what follows,
  a part going along, a tie). An item whose start is not where it was then was moved this turn; one that wasn't on
  the plan then was put there this turn.
- **When it is clear** (``clear_from``): the first block start at or after the other item's end; when more items
  that need the user's attention come right behind it with no free block between, the end of that run.
- **The note** (``tail``), only where the sharing note is given today (both need attention, no sharing rule, the
  user didn't say they go together): it says the other item got its time this turn and from when the placed item is
  clear of it, and leaves the choice: move it there now if it was to come after that one too, leave it if they
  happen together, ask once if it isn't clear. When the other item kept its time, the note stays as it is.
- **One note for a part**: the steps of a routine's part move as one (routine_parts.py), so once one step of it has
  been told about an item this turn, the other steps aren't told again.

Nothing is moved by itself, and nothing here asks the user anything. The app's own controls and the background
(nobody talking) are never held here.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple

from thirties_core.clock import format_clock, thirty_ceil

if TYPE_CHECKING:
    from thirties_core.models import EventSpan
    from thirties_core.plan_tools import PlanTools


# --- where things were before this message: kept on the tools for the user's message it was for ---

def _turn(pt: "PlanTools") -> Tuple[Dict[object, Dict[str, datetime]], Set[Tuple[str, str]]]:
    message = getattr(pt, "user_message", None)
    kept = getattr(pt, "_clear_of_this_turn", None)
    if not kept or kept[0] is not message:
        kept = (message, {}, set())
        pt._clear_of_this_turn = kept
    return kept[1], kept[2]


def remember(pt: "PlanTools") -> None:
    """Before a model call for the user's message runs: the first time this message touches a day's plan, where
    each item on it starts."""
    from thirties_core.move_scope import _talking
    if _talking(pt) is None:
        return
    starts, _ = _turn(pt)
    day = pt.day_plan.target_date
    if day not in starts:
        starts[day] = {s.id: s.start_dt for s in pt.day_plan.spans}


def given_this_turn(pt: "PlanTools", other: "EventSpan") -> str:
    """"moved to 9:50 AM" or "put at 9:50 AM" when ``other`` got the time it has during this message; else ""."""
    from thirties_core.move_scope import _talking
    if _talking(pt) is None:
        return ""
    starts, _ = _turn(pt)
    before = starts.get(pt.day_plan.target_date)
    if before is None:
        return ""
    if other.id not in before:
        return f"put at {format_clock(other.start_dt)}"
    if before[other.id] != other.start_dt:
        return f"moved to {format_clock(other.start_dt)}"
    return ""


# --- when it is clear ---

def _part(pt: "PlanTools", span: "EventSpan") -> Set[str]:
    """``span`` and the other steps of its routine part, which move with it."""
    ids = {span.id}
    try:
        from thirties_core.routine_parts import mates
        ids.update(m.id for m in mates(pt, span))
    except Exception:
        pass
    return ids


def clear_from(pt: "PlanTools", span: "EventSpan", other: "EventSpan") -> Tuple[datetime, List["EventSpan"]]:
    """The first block start at or after ``other`` ends, past any items needing attention that come right behind it
    (one starting at or before that block); and the items it is then clear of, ``other`` first."""
    from thirties_core.sharing import needs_a_word
    rules = pt._sharing_rules()
    skip = _part(pt, span) | {other.id}
    end, run = other.end_dt, [other]
    while True:
        clear = thirty_ceil(end)
        more = [s for s in pt.day_plan.spans
                if s.id not in skip and not getattr(s, "shown_only", False)
                and s.start_dt <= clear and s.end_dt > end and needs_a_word(span, s, rules)]
        if not more:
            return clear, run
        run += sorted(more, key=lambda s: s.start_dt)
        skip.update(s.id for s in more)
        end = max(s.end_dt for s in more)


# --- the note ---

def tail(pt: "PlanTools", span: "EventSpan", other: "EventSpan", usual: str) -> str:
    """The end of the sharing note for ``span`` landing on ``other``, where it is given today. ``usual`` is the note
    as it reads without this; it comes back as it is for a step of a part already told about ``other`` this turn."""
    if other.id in _part(pt, span):  # another step of its own part: they move as one, nothing to be clear of
        return usual
    got = given_this_turn(pt, other)
    if not got:  # the other item kept its time: the note stays as it was
        return usual
    _, told = _turn(pt)
    part = _part(pt, span)
    if any((i, other.id) in told for i in part):
        return usual
    told.add((span.id, other.id))
    clear, run = clear_from(pt, span, other)
    of = " and ".join(pt._title(s) for s in run)
    name, them, at = pt._title(span), pt._title(other), format_clock(clear)
    return (f"; {them} was {got} this turn, so {name} is clear of {of} from {at}: if it was to come after {them} "
            f"too, move it to {at} now; if they happen together, leave it; if {them} should go later instead, "
            f"push_later=true moves {them} and what follows; if it isn't clear, ask the user once")


__all__ = ["remember", "tail"]
