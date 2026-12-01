"""Agent mode inside a conversation turn: what ConversationManager calls while the mode is on.

A turn in Agent mode is the person's messages, Gemini's reply, and whatever it changed through its tools.
None of the usual turn's judgement runs: no hidden instructions, no checks on the reply. The messages are stored in
the day's conversation like any other turn, so the app and Telegram show the same thing.

The app's own bookkeeping runs as it does for a usual turn (``before_the_agent``): the "user wrote" stamp that
the background reads (the user is up; check-ins hold off while they talk), the morning reset, and the day's
routines and anchors placed before Gemini looks. When Gemini sets the plan for the day being lived, the morning
counts as done, as it does after a usual morning turn, so no second morning is built over it.

When the guard says the quota is low, or Gemini can't be reached, the usual assistant takes the turn, and the
reply says so in one line, once until Gemini answers again.
"""

from __future__ import annotations

import json
import os
import logging
from pathlib import Path
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

# What the user reads (tests/test_user_text.py scans these)
QUOTA_LINE = "Agent mode is paused while the Gemini quota is low, so the usual assistant answered."
FAILED_LINE = "Gemini couldn't answer this time, so the usual assistant did."
CHANGED_LINE = "Gemini stopped partway through after changing something. Ask again to see where things stand."
EMPTY_REPLY = "Done."
NOTICE_KEY = "_agent_notice"
# What Gemini reads from the app on the turn the day was set up (never the person's words): what went on, and why
SET_UP_LINE = ("(From Thirties, not the person: before this turn the app put the day's routines and anchors on the "
               "plan, where they go each day. {summary} Plan the rest of the day around them.)")
FROM_USER = "Their message:"


def _session(manager: Any):
    from thirties_core.agent_mode.session import DEFAULT_EFFORT, DEFAULT_MODEL, DEFAULT_TIMEOUT, AgentSession
    config = getattr(manager.scheduler, "config", None) if manager.scheduler is not None else None
    assistant = getattr(config, "assistant", None)
    inference = getattr(config, "inference", None)
    return AgentSession(model=getattr(assistant, "agent_model", "") or DEFAULT_MODEL,
                        effort=getattr(assistant, "agent_effort", DEFAULT_EFFORT),
                        timeout=float(getattr(assistant, "agent_timeout_seconds", 0) or DEFAULT_TIMEOUT),
                        agy_path=getattr(inference, "agy_path", None))


def journal_path(workspace: Path) -> Path:
    """Journal file location, beside Gemini's folder. Each entry keeps the text a write replaced; inside the folder
    Gemini could open it unshielded. An older journal found inside is moved out on first use."""
    outside = workspace.parent / f"{workspace.name}-journal"
    outside.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(outside, 0o700)
    path = outside / "journal.jsonl"
    old = workspace / "journal.jsonl"
    if old.is_file():
        if not path.exists():
            old.replace(path)
        else:
            old.unlink()
    return path


def tools_for(manager: Any, workspace: Path, in_turn: bool = False):
    """Gemini's tools for this person. ``in_turn``: for a turn of the user's (a plan set for the day being lived then
    counts as the morning)."""
    from thirties_core.agent_mode.tools import AgentTools, Journal
    scheduler = manager.scheduler
    joplin = manager.joplin_engine

    def writer():
        api = getattr(joplin, "api_client", None) if joplin is not None else None
        if scheduler is None or api is None:
            return None
        from thirties_core.joplin_writeback import JoplinWriter
        return JoplinWriter(scheduler.config, scheduler.state_db, api)

    return AgentTools(scheduler, joplin, writer, Journal(journal_path(workspace)),
                      day=lambda: manager.day_plan.target_date,
                      on_plan_set=(lambda day: morning_built(manager, day)) if in_turn else None)


# --- the app's bookkeeping, as for a usual turn (conversation.py _run_turn) ---

def _now(manager: Any):
    from thirties_core.astronomy import get_current_time
    return get_current_time(manager.day_plan.day_start.tzinfo)


def before_the_agent(manager: Any) -> str:
    """What a usual turn does before its model looks: the lists re-read, the user's message stamped (the user is
    up; check-ins hold off while they talk), the morning reset on the first turn of the day (yesterday's routine
    ticks cleared), and the day's routines and anchors put on, once a day, where they usually go
    (routines.set_up_current, as before a usual turn). Meals, appointments, what's pressing and free-time picks are
    left for Gemini to fit in. None of these steps reads the user's words. Returns what the set-up put on (its
    own short summary), or ''."""
    manager.reload_backlog()  # anything older is from before this turn (and the privacy shield learns the lists)
    if manager.scheduler is None:
        return ""
    manager.scheduler.state_db.set_sync_meta("last_user_message_at", _now(manager).isoformat())
    assistant = getattr(manager.tools, "assistant", None)
    if assistant is None:
        return ""
    from thirties_core import morning
    plan = manager.day_plan
    if manager.tools.is_current(plan) and not morning.is_done(manager.scheduler.state_db, plan.target_date):
        try:  # the morning reset, as the usual first turn runs it (morning.prepare): once a day, by its own record
            assistant.start_the_day(plan.target_date)
        except Exception as e:
            logger.warning("The morning reset failed: %s", e)
    try:  # the routines and anchors, as before a usual turn: once a day, by its own record (day_set_up)
        return assistant.routines.set_up_current() or ""
    except Exception as e:
        logger.warning("Setting up the day failed: %s", e)
        return ""


def morning_built(manager: Any, day: Any) -> None:
    """Gemini set the plan for the day being lived during the user's turn: the morning is done, recorded as a usual
    turn's morning records it (morning.mark_done), so the background never builds a second one over it; and the
    day counts as set up (routines.set_up_elsewhere), so a later usual turn doesn't place the routines again."""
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
    from thirties_core.agent_mode.session import _write_if_changed
    _write_if_changed(_state_path(ws), json.dumps({"fallback_told": told}) + "\n")


def _hand_over(manager: Any, ws: Path, line: str, why: str) -> None:
    logger.info("Agent mode: the usual assistant takes this turn (%s).", why)
    if not _told(ws):
        setattr(manager, NOTICE_KEY, line)
        _set_told(ws, True)


# --- the turn ---

def take_turn(manager: Any, batch: list, via: str) -> Optional[tuple]:
    """(reply, True) when Gemini answered; None when the usual assistant takes the turn."""
    from thirties_core.agent_mode import guard
    from thirties_core.agent_mode.bridge import ToolBridge
    from thirties_core.agent_mode.session import agy_prefix
    setattr(manager, NOTICE_KEY, "")
    session = _session(manager)
    ws = session.ws
    agy_bin = session.agy_binary()
    verdict = guard.check(five_hour=guard.reading_from(agy_prefix(agy_bin, ws) if agy_bin else None, ws))
    if not verdict.go:
        _hand_over(manager, ws, QUOTA_LINE, verdict.why)
        return None
    manager._catch_up()
    set_up = before_the_agent(manager)
    before = len(manager.brain.messages)
    for item in batch:
        manager.brain.messages.append({"role": "user", "content": item.text})
    tools = tools_for(manager, ws, in_turn=True)
    from thirties_core.engineer_notes import without_note  # each write's cause, as a usual turn records it
    tools.turn = f"[{via}] " + " / ".join(without_note(i.text) for i in batch)
    merged = "\n".join(i.text for i in batch)
    if set_up:  # the app did part of the day just now: Gemini hears what, before the person's message
        merged = f"{SET_UP_LINE.format(summary=set_up)}\n\n{FROM_USER}\n{merged}"
    try:
        with ToolBridge(session.socket_path, tools.call):
            result = session.run(merged, manager.day_plan.target_date)
    except Exception as e:
        logger.exception("The Agent mode turn failed")
        from thirties_core.agent_mode.session import TurnResult
        result = TurnResult(False, error=str(e))
    if tools.writes:
        _refresh(manager)
    if not result.ok:
        del manager.brain.messages[before:]
        if tools.writes:  # it changed things and then failed: say so, never hand the same words to another brain
            for item in batch:
                manager.brain.messages.append({"role": "user", "content": item.text})
            return _store(manager, batch, before, CHANGED_LINE, via), True
        _hand_over(manager, ws, QUOTA_LINE if result.quota else FAILED_LINE, result.error[:200])
        return None
    _set_told(ws, False)
    morning_built(manager, manager.day_plan.target_date)  # answered on the day, set up before it: the morning
    return _store(manager, batch, before, result.reply or EMPTY_REPLY, via), True


def _store(manager: Any, batch: list, before: int, reply: str, via: str) -> str:
    from thirties_core.turns import mirror_turn
    manager.brain.messages.append({"role": "assistant", "content": reply, "kind": "gemini_run"})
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
        logger.warning("Refreshing after Gemini's changes failed: %s", e)


def with_notice(manager: Any, reply: str) -> str:
    """The usual assistant's reply to a turn Agent mode handed over: the one line first, also in the stored copy."""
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


def undo_last(manager: Any) -> str:
    """The undo command: Gemini's last write taken back."""
    from thirties_core.agent_mode.session import agent_dir
    tools = tools_for(manager, agent_dir())
    ok, said = tools.undo_last()
    if ok:
        _refresh(manager)
    return said
