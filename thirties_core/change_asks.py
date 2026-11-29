"""Which item a removal the user asked for means is the model's to read; a removal nobody asked for doesn't happen.

People rarely name an item word for word ("the glaze bit and that kiln thing" for Glazing: celadon test tiles and
Kilnwash the shelves), and reading their words against the titles kept refusing what the model had read right,
until the user was told to spell the items out. So now:

- **Asked for** (``removal_asked``): the user's message asks for something to come off ("drop", "take ... off",
  "skip", "not doing", ...), or one of their last RECENT_MESSAGES messages did and this one isn't a no ("the two I
  mentioned are still there" after a request that didn't go through). Which items it means is the model's reading,
  and it stands.
- **Asked to keep it**: the model decides this too ("keep the varnish" asks for it, "you keep adding it" only uses
  the word). No word pattern refuses a removal or a skip on its own.
- **Talked about the item**: the message names it or points back to it (done_reference.check), even only to grumble
  about it ("why is the varnish coat still there, not happening"). Whether that means taking it off is the model's
  reading; the tool's answer carries a note when the words read more like a complaint about its place, so the
  model can put it back if that's what was meant (``removal_note``).
- **No basis**, on a later day's plan: nothing the user said this turn or just before asks for anything to come
  off, or names or points to the item. It stays, whatever they say about how full the day is ("tonight is way too
  packed" names no item): which item to offer up is then a question for the user. Today's plan and list can be
  put back, so there the model's reading stands, and the answer says what came off.

Taking something off the plan never ticks it or files it as dropped by itself: the user's lists have their own
guard (write_guard.py; off_today.leave_list). The app's own controls and the background (nobody talking) are never
held here.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, List, Optional

if TYPE_CHECKING:
    from thirties_core.models import EventSpan
    from thirties_core.plan_tools import PlanTools

# how many of the user's messages before this one a request still counts for
RECENT_MESSAGES = 2

# asking for an item's earlier place back: "back to 8 like I had it", "the way I had it", "revert it", "undo that"
_RESTORE = (r"back (?:to|where|the way|how)|where i (?:wrote|put|had|said|left)|the way i (?:wrote|had|said|laid)|"
            r"undo|revert")
# talking about an item's place, or how it got there, without asking for it to go
COMPLAINT_RE = re.compile(r"\b(?:(?:why|how come) (?:did|would|is|are|was|were|has|have|it|the)\b|never (?:said|asked|told)|did(?:n'?t| not) "
                          r"(?:say|ask|tell|want)|not what i (?:said|asked|wrote)|put (?:\w+ ){0,4}back|"
                          rf"{_RESTORE}|"
                          r"leave (?:\w+ ){0,3}(?:there|alone|where|be|as)|keep (?:\w+ ){0,3}(?:there|where|as)|"
                          r"stay(?:s)? (?:where|there|put|as))", re.IGNORECASE)


def recent_said(messages: Any) -> List[str]:
    """The user's last RECENT_MESSAGES visible messages before this turn, newest first."""
    out = []
    for m in reversed(list(messages or [])):
        text = str(m.get("content") or "")
        if m.get("role") == "user" and text.strip() and not m.get("hidden") and not text.startswith("[System check"):
            out.append(text)
            if len(out) >= RECENT_MESSAGES:
                break
    return out


def earlier_messages(pt: Any) -> List[str]:
    """What the user said just before this turn: the recent messages the conversation set, else the last one."""
    recent = getattr(pt, "recent_said", None)
    if recent:
        return list(recent)[:RECENT_MESSAGES]
    said, _ = getattr(pt, "prior_exchange", None) or ("", "")
    return [said] if said else []


def asked(pt: Any, words: Any) -> bool:
    """The user asks for this kind of change (``words`` a pattern for it): in this message, or in a recent one when
    this message isn't a no."""
    message = getattr(pt, "user_message", None)
    if not message:
        return False
    if words.search(message):
        return True
    from thirties_core.done_words import NO_RE
    return not NO_RE.match(message) and any(words.search(m) for m in earlier_messages(pt))


def _removal_words() -> Any:
    from thirties_core.leave_today import SKIP_ASK_RE
    from thirties_core.plan_tools import REMOVE_WORDS_RE
    return re.compile(f"(?:{REMOVE_WORDS_RE.pattern})|(?:{SKIP_ASK_RE.pattern})", re.IGNORECASE)


def removal_asked(pt: Any) -> bool:
    """The user asked for something to come off the plan, this turn or just before."""
    return asked(pt, _removal_words())


def removal_note(pt: "PlanTools", span: "EventSpan") -> str:
    """A note on a removal the model read from a complaint about the item's place rather than an ask to take it
    off. The removal stands; the note lets the model put it back if that was the meaning. "" when there's nothing
    to note."""
    message = getattr(pt, "user_message", None)
    if getattr(pt, "by_hand", False) or not message or removal_asked(pt):
        return ""
    title = pt._title(span)
    if COMPLAINT_RE.search(message):
        return (f" (Note: the user's words are about where {title} was or how it got there. If they meant it to "
                "move rather than come off, put it where they want it.)")
    return ""


__all__ = ["removal_asked", "removal_note", "asked", "recent_said", "earlier_messages", "COMPLAINT_RE",
           "RECENT_MESSAGES"]


def merge_readd(pt: "PlanTools", copies: Any, start: Any, end: Any = None, duration: Any = None) -> Optional[str]:
    """Adding an item the day already has planned, without again=true: it stays one item. When the user's words
    this turn name it and ask for another time, the one copy moves there (re-adding it at the time the user wants
    is moving it); at the time it already has, there's nothing to add. None when it isn't that clear (two copies,
    or the user didn't name it): the caller refuses with how to move it."""
    from thirties_core.clock import thirty_of
    from thirties_core.item_facts import mentions
    from thirties_core.plan_tools import ToolError  # the tools' own refusal (assistant_tools.ToolError)
    copies = list(copies or [])
    if len(copies) != 1:
        return None
    span = copies[0]
    message = getattr(pt, "user_message", None)
    title = pt._title(span)
    others = [pt._title(s) for s in pt.day_plan.spans if s.id != span.id]
    try:
        wanted = pt._start(start) if start not in (None, "") else None
    except Exception:
        return None
    if wanted is None:
        return None
    if thirty_of(wanted) == thirty_of(span.start_dt):
        raise ToolError(f"{pt.describe(span)} is already planned [id {span.id}], at that time: there's nothing to add, "
                        "and it stays one item.")
    if getattr(pt, "by_hand", False) or message is None or not mentions(message, title, others):
        return None
    args = {"start": start}
    if end not in (None, ""):
        args["end"] = end
    elif duration not in (None, ""):
        args["duration"] = duration
    out = pt.update_event(span.id, **args)
    return f"{out} (One copy of it was on the plan already; that copy moved, so there's still one.)"


__all__ += ["merge_readd"]
