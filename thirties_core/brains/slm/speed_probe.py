"""How long each message would take with a given on-device model, measured on this device.

The user's idea (2026-10-30): offer the most capable model a device can handle,
and let people pick a bigger one knowing the cost, shown as how long every
message will take with it. This probe answers that for
whatever runtime is loaded (LiteRT-LM or llama.cpp), using only the calls the
SLM brain itself makes, in the same shape: the parser session reads its
instruction once, then each message costs a parse plus a short voice rewrite.

It takes about as long as the warm-up plus six messages (seconds on a GPU), so
the app can run it in the background after a model download.
"""

from __future__ import annotations

import statistics
import time
from typing import Any, Callable, Dict, List, Optional

from thirties_core.brains.slm.lenses import DECIDE_SCHEMA, DECIDE_SYSTEM, READ_SCHEMA, READ_SYSTEM
from thirties_core.brains.slm.parse import extract_json

PROBE_SCHEDULE = ["Work 8:30 AM-4:00 PM", "Dinner 6:00 PM-7:00 PM", "Gardening 7:00 PM-8:30 PM",
                  "Sleep 11:00 PM-7:00 AM"]

# (message, expected moment): ordinary day-planning messages
PROBE_MESSAGES = [
    ("push gardening back half an hour", "asking_change"),
    ("finished the taxes around 4", "telling_fact"),
    ("supper at 18:30 for one hour then a short jog", "asking_change"),
    ("what's on tomorrow?", "asking_info"),
    ("yes please", "unclear"),
    ("work went til 4:45", "telling_fact"),
]

_PROBE_CONTEXT = "Thursday 3:00 PM. Plan: " + ", ".join(PROBE_SCHEDULE)


def _voice_prompt() -> str:
    from thirties_core.brains.slm.lenses import SAY_SYSTEM
    return SAY_SYSTEM


def probe(runtime: Any, messages: Optional[List[tuple]] = None, voice: bool = True,
          clock: Callable[[], float] = time.time) -> Dict[str, Any]:
    """Time the brain's real call pattern on ``runtime``; returns seconds (see ``describe``)."""
    messages = messages or PROBE_MESSAGES
    result: Dict[str, Any] = {"load_seconds": round(float(getattr(runtime, "load_seconds", 0.0) or 0.0), 2)}

    start = clock()
    voice_session = runtime.parser(_voice_prompt()) if voice else None
    if voice_session is not None:
        voice_session.ask('User said: "thanks"\nDRAFT:\nYou\'re welcome!')
    result["warm_seconds"] = round(clock() - start, 2)

    parse_times, voice_times, totals, parsed = [], [], [], 0
    for message, _ in messages:
        t0 = clock()
        raw = runtime.json_call(READ_SYSTEM, _PROBE_CONTEXT + "\nMessage: " + message, READ_SCHEMA)
        t1 = clock()
        parsed += bool(raw and "moment" in raw)
        if voice_session is not None:
            voice_session.ask(f'User said: "{message}"\nDRAFT:\nOk.')
        t2 = clock()
        parse_times.append(t1 - t0)
        voice_times.append(t2 - t1)
        totals.append(t2 - t0)

    t0 = clock()
    constrained = runtime.json_call(DECIDE_SYSTEM, _PROBE_CONTEXT + "\nMessage: " + messages[0][0], DECIDE_SCHEMA)
    result["json_call_seconds"] = round(clock() - t0, 2)
    result["json_call_ok"] = isinstance(constrained, dict) and "verbs" in constrained
    for close in (voice_session.close if voice_session else None,):
        if close:
            close()

    result.update({
        "messages": len(messages),
        "parsed": parsed,
        "parse_seconds_median": round(statistics.median(parse_times), 2),
        "voice_seconds_median": round(statistics.median(voice_times), 2) if voice else 0.0,
        "message_seconds_median": round(statistics.median(totals), 2),
        "message_seconds_max": round(max(totals), 2),
    })
    return result


def describe(result: Dict[str, Any]) -> str:
    """One line for a settings page: what a message costs with this model on this device."""
    per = result["message_seconds_median"]
    first = result.get("load_seconds", 0) + result.get("warm_seconds", 0)
    per_text = "under a second" if per < 1 else f"about {per:.0f} second{'s' if round(per) != 1 else ''}"
    return f"Replies take {per_text} each, after about {max(1, round(first))} s to start the model."
