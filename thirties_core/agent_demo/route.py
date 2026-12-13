"""The agent's turn inside a conversation: the app's own bookkeeping around it, and how its reply is kept.

A turn is the person's messages, the agent's reply and whatever it changed through its tools. The messages are
stored in the day's conversation like any other turn, so the app and Telegram show the same thing.

The app's bookkeeping runs as it does for any turn (``before_the_agent``): the "user wrote" stamp that the
background reads (the user is up; check-ins hold off while they talk) and the morning reset. The day's due routines
and anchors are handed over as facts (usual times, lengths, fallbacks), never placed behind the agent's back: where
and whether they go is the agent's call. When the agent sets the plan for the day being lived, the morning counts
as done, so no second morning is built over it.

When the agent can't be reached (no program, no account folder, its usage limit, an error), the usual assistant
takes the turn, and the reply says so in one line, once until the agent answers again (``with_notice``).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from thirties_core.agent_demo.claude import CLI_NAME
from thirties_core.agent_demo.session import _write_if_changed

logger = logging.getLogger(__name__)

# What the user reads (tests/test_user_text.py scans these)
CLI_MODEL_NAME = "Claude"  # the model's name, as the person reads it in the lines below
CLI_PAUSED_LINE = (f"{CLI_MODEL_NAME}'s usage limit is reached, so the usual assistant answered.")
CLI_FAILED_LINE = f"{CLI_MODEL_NAME} couldn't answer this time, so the usual assistant did."
CLI_CHANGED_LINE = (f"{CLI_MODEL_NAME} stopped partway through after changing something. Ask again to see where "
                    "things stand.")
EMPTY_REPLY = "Done."
NOTICE_KEY = "_agent_notice"
NOT_NOW = "The app's own records can't be read right now, so that can't be done here."


def _now(manager: Any):
    from thirties_core.astronomy import get_current_time
    return get_current_time(manager.day_plan.day_start.tzinfo)


def ignored_notes(manager: Any):
    """The notes the person set to be ignored, id to title (lists.ListCatalog), or None when the records can't be
    read: then nothing from the lists or the data is handed over."""
    if manager.scheduler is None:
        return None
    from thirties_core.lists import ListCatalog
    try:
        roles = ListCatalog(manager.scheduler.state_db).roles()
    except Exception as e:
        logger.warning("Couldn't read the list roles: %s", e)
        return None
    return {nid: str(row.get("title") or "") for nid, row in roles.items() if row.get("role") == "ignore"}


# --- the app's bookkeeping, as for a usual turn (conversation.py _run_turn) ---

def before_the_agent(manager: Any) -> str:
    """What a usual turn does before its model looks: the lists re-read, the user's message stamped (the user is
    up; check-ins hold off while they talk) and the morning reset on the first turn of the day (yesterday's routine
    ticks cleared). Nothing is placed: the day's due routines and anchors come back as facts
    (routines.due_setup_facts) for the agent to place when it builds the day, with meals, appointments, what's
    pressing and free-time picks. None of these steps reads the user's words. Returns those facts while the morning
    isn't done, or ''."""
    manager.reload_backlog()  # anything older is from before this turn (and the privacy shield learns the lists)
    if manager.scheduler is None:
        return ""
    manager.scheduler.state_db.set_sync_meta("last_user_message_at", _now(manager).isoformat())
    assistant = getattr(manager.tools, "assistant", None)
    if assistant is None:
        return ""
    from thirties_core import morning
    plan = manager.day_plan
    if not manager.tools.is_current(plan) or morning.is_done(manager.scheduler.state_db, plan.target_date):
        return ""
    try:  # the morning reset, as the usual first turn runs it: keeps unhomed Today lines so the assistant sees them first
        assistant.start_the_day(plan.target_date, keep_unhomed=True)
    except Exception as e:
        logger.warning("The morning reset failed: %s", e)
    parts = []
    try:  # what's due, as facts: nothing is put on the plan here
        due = assistant.routines.due_setup_facts(plan, _now(manager)) or ""
        if due:
            parts.append(due)
    except Exception as e:
        logger.warning("Reading what's due today failed: %s", e)
    left = morning.leftovers_facts(manager)
    if left:
        parts.append(left)
    return "\n\n".join(parts)


def morning_built(manager: Any, day: Any) -> None:
    """The agent set the plan for the day being lived during the user's turn: the morning is done, recorded as a
    usual turn's morning records it (morning.mark_done), so the background never builds a second one over it; and
    the day counts as set up (routines.set_up_elsewhere), so a later usual turn doesn't place the routines again."""
    from thirties_core import morning
    db = manager.scheduler.state_db if manager.scheduler is not None else None
    plan = manager.day_plan
    if db is None or day != plan.target_date or not manager.tools.is_current(plan) or morning.is_done(db, day):
        return
    morning.mark_done(db, day, _now(manager), "in_conversation")
    assistant = getattr(manager.tools, "assistant", None)
    if assistant is not None:
        assistant.routines.set_up_elsewhere(day, _now(manager), "Agent mode")


# --- "said once" ---

def _state_path(ws: Path) -> Path:
    return ws / "mode.json"


def _told(ws: Path) -> bool:
    try:
        return bool(json.loads(_state_path(ws).read_text()).get("fallback_told"))
    except (OSError, ValueError, AttributeError):
        return False


def _set_told(ws: Path, told: bool) -> None:
    _write_if_changed(_state_path(ws), json.dumps({"fallback_told": told}) + "\n")


def _hand_over(manager: Any, ws: Path, line: str, why: str) -> None:
    logger.info("Claude mode: the usual assistant takes this turn (%s).", why)
    if not _told(ws):
        setattr(manager, NOTICE_KEY, line)
        _set_told(ws, True)


# --- the turn ---

def notices(name: str = CLI_NAME) -> tuple:
    """The lines the person reads when the agent hands a turn back to the usual assistant: (paused, couldn't
    answer, stopped partway)."""
    return CLI_PAUSED_LINE, CLI_FAILED_LINE, CLI_CHANGED_LINE


def _store(manager: Any, batch: list, before: int, reply: str, via: str) -> str:
    from thirties_core.turns import mirror_turn
    manager.brain.messages.append({"role": "assistant", "content": reply, "kind": "gemini_run"})
    try:  # a bell or check-in waits a moment after this answer (background.py _just_replied)
        manager.scheduler.state_db.set_sync_meta("assistant_replied_at", _now(manager).isoformat())
    except Exception as e:
        logger.warning("Couldn't note the answer's time: %s", e)
    manager._stamp_arrivals(batch, before)
    manager._stamp(via)
    manager._save()
    mirror_turn(batch, reply, via)
    return reply


def _refresh(manager: Any) -> None:
    try:
        manager.reload_plan()
        manager.reload_backlog()
    except Exception as e:
        logger.warning("Refreshing after the agent's changes failed: %s", e)


def with_notice(manager: Any, reply: str) -> str:
    """The usual assistant's reply to a turn the agent handed over: the one line first, also in the stored copy."""
    line = getattr(manager, NOTICE_KEY, "") or ""
    if not line or not isinstance(reply, str):
        return reply
    setattr(manager, NOTICE_KEY, "")
    final = f"{line}\n\n{reply}" if reply.strip() else line
    for m in reversed(manager.brain.messages):
        if m.get("role") == "assistant":
            if m.get("content") == reply:
                m["content"] = final
                manager._save()
            break
    return final
