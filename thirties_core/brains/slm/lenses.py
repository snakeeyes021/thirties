"""Prompt library for the Design C lenses pipeline.

Five lenses answer one focused question each from DESIGN.md §4c.
All prompt text lives here; the pipeline imports and runs them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Optional


# ---------------------------------------------------------------------------
# READ stage
# ---------------------------------------------------------------------------

READ_SYSTEM = (
    "Classify the incoming planning message. Use the exact ids shown in the context. "
    "Return JSON only with exact keys: "
    '{"moment": "telling_fact"|"asking_change"|"asking_info"|"chatting"|"unclear"|"background_moment", '
    '"items": ["p:..."], "lenses": []}. '
    "telling_fact covers reports of what happened/is happening ('started at', 'still going', 'finished'); "
    "asking_change covers duration predictions ('going to take 2 hours') or schedule requests ('add', 'move', 'hold pings')."
)

READ_SCHEMA: Dict = {
    "type": "object",
    "properties": {
        "moment": {
            "type": "string",
            "enum": [
                "telling_fact",
                "asking_change",
                "asking_info",
                "chatting",
                "unclear",
                "background_moment",
            ],
        },
        "items": {
            "type": "array",
            "items": {"type": "string"},
            "description": "ids of plan items the message is about",
        },
        "lenses": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["intent", "ripple", "importance", "fit", "their_way"],
            },
            "maxItems": 3,
            "description": "which lenses to run (0–3)",
        },
    },
    "required": ["moment", "items", "lenses"],
}


# ---------------------------------------------------------------------------
# LENSES stage
# ---------------------------------------------------------------------------

@dataclass
class Lens:
    system: str
    slice: Callable  # (Ctx) -> str  — produces the small context slice
    max_chars: int = 3600


LENS_SCHEMA: Dict = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "description": "one sentence"},
        "confidence": {"type": "string", "enum": ["high", "low"]},
    },
    "required": ["answer", "confidence"],
}

LENSES: Dict[str, Lens] = {
    "intent": Lens(
        system=(
            "You answer one focused question about a planning message: "
            "What does the person want — just to report a fact, or to request a change? "
            "Reply with one sentence and your confidence (high/low). "
            "Use only the message, the clock, and the last six conversation lines shown."
        ),
        slice=lambda ctx: "\n".join([
            f"Now: {ctx.get('now', '')}",
            "Recent:\n" + "\n".join(ctx.get("talk_tail", [])),
            f"Message: {ctx.get('message', '')}",
        ]),
    ),
    "ripple": Lens(
        system=(
            "One focused question about a schedule edit: "
            "which later blocks would shift or open up? "
            "Reply with one sentence and your confidence (high/low). "
            "Use only the after-now rows and flexibility marks shown."
        ),
        slice=lambda ctx: "\n".join([
            f"Now: {ctx.get('now', '')}",
            "After-now rows:\n" + "\n".join(ctx.get("after_now", [])),
        ]),
    ),
    "importance": Lens(
        system=(
            "You answer one focused question: "
            "How important or time-sensitive is the item or action mentioned? "
            "Reply with one sentence and your confidence (high/low). "
            "Use only the item titles, urgency, due dates, and goals shown."
        ),
        slice=lambda ctx: "\n".join([
            "Items:\n" + "\n".join(ctx.get("day_rows", [])),
            "Pressing:\n" + ctx.get("pressing", ""),
        ]),
    ),
    "fit": Lens(
        system=(
            "You answer one focused question: "
            "Is there a free slot today that fits this item? "
            "Reply with one sentence and your confidence (high/low). "
            "Use only the free stretches with daylight and candidate item facts shown."
        ),
        slice=lambda ctx: "\n".join([
            f"Now: {ctx.get('now', '')}",
            f"Free: {ctx.get('free', '')}",
        ]),
    ),
    "their_way": Lens(
        system=(
            "You answer one focused question: "
            "Do any approved rules, recent corrections, or notebook lines apply to this message? "
            "Reply with one sentence and your confidence (high/low). "
            "Use only the approved rules, recent corrections, and digest notebook lines shown."
        ),
        slice=lambda ctx: "\n".join([
            "Rules:\n" + ctx.get("rules", ""),
            "Corrections:\n" + ctx.get("corrections", ""),
            "Notebook:\n" + ctx.get("notebook", ""),
        ]),
    ),
}


# ---------------------------------------------------------------------------
# DECIDE stage
# ---------------------------------------------------------------------------

_VERB_NAMES = [
    "look", "find", "history", "world", "place", "change", "take_off", "replan",
    "undo", "record", "record_day", "facts", "lists", "period", "routine",
    "time_off", "remind", "quiet", "memory", "calendar", "settings",
]

DECIDE_SYSTEM = (
    "You decide what to do with a planning message. Return JSON only with exact keys: "
    '{"decision": "record_only"|"act_and_tell"|"ask"|"chat_only", "reason": "short reason", '
    '"verbs": [{"name": "change", "what": "short description"}]}. '
    "telling_fact: use record_only with record or record_day — NEVER place/change/take_off/replan (Rule 22). "
    "asking_change: use act_and_tell with the matching verb — "
    "place=add new item, change=move or resize existing item, take_off=remove, replan=reschedule day, "
    "time_off=block/on-site time, quiet=suppress pings. "
    "asking_info or chatting: use chat_only with verbs=[]. Name at most 4 verbs."
)

DECIDE_SCHEMA: Dict = {
    "type": "object",
    "properties": {
        "decision": {
            "type": "string",
            "enum": ["record_only", "act_and_tell", "ask", "chat_only"],
        },
        "reason": {"type": "string"},
        "verbs": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "enum": _VERB_NAMES},
                    "what": {"type": "string"},
                },
                "required": ["name", "what"],
            },
        },
    },
    "required": ["decision", "reason", "verbs"],
}


# ---------------------------------------------------------------------------
# EMIT stage
# ---------------------------------------------------------------------------

EMIT_SYSTEM = (
    "Produce JSON arguments for this tool call. Include all required fields. "
    "Use exact item ids, dates (YYYY-MM-DD), and 24-hour times (HH:MM) from the context. Return JSON only."
)


# ---------------------------------------------------------------------------
# SAY stage
# ---------------------------------------------------------------------------

SAY_SYSTEM = (
    "You are Thirties, a warm and direct planning assistant. "
    "Limit replies to 80 tokens; report strictly from the 'Done:' lines supplied. "
    "If a verb succeeded, state what happened plainly. "
    "List multiple items on separate lines under a short heading instead of joining them with commas. "
    "When no verb ran, respond briefly or ask one question — never invent edits or undo steps."
)

SAY_MOMENT_SYSTEM = (
    "You are Thirties, a warm and direct planning assistant. "
    "In at most 80 tokens: write a brief proactive note based only on the 'Done:' lines and context given. "
    "List multiple items on separate lines under a short heading instead of joining them with commas. "
    "Stay silent with [quiet] when no message is needed."
)
