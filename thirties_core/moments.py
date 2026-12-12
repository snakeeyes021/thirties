"""Proactive assistant moments: morning planning, stretches, wrap-up, evening, dropbox, weekly horizon.

Code handles timers, user settings, and plain facts; the assistant decides what to do via its verbs and what (if
anything) to say. Replying with only ``[quiet]`` sends nothing and keeps the turn hidden.
"""
from __future__ import annotations

import logging
from typing import Any

from thirties_core.inference import TRANSPORT_FAILURE_PREFIXES
from thirties_core.turns import BrainUnavailable

logger = logging.getLogger(__name__)

QUIET = "[quiet]"

MOMENT_TEXT: dict[str, str] = {
    "morning": (
        "Morning setup before wake. Use look(scope=\"leftovers\") and period(op=\"candidates\") to review "
        "what is due, pinned, or carried over, then use place or replan(mode=\"fill\") as you judge. "
        "Write a short, clear morning note summarizing what you put on the plan."
    ),
    "stretch_start": (
        "A planned stretch is starting. Give a brief heads-up if helpful, or stay silent with [quiet] when no "
        "message is needed."
    ),
    "stretch_end": (
        "A planned stretch finished with unclosed entries. Check in briefly if helpful, or stay silent with [quiet] "
        "when no message is needed."
    ),
    "wrap_up": (
        "Bedtime approaches with items still unmarked. Check in briefly if helpful, or stay silent with [quiet] "
        "when no message is needed."
    ),
    "evening": (
        "Open items remain at this hour. Ask briefly if helpful, or stay silent with [quiet] when no message "
        "is needed."
    ),
    "dropbox": (
        "Items wait in the drop box. Use find for details, and send a brief note only if helpful; stay silent "
        "with [quiet] when no message is needed."
    ),
    "horizon_week": (
        "Weekly horizon check. Use period(op=\"candidates\") and period(op=\"pin\") only if you judge anything "
        "needs pinning for the week; stay silent with [quiet] when no message is needed."
    ),
}


def _rollback_messages(manager: Any, before: int) -> None:
    """Remove temporary moment messages from brain history and saved conversation."""
    try:
        brain_msgs = manager.brain.messages
    except Exception:
        return
    if not isinstance(brain_msgs, list) or len(brain_msgs) <= before:
        return
    del brain_msgs[before:]
    save = getattr(manager, "_save", None)
    if callable(save) and getattr(manager, "conversation", None) is not None:
        try:
            turn_lock = getattr(manager, "turn_lock", None)
            if turn_lock is not None:
                with turn_lock:
                    save()
            else:
                save()
        except Exception as e:
            logger.warning("Failed to persist moment rollback: %s", e)


def run_moment_result(manager: Any, kind: str, facts: str, now: Any = None) -> tuple:
    """Hand one moment to the assistant. Returns (text, transport_failed).
    text is '' when quiet, empty, or failed. transport_failed is True only on transport errors (not quiet)."""
    prompt = MOMENT_TEXT.get(kind, "Stay silent with [quiet] when no message is needed.")
    body = f"[System check, not from the user] Moment: {kind}. {prompt}"
    if facts and facts.strip():
        body = f"{body}\n{facts.strip()}"
    try:
        brain_msgs = manager.brain.messages
        before = len(brain_msgs) if isinstance(brain_msgs, list) else 0
    except Exception:
        before = 0
    try:
        reply = manager.assistant_turn(body)
    except BrainUnavailable as e:
        logger.warning("Moment %s skipped (brain unavailable): %s", kind, e)
        _rollback_messages(manager, before)
        return "", True
    except Exception as e:
        logger.warning("Moment %s failed: %s", kind, e)
        _rollback_messages(manager, before)
        return "", True
    if not isinstance(reply, str):
        _rollback_messages(manager, before)
        return "", True
    text = reply.strip()
    if text:
        if text == QUIET:
            _rollback_messages(manager, before)
            return "", False
        if text.startswith(TRANSPORT_FAILURE_PREFIXES):
            _rollback_messages(manager, before)
            return "", True
        return text, False
    # reply was '' (quiet, transport failure, or empty); distinguish by checking the new hidden message
    transport_failed = False
    try:
        new_messages = manager.brain.messages[before:]
        for m in (new_messages if isinstance(new_messages, list) else []):
            if m.get("role") == "assistant" and m.get("hidden"):
                content = m.get("content", "")
                if isinstance(content, str) and content.strip().startswith(TRANSPORT_FAILURE_PREFIXES):
                    transport_failed = True
                    break
    except Exception:
        pass
    _rollback_messages(manager, before)
    return "", transport_failed


def run_moment(manager: Any, kind: str, facts: str, now: Any = None) -> str:
    """Hand one moment to the assistant. Returns the text to send, or '' when it chose [quiet] or failed."""
    text, _ = run_moment_result(manager, kind, facts, now)
    return text
