"""What a reply check found untrue, said in the reply itself, like a person would say it.

When a check found a sentence untrue (a time said set over a refused change, a done nothing recorded, a time the
plan doesn't have, an item said taken off that is still on), a note used to be added under the reply: a second
voice, below the first one that had just said the opposite. Now the reply says it in its own words:

- it is sent back once, with the plain sentence it should say ("No done is on record for the kiln log."), and
  told to write it fresh: the user never saw the draft, so there's nothing to correct;
- if the rewrite still doesn't say it, the false sentence itself is replaced with that plain sentence, in place;
  nothing is added under the reply, and the rest of it stays as written.

A check touches just what it names: in a sentence about two things, one of them untrue, the other part stands.
No check decides whether anything changed; the model reads the turn's facts (turn_facts.py).
"""

from __future__ import annotations

import re
from typing import Any, Callable, List, Optional, Sequence, Tuple

# the parenthetical a check adds to its fact for the model ("(that change was refused)")
_ASIDE_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _span(tools: Any, title: str) -> Any:
    plan = getattr(tools, "day_plan", None)
    if plan is None or not title:
        return None
    want = title.strip().lower()
    for span in plan.spans:
        try:
            name = tools._title(span)
        except Exception:
            name = span.title
        if want in (str(name).strip().lower(), str(span.title).strip().lower()):
            return span
    return None


def where(span: Any) -> str:
    """"at 5:00 PM" for a time the user or a calendar gave, or one on a block's start, else "in the 1:00 PM block":
    as the schedule shows it."""
    from thirties_core.clock import format_clock
    from thirties_core.shown_times import shown_start, start_exact
    if start_exact(span) or shown_start(span) == span.start_dt:
        return f"at {format_clock(span.start_dt)}"
    return f"in the {format_clock(shown_start(span))} block"


def from_fact(fact: str) -> str:
    """A check's fact about an item ("Bake bread is still at 5:00 PM", "Soup isn't recorded as done") as the plain
    sentence the reply should say. A fact about a move the user didn't ask for says nothing (unasked.py)."""
    from thirties_core.unasked import NOT_ASKED
    if str(fact or "").rstrip().endswith(NOT_ASKED):
        return ""
    fact = _ASIDE_RE.sub("", fact or "").strip().rstrip(".")
    if not fact:
        return ""
    if fact.endswith(" isn't recorded as done"):
        return fact[: -len(" isn't recorded as done")] + " isn't marked done yet."
    if " is still on the plan" in fact or " is still on today's list" in fact:
        return f"{fact}; I couldn't take it off."
    if " is still " in fact:
        return f"{fact}; I couldn't move it."
    return f"{fact}."


def replace_sentences(reply: str, new_for: Callable[[str], Optional[str]]) -> Tuple[str, bool]:
    """The reply with each sentence ``new_for`` gives a replacement for replaced in place ("" drops it), lines and
    the rest kept; and whether anything was replaced. Whole sentences only: one that introduces a list takes the
    list with it (clean_prose.py)."""
    from thirties_core.clean_prose import edit
    return edit(reply, new_for)


_PARTS_RE = re.compile(r",|;|\band\b|\bthen\b|\bplus\b", re.IGNORECASE)


def _true_part(sentence: str, failed: Sequence[str], others: Sequence[str], claim_re: "re.Pattern") -> str:
    """What's left of a sentence about several changes once the parts about the failed ones are out ("I moved
    the van to 6 and the dentist to 3" with the dentist refused: "I moved the van to 6."), or "" when no claim of
    its own is left."""
    from thirties_core.item_facts import mentions
    parts = _PARTS_RE.split(sentence)
    kept = [p for p in parts if not any(t and mentions(p, t, others) for t in failed)]
    if not kept or len(kept) == len(parts):
        return ""
    text = " and ".join(p.strip() for p in kept if p.strip()).rstrip(" .!,;:")
    if not text or not claim_re.search(text) or not text[:1].isupper():  # never a fragment ("the rest slid along")
        return ""
    from thirties_core.clean_prose import problems
    return "" if problems(f"{text}.") else f"{text}."


def _title_of(fact: str) -> str:
    m = re.match(r"^(.+?) (?:is|isn't) ", _ASIDE_RE.sub("", fact or ""))
    return m.group(1) if m else ""


def say_in_place(reply: str, facts_of: Callable[[str], List[str]], claim_re: "re.Pattern",
                 titles: Sequence[str] = ()) -> Tuple[str, bool]:
    """The reply with each sentence the checks find false (``facts_of`` gives its facts) replaced by its true part
    and the plain sentences for what didn't change; whether anything was replaced."""
    from thirties_core.clean_prose import cap
    from thirties_core.plain_corrections import in_app_words
    titles = list(titles)

    def new_for(sentence: str) -> Optional[str]:
        facts = facts_of(sentence)
        if not facts:
            return None
        lines = list(dict.fromkeys(cap(x) for x in in_app_words([x for x in (from_fact(f) for f in facts) if x],
                                                                 titles)))
        keep = _true_part(sentence, [_title_of(f) for f in facts], titles, claim_re)
        return " ".join(([keep] if keep else []) + lines)
    return replace_sentences(reply, new_for)


def check_text(lines: Sequence[str]) -> str:
    """The rewrite's instruction: the plain sentences to say, and that the draft was never seen."""
    lines = [line for line in lines if line]
    if not lines:  # only moves nobody asked for (unasked.py)
        return ("Leave out the moves the user didn't ask for; say nothing about them. Write the reply fresh: the "
                "user never saw this draft, so don't correct anything or mention an earlier message.")
    said = " ".join(f'"{line}"' for line in lines)
    return (f"Say it in your reply, plainly, as the plan has it: {said} Write the reply fresh: the user never saw "
            "this draft, so don't correct anything or mention an earlier message.")


__all__ = ["from_fact", "replace_sentences", "say_in_place", "check_text", "where"]
