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

The model that takes the turn is the brain ``[assistant] agent_brain`` names (brain_for): the second brain (another
model's CLI, CliBrain) by default, or "agy" (Gemini through agy, session.py). Everything here is the same for both;
only the guard (each brain's own ``verdict``) and the lines that name the model differ. "Gemini" in these notes is
whichever runs.
"""

from __future__ import annotations

import json
import os
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from thirties_core.agent_mode.claude_brain import CLI_NAME, CliBrain

logger = logging.getLogger(__name__)

# What the user reads (tests/test_user_text.py scans these)
QUOTA_LINE = "Agent mode is paused while the Gemini quota is low, so the usual assistant answered."
FAILED_LINE = "Gemini couldn't answer this time, so the usual assistant did."
CHANGED_LINE = "Gemini stopped partway through after changing something. Ask again to see where things stand."
CLI_MODEL_NAME = "Claude"  # the second brain's model, as the person reads its name in the lines below
CLI_PAUSED_LINE = (f"Agent mode is paused while {CLI_MODEL_NAME}'s usage limit is reached, so the usual assistant "
                   "answered.")
CLI_FAILED_LINE = f"{CLI_MODEL_NAME} couldn't answer this time, so the usual assistant did."
CLI_CHANGED_LINE = (f"{CLI_MODEL_NAME} stopped partway through after changing something. Ask again to see where "
                    "things stand.")
EMPTY_REPLY = "Done."
NOTICE_KEY = "_agent_notice"
NOT_NOW = "The app's own records can't be read right now, so that can't be done here."
OFF_LIMITS = "That list is set to be ignored, so it isn't read or changed here."
VIEW_KEY = "_agent_view_args"  # the arguments of this turn's show_schedule (run_regular, with_schedule)
BRAINS = (CLI_NAME, "agy")  # what agent_brain may say; the first is the default
# What Gemini reads from the app on the turn the day was set up (never the person's words): what went on, and why
SET_UP_LINE = ("(From Thirties, not the person: before this turn the app put the day's routines and anchors on the "
               "plan, where they go each day. {summary} Plan the rest of the day around them.)")
FROM_USER = "Their message:"
APP_SAID_LINE = ("(From Thirties, not the person: the app's last message to them, which words like \"those\", "
                 "\"that\" or \"them\" in their message may point to, was:\n{text})")
APP_SAID_MAX = 2000


def last_app_message(messages: list) -> str:
    """The conversation's last message when the app or the usual assistant wrote it (a bell, a check-in, a plan, a
    reply of a usual turn), which the model's own session never saw; "" when the last one was theirs or its own."""
    last = messages[-1] if messages else None
    if not last or last.get("role") != "assistant" or last.get("kind") == "gemini_run":
        return ""
    text = last.get("content")
    return text.strip()[:APP_SAID_MAX] if isinstance(text, str) else ""


def brain_name(config: Any) -> str:
    """The brain the settings pick (assistant.agent_brain); one it doesn't know is the default, with a log line."""
    chosen = str(getattr(getattr(config, "assistant", None), "agent_brain", "") or BRAINS[0]).strip().lower()
    if chosen not in BRAINS:
        logger.warning("Agent mode: no brain called %r; %s takes the turn.", chosen, BRAINS[0])
        return BRAINS[0]
    return chosen


def brain_for(manager: Any):
    """The model that takes this person's Agent mode turns (session.AgentBrain), as the settings say."""
    from thirties_core.agent_mode.session import DEFAULT_EFFORT, DEFAULT_MODEL, DEFAULT_TIMEOUT, AgyBrain
    config = getattr(manager.scheduler, "config", None) if manager.scheduler is not None else None
    assistant = getattr(config, "assistant", None)
    inference = getattr(config, "inference", None)
    timeout = float(getattr(assistant, "agent_timeout_seconds", 0) or DEFAULT_TIMEOUT)
    if brain_name(config) == CLI_NAME:
        return CliBrain(model=getattr(assistant, "agent_model", ""), timeout=timeout,
                        effort=getattr(assistant, "agent_cli_effort", ""),
                        profile=getattr(assistant, "agent_cli_profile", ""))
    return AgyBrain(model=getattr(assistant, "agent_model", "") or DEFAULT_MODEL,
                    effort=getattr(assistant, "agent_effort", DEFAULT_EFFORT),
                    timeout=timeout,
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
                      on_plan_set=(lambda day: morning_built(manager, day)) if in_turn else None,
                      regular=lambda name, args: run_regular(manager, name, args), notes_dir=workspace)


def run_regular(manager: Any, name: str, args: Dict[str, Any]) -> str:
    """One of the regular assistant's own tools (tools.REGULAR_TOOLS), through its own dispatcher, on the freshly
    reloaded day (Gemini may have just set it). The turn's words aren't attached, as for the background's calls:
    Gemini has already read them and named the item and the outcome, so no word check runs here."""
    ignored = ignored_notes(manager)
    if ignored is None:
        return NOT_NOW
    if _names_one(args, ignored):
        return OFF_LIMITS
    manager.reload_plan()
    tools = manager.tools
    if name == "show_schedule":  # kept, so the view can be drawn again as the turn ends (with_schedule)
        setattr(manager, VIEW_KEY, dict(args))
    assistant = getattr(tools, "assistant", None)
    saved, tools.user_message = tools.user_message, None
    if assistant is not None:
        assistant.hidden_notes = set(ignored)  # its own note reader leaves them out (assistant_tools)
    try:
        return tools.execute(name, dict(args))
    finally:
        tools.user_message = saved
        if assistant is not None:
            assistant.hidden_notes = None


def ignored_notes(manager: Any) -> Optional[Dict[str, str]]:
    """The notes the person set to be ignored, id to title (lists.ListCatalog), or None when the records can't be
    read: then no regular tool runs for the model."""
    if manager.scheduler is None:
        return None
    from thirties_core.lists import ListCatalog
    try:
        roles = ListCatalog(manager.scheduler.state_db).roles()
    except Exception as e:
        logger.warning("Couldn't read the list roles: %s", e)
        return None
    return {nid: str(row.get("title") or "") for nid, row in roles.items() if row.get("role") == "ignore"}


def _names_one(value: Any, ignored: Dict[str, str]) -> bool:
    """Whether an argument (or anything inside one) is an ignored note's id or its exact title: identifiers
    compared whole, never a reading of the words."""
    if isinstance(value, dict):
        return any(_names_one(v, ignored) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_names_one(v, ignored) for v in value)
    if not isinstance(value, str):
        return False
    text = " ".join(value.split()).lower()
    return value.strip() in ignored or any(text == " ".join(t.split()).lower() for t in ignored.values() if t)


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

def notices(name: str) -> tuple:
    """The lines the person reads when the brain called ``name`` hands a turn back to the usual assistant: (paused,
    couldn't answer, stopped partway)."""
    if name == CLI_NAME:
        return CLI_PAUSED_LINE, CLI_FAILED_LINE, CLI_CHANGED_LINE
    return QUOTA_LINE, FAILED_LINE, CHANGED_LINE


def take_turn(manager: Any, batch: list, via: str) -> Optional[tuple]:
    """(reply, True) when Gemini answered; None when the usual assistant takes the turn."""
    from thirties_core.agent_mode.bridge import ToolBridge
    setattr(manager, NOTICE_KEY, "")
    session = brain_for(manager)
    ws = session.ws
    paused_line, failed_line, changed_line = notices(session.name)
    verdict = session.verdict()  # each brain's own check before it runs (agy's: guard.py)
    if not verdict.go:
        _hand_over(manager, ws, paused_line, verdict.why)
        return None
    manager._catch_up()
    set_up = before_the_agent(manager)
    manager.tools.shown_schedule = None  # what show_schedule lays out goes under this turn's reply only (with_schedule)
    before = len(manager.brain.messages)
    app_said = last_app_message(manager.brain.messages)  # read before this turn's messages go in
    for item in batch:
        manager.brain.messages.append({"role": "user", "content": item.text})
    tools = tools_for(manager, ws, in_turn=True)
    from thirties_core.engineer_notes import without_note  # each write's cause, as a usual turn records it
    tools.turn = f"[{via}] " + " / ".join(without_note(i.text) for i in batch)
    import uuid
    tools.turn_id = uuid.uuid4().hex  # held changes of the person's own text key on it (own_text.py)
    merged = "\n".join(i.text for i in batch)
    facts = [SET_UP_LINE.format(summary=set_up)] if set_up else []  # the app did part of the day just now
    if app_said:  # "those items" and "that" point at it: the model's own session never held it
        facts.append(APP_SAID_LINE.format(text=app_said))
    if facts:
        merged = "\n\n".join(facts) + f"\n\n{FROM_USER}\n{merged}"
    try:
        with ToolBridge(session.socket_path, tools.call):
            result = session.run(merged, manager.day_plan.target_date)
    except Exception as e:
        logger.exception("The Agent mode turn failed")
        from thirties_core.agent_mode.session import TurnResult
        result = TurnResult(False, error=str(e))
    from thirties_core.agent_mode.own_text import end_turn
    try:  # a change of their own text held last turn and not confirmed in this one is dropped (own_text.py)
        end_turn(tools.own_turn())
    except OSError as e:
        logger.warning("Couldn't settle the held changes: %s", e)
    if tools.writes:
        _refresh(manager)
    if not result.ok:
        del manager.brain.messages[before:]
        if tools.writes:  # it changed things and then failed: say so, never hand the same words to another brain
            for item in batch:
                manager.brain.messages.append({"role": "user", "content": item.text})
            return _store(manager, batch, before, changed_line, via), True
        _hand_over(manager, ws, paused_line if result.quota else failed_line, result.error[:200])
        return None
    _set_told(ws, False)
    morning_built(manager, manager.day_plan.target_date)  # answered on the day, set up before it: the morning
    reply = with_schedule(manager, result.reply or EMPTY_REPLY, changed=bool(tools.writes))
    from thirties_core.agent_mode.own_text import changed_line
    said = changed_line(tools.changed_own())  # which of the person's own lines changed, always said (own_text.py)
    if said:
        reply = f"{reply}\n\n{said}"
    return _store(manager, batch, before, reply, via), True


def with_schedule(manager: Any, reply: str, changed: bool = False) -> str:
    """The app's view of the day under the reply, once, when Gemini asked for it (show_schedule says it goes there),
    as a usual turn places it (one_schedule.place). When the turn changed something, the view is drawn again
    from the day as it now stands, so it never shows what was true before the turn's own changes."""
    shown = getattr(manager.tools, "shown_schedule", None)
    if not shown:
        return reply
    if changed:
        try:
            run_regular(manager, "show_schedule", getattr(manager, VIEW_KEY, None) or {})
            shown = manager.tools.shown_schedule or shown
        except Exception as e:  # the view as first drawn is still better than none
            logger.warning("Drawing the day's view again failed: %s", e)
    from thirties_core import one_schedule, whats_next
    try:  # the person has now seen the day: a notice right after carries no second schedule (conversation.py does this)
        if manager.tools.is_current(manager.day_plan):
            whats_next.SentSummaries(manager.scheduler.state_db).mark(manager.day_plan, _now(manager), whole_day=True)
    except Exception as e:
        logger.warning("Couldn't note the schedule as shown: %s", e)
    return one_schedule.place(reply, shown, manager.day_plan)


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
