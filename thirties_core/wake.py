"""When the user's day has started: the one trigger for the morning.

Thirties isn't an alarm clock, so it can't know the user is up just because their planned wake time has passed
(11-04, 11-05: four messages between 7:00 and 7:40, and the routine laid out for a 6:30 wake, on mornings the user
woke at 9). Until the user is up, nothing is set up and nothing is sent, apart from reminders they asked for and at
most one heads-up about a fixed calendar event. The user's first message of the day starts it: the day's routines
go on from then, and the morning proposal follows the reply.

To change what counts as "up" (a fixed time, a sunrise option), change ``user_is_up``; everything that waits for
the user calls it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import List, Optional

LAST_MESSAGE_KEY = "last_user_message_at"  # set by ConversationManager at the start of each user turn


def _last_message(db) -> Optional[datetime]:
    raw = db.get_sync_meta(LAST_MESSAGE_KEY) if db is not None else None
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def user_is_up(db, plan, now: datetime) -> bool:
    """The user has started this day: they've written since it began (sunrise, rounded down, or their planned
    wake if that's earlier) and haven't slept since, or their waking is on the record (log_day_times)."""
    from thirties_core.day_times import morning_sleep
    history = []
    if db is not None:
        try:
            history = db.get_spans_between(plan.day_start - timedelta(hours=18), plan.day_start)
        except Exception:
            history = []
    sleep = morning_sleep(plan, history)
    said = _last_message(db)
    if said is not None:
        starts = min(plan.day_start, sleep.end_dt) if sleep is not None else plan.day_start  # up before sunrise
        slept_since = any(  # a night's sleep ended since they last wrote: not up yet (11-04 replay: 6:30, before
            s.category.value == "sleep" and said < s.end_dt <= now and not s.tentative  # sunrise, still counted
            for s in list(plan.spans) + list(history))                                 # as yesterday)
        if starts <= said <= now + timedelta(minutes=1) and not slept_since:
            return True
    woke = sleep.actual_end if sleep is not None else None
    return woke is not None and woke >= plan.day_start - timedelta(hours=6) and woke <= now


RECENT_KEY = "morning_hello_recent"  # the last few first messages, so the model doesn't repeat itself
PLATE_HEADING = "On the plate today:"  # copy-madlibs T3-003
FALLBACK = {  # when no model can write it (copy-madlibs T3-001, T3-002): the time and the offer, nothing more
    "sunrise": "☀️ {clock} sunrise. Tell me when you're up and I'll put your schedule together.",
    "wake": "{clock}, your wake-up time. Tell me when you're up and I'll put your schedule together.",
}
# Sent late (the computer was asleep at the time): the time is said as past, never as now (copy-madlibs T3-044, T3-045)
FALLBACK_LATE = {
    "sunrise": "☀️ The sun came up at {clock}. Tell me when you're up and I'll put your schedule together.",
    "wake": "Your {clock} wake-up time has passed. Tell me when you're up and I'll put your schedule together.",
}
# When the day's plan is already built and attached below the greeting (copy-madlibs T3-046, T3-047)
FALLBACK_WITH_PLAN = {
    "sunrise": "☀️ {clock} sunrise. Good morning — your plan for the day is below.",
    "wake": "{clock}, your wake-up time. Good morning — your plan for the day is below.",
}
# Sent late with the plan attached: the time is said as past (copy-madlibs T3-048, T3-049)
FALLBACK_LATE_WITH_PLAN = {
    "sunrise": "☀️ The sun came up at {clock}. Your plan for the day is below.",
    "wake": "Your {clock} wake-up time has passed. Your plan for the day is below.",
}
LATE_AFTER = 10  # minutes after its time: a greeting sent later than this never states the current time


def hello_time(config, plan, history=None) -> Optional[datetime]:
    """When the first message of the day goes out (assistant.morning_message_at): at sunrise, or at the
    scheduled wake-up, the end of the night's planned Sleep (default). Both are worked out offline: sunrise from
    the location in the settings (NOAA equations, astronomy.py)."""
    when = getattr(config.assistant, "morning_message_at", "wake") or "wake"
    if when == "sunrise":
        return getattr(plan, "sunrise", None)
    from thirties_core.day_times import morning_sleep
    sleep = morning_sleep(plan, history or [])
    if sleep is None:
        return plan.day_start
    return sleep.planned_end or sleep.end_dt  # planned, even if a wake was recorded since


def hello_prompt(mode: str, clock: str, recent: List[str], late: bool = False, plan_attached: bool = False) -> str:
    """For the model: the first message of the day, written fresh each morning (11-05: fresh beats the same line
    every day). Sent late, it says the time as past: it must never state a current time that's wrong.
    With ``plan_attached``, the day's finished plan follows immediately so the greeting must not promise to build it."""
    if late:
        framing = (f"mention that the sun came up at {clock} (in the past: it is NOT {clock} now, so never say "
                   "\"it's\" or \"it is\" that time), and include the ☀️ emoji" if mode == "sunrise" else
                   f"mention that their {clock} wake-up time has passed (it is NOT {clock} now: never say \"it's\" or "
                   "\"it is\" that time); no emoji needed")
    else:
        framing = (f"say it's {clock} and frame that as today's sunrise (the sun is just coming up), and include the "
                   "☀️ emoji" if mode == "sunrise" else
                   f"say it's {clock}, the wake-up time the user set; no emoji needed")
    avoid = ("\nDon't reuse the wording of these earlier ones:\n" + "\n".join(recent)) if recent else ""
    if plan_attached:
        return ("Write the first message of the user's day for Thirties, their planning assistant: one or two short "
                f"sentences, warm and plain. In it: greet them (avoid 'Good morning' — the plan below may already "
                f"say it); {framing}. The day's finished plan is attached right below this greeting, so do NOT "
                "promise to put the schedule together — it is already done. Thirties cannot know whether they are "
                "awake: never say or suggest they are up, awake, out of bed or starting their day, that they woke "
                "as planned or on time, or that it is time to get up. The greeting and the time can be one phrase. "
                f"No list, no questions about tasks, no quotation marks. Write it fresh, in your own words."
                f"{avoid}\nReply with only the message.")
    return ("Write the first message of the user's day for Thirties, their planning assistant: one or two short "
            f"sentences, warm and plain. In it: greet them; {framing}; and ask them to tell you when they're up, "
            "so you can put their schedule together then (you'll plan the day after they reply). Thirties is not "
            "an alarm clock and can't know whether they're awake: never say or suggest they're up, awake, out of "
            "bed or starting their day, that they woke as planned or on time, or that it's time to get up (no "
            "\"you're up\", \"rise and shine\", \"hope you slept well\", \"just as you planned\"). The greeting "
            "and the time can be one phrase. No list, no questions about tasks, no quotation marks. Write it fresh, "
            f"in your own words.{avoid}\nReply with only the message.")


_NOW_CLAIM = r"\b(it'?s|it is|now)\b[^.!?]{{0,20}}?\b{clock}\b|\b{clock}\b[^.!?]{{0,10}}?\b(now|right now)\b"

# Thirties isn't an alarm clock: the first message never says or suggests the user is up. Wording that does
# (unless it's conditional: "when you're up", "once you wake up").
_AWAKE_CLAIM = re.compile(
    r"\byou(?:'re| are|'ve| have)?\s+(?:now\s+)?(?:up|awake|up and about|out of bed|woken|woke|got up|gotten up)\b"
    r"|\b(?:wake|get|getting|waking) up\b(?![- ]time)|\brise and shine\b|\bwakey\b|\bup and at\b|\bsleepy ?head\b"
    r"|\b(?:good|nice|glad|great) to (?:see|have|hear from) you\b|\bglad you(?:'re| are)\b|\bhope you slept\b"
    r"|\bslept (?:well|ok|okay|alright)\b|\byou made it\b|\bnow that you\b|\bas (?:you )?(?:planned|scheduled)\b"
    r"|\bright on (?:time|schedule|cue)\b|\bon schedule\b|\bright on the dot\b|\btime to (?:rise|get going|"
    r"get moving|start|begin)\b|\blet'?s (?:get (?:started|going|moving)|start|begin|kick off|dive in)\b"
    r"|\bstart(?:ing)? (?:your|the) day\b|\bwelcome to (?:your|the|a new) day\b|\bup early\b|\bearly bird\b"
    r"|\balarm\b|\bready to (?:start|go|begin|tackle)\b", re.IGNORECASE)
_CONDITIONAL = re.compile(r"\b(?:when|once|if|whenever|until|till|as soon as|after|before)\s+(?:you\s+)?$",
                          re.IGNORECASE)
# The one thing it asks: to hear when they're up (a when / once / whenever clause about the user)
_INVITES = re.compile(r"\b(?:when|once|whenever|as soon as)\s+you(?:'re| are)?\b", re.IGNORECASE)


def claims_awake(text: str) -> bool:
    """The line says or suggests the user is up (not just "when you're up")."""
    line = str(text or "").replace("’", "'").replace("‘", "'")
    return any(not _CONDITIONAL.search(line[max(0, m.start() - 25):m.start()]) for m in _AWAKE_CLAIM.finditer(line))


def check_line(text: str, mode: str, at: datetime, late: bool = False, plan_attached: bool = False) -> Optional[str]:
    """The model’s line, if it has what it must (the time; the ask to hear when they’re up unless plan_attached;
    in sunrise mode the ☀️) and is short; else None. A line that says or suggests the user is up is refused
    (claims_awake), and so, sent late, is one that says it’s that time now."""
    line = " ".join(str(text or "").strip().strip('"').split())
    if not line or len(line) > 320 or line.lower().startswith(("error", "the antigravity", "i cannot", "i can't")):
        return None
    hour = at.hour % 12 or 12
    minute = f"{at.minute:02d}"
    pattern = rf"\b{hour}:{minute}\b" if at.minute else rf"\b{hour}(?::00)?\s*(?:a\.?m\.?|o’?clock)|\b{hour}:00\b"
    if not re.search(pattern, line, re.I):
        return None
    if claims_awake(line):
        return None
    if not plan_attached and not _INVITES.search(line.replace('’', "'")):
        return None  # Thirties can’t know they’re up: it asks to hear when they are (not needed when plan attached)
    if late and re.search(_NOW_CLAIM.format(clock=rf"{hour}(?::{minute})?"), line, re.I):
        return None  # sent late: never "it’s 7:00" at 8:30
    if mode == "sunrise" and "☀" not in line:
        line = "☀️ " + line
    return line


def write_hello(engine, mode: str, at: datetime, recent: List[str], now: Optional[datetime] = None, *,
                plan_attached: bool = False) -> str:
    """The first message's line: written by the model, or the plain fallback. ``now``: when it's being sent; more
    than LATE_AFTER minutes after ``at``, the time is said as past (the computer was asleep at the time).
    ``plan_attached``: the day's finished plan follows in the same message; the greeting must not promise to build it."""
    from datetime import timedelta
    from thirties_core.clock import format_clock
    clock = format_clock(at)
    late = now is not None and now - at > timedelta(minutes=LATE_AFTER)
    if engine is not None:
        try:
            reply = engine.chat([{"role": "user", "content": hello_prompt(mode, clock, recent, late, plan_attached)}])
            line = check_line((reply or {}).get("content", ""), mode, at, late, plan_attached)
            if line:
                return line
        except Exception:
            pass
    if plan_attached:
        fallback_plan = FALLBACK_LATE_WITH_PLAN if late else FALLBACK_WITH_PLAN
        return fallback_plan.get(mode, fallback_plan["wake"]).format(clock=clock)
    fallback = FALLBACK_LATE if late else FALLBACK
    return fallback.get(mode, fallback["wake"]).format(clock=clock)


def hello_text(line: str, titles) -> str:
    """The one message before the user is up: the line, and (if the setting is on) the day's items, one per line,
    no bullets, no times (11-05): what's on the plate, not a schedule yet. Every one of them, however many."""
    items = []
    for t in titles:
        if t and t.lower() not in {i.lower() for i in items}:
            items.append(t)
    if not items:
        return line
    return line + f"\n\n{PLATE_HEADING}\n" + "\n".join(items)
