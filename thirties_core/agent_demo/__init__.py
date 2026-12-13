"""Claude, harness-free: a developer choice (Preferences → Assistant, or the main menu) that gives the turn to a plain
`claude` run (docs/AGENT_DEMO.md).

The app is the display; the agent is the crew behind it. A turn is the person's message, the agent's reply and
whatever it changed, with no rules of the app's between them. The only things added to what the person said are what
the app itself did in their name since the last turn (messages it sent, changes to their lists), what is due before the day is built (routines and anchors, as facts to place), the
recent undos and any unread dropbox items. It calls the
app through its verbs (verbs/), every change journaled, so the person's /agent-undo (or the agent's own `undo`)
takes the last one back. When the agent can't answer (no program, no account folder, its usage limit, an error) the
turn goes to the regular assistant, with the usual one-line notice.

On with the device setting ``assistant.agent_mode`` (the Assistant choice), or THIRTIES_AGENT_MODE=1.
``assistant.agent_demo_shield`` (off) is the one switch for the privacy shield on this path;
``assistant.agent_cli_profile`` is the folder the agent's account lives in (never ~/.claude);
``assistant.agent_demo_ping`` is the host command that gets the engineers' line.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

SETTING = "assistant.agent_mode"  # the Assistant choice "Claude" stores this on (assistant_choice.py)
SHIELD_SETTING = "assistant.agent_demo_shield"
PING_SETTING = "assistant.agent_demo_ping"
PROFILE_SETTING = "assistant.agent_cli_profile"
ENV = "THIRTIES_AGENT_MODE"
UNDO_COMMAND = "/agent-undo"  # takes the agent's last change back (the app's chat and Telegram)
LAST_END = "agent_demo_last_turn_end"  # the app's own record of when the last turn ended
KIND = "gemini_run"  # how the conversation marks an agent's reply (route._store)
MAX_SAID = 10
CARRY_DAYS = 3   # how far back the first turn of a day looks for corrections worth carrying over
CARRY_LINES = 8  # and how much of them it brings: lean, and only durable facts (what was undone or corrected)
CARRY_RULES = 4  # of those lines, at most this many are saved rules


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def env_on() -> bool:
    return _truthy(os.environ.get(ENV, ""))


_CHOICE_TTL = 3.0  # seconds a device switch reading is reused: every message asks, and a database read each time
_choices: dict = {}  # would slow messages that arrive together enough to change the order they're taken in


def _device_choice(state_db: Any) -> Any:
    """This device's choice (None when never set), read at most every few seconds."""
    key = id(state_db)
    hit = _choices.get(key)
    if hit and hit[0] is state_db and time.monotonic() - hit[1] < _CHOICE_TTL:
        return hit[2]
    try:
        from thirties_core.settings import Settings
        chosen = Settings(state_db).get(SETTING)
    except Exception:
        chosen = None
    _choices[key] = (state_db, time.monotonic(), chosen)
    return chosen


def forget_choice() -> None:
    """Drop the cached switch reading (the switch was just changed)."""
    _choices.clear()


def is_on(config: Any = None, state_db: Any = None) -> bool:
    """Whether turns go to Claude: the env var, else this device's choice (assistant_choice.py), else config."""
    if env_on():
        return True
    if state_db is not None:
        chosen = _device_choice(state_db)
        if chosen is not None:
            return _truthy(chosen)
    assistant = getattr(config, "assistant", None)
    return _truthy(assistant.agent_mode) if hasattr(assistant, SETTING.split(".")[1]) else False


def for_manager(manager: Any) -> bool:
    """is_on for a ConversationManager (its scheduler's config and state database)."""
    scheduler = getattr(manager, "scheduler", None)
    if scheduler is None:
        return env_on()
    return is_on(getattr(scheduler, "config", None), getattr(scheduler, "state_db", None))


def _setting(manager: Any, key: str, default: Any = None) -> Any:
    db = getattr(getattr(manager, "scheduler", None), "state_db", None)
    if db is None:
        return default
    try:
        from thirties_core.settings import Settings
        value = Settings(db).get(key)
    except Exception:
        return default
    return default if value is None else value


def _profile(manager: Any) -> str:
    """The account folder: this device's setting, else the config's."""
    chosen = _setting(manager, PROFILE_SETTING, None)
    if chosen is not None:
        return str(chosen)
    assistant = getattr(getattr(manager.scheduler, "config", None), "assistant", None)
    return str(getattr(assistant, "agent_cli_profile", "") or "")


def _since_last_turn(manager: Any, set_up: str, waiting: int) -> str:
    """What changed without the agent since its last reply, as plain lines ('' when nothing): what's due today
    before the day is built (``set_up``: routines and anchors, as facts to place), what the app did in the person's
    name (its own placements, messages it sent) and what they did by hand in their lists."""
    lines: List[str] = []
    if set_up:
        lines.append(f"Day not yet set up — due today (for you to place when building the day): {set_up}")
    assistant = getattr(manager.tools, "assistant", None)
    if assistant is not None and hasattr(assistant, "unhomed_today_lines"):
        try:
            unhomed = assistant.unhomed_today_lines()
            if unhomed:
                lines.append("Lines typed directly on Today with no home list yet (file each onto the right list or "
                             "Drop Box, or ask once if it's just for today): " + "; ".join(unhomed[:8]) + ".")
        except Exception:
            pass
    said: List[str] = []
    for m in reversed(manager.brain.messages):
        if m.get("kind") == KIND:
            break
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and len(said) < MAX_SAID:
            said.append(m["content"].strip()[:600])
    lines += [f"The app sent them: {s}" for s in reversed(said)]
    db = manager.scheduler.state_db
    last = db.get_sync_meta(LAST_END)
    if last:
        from thirties_core.joplin_writeback import WriteLog
        changes = [f"{w['note_title'] or 'a list'} ({w['op'].get('op', 'change')})"
                   for w in WriteLog(db).since(last) if w["ok"]]
        if changes:
            lines.append("Changes to their lists since: " + "; ".join(changes[:8]) + ".")
        lines += _app_placements(db, last)
    if waiting:
        lines.append(f"{waiting} message(s) wait for you in to-agent/.")
    return "\n".join(f"- {line}" for line in lines)


def _app_placements(db: Any, since: str, limit: int = 8) -> List[str]:
    """Changes recorded by the app since ``since`` (journal origin 'app': routines and anchors placed)."""
    try:
        from thirties_core.verbs.journal import ensure_schema
        ensure_schema(db)
        with db._get_connection() as conn:
            rows = conn.execute("SELECT undo_id, summary FROM verb_calls WHERE origin = 'app' AND ok = 1 "
                                "AND dry_run = 0 AND at > ? ORDER BY at LIMIT ?", (since, limit)).fetchall()
    except Exception as e:
        logger.warning("Couldn't read the app's own changes: %s", e)
        return []
    return [f"The app changed: {r['summary']} [{r['undo_id']}]" for r in rows if r["summary"]]


def _first_turn_of_the_day(manager: Any) -> bool:
    """True when the last agent turn ended before this day began (or there has been none)."""
    last = manager.scheduler.state_db.get_sync_meta(LAST_END)
    if not last:
        return True
    try:
        ended = datetime.fromisoformat(str(last))
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)
        return ended < manager.day_plan.day_start
    except (ValueError, TypeError):
        return True


def _carry_over(manager: Any) -> str:
    """What the last few days taught, in a handful of lines for the first turn of a day: the saved rules, then the
    recent corrections (what was undone or changed back, and what they wanted instead). Facts only: nothing from a
    passing mood, and never more than ``CARRY_LINES`` lines."""
    db = manager.scheduler.state_db
    rules: List[str] = []
    try:
        from thirties_core.memory import ProfileStore
        rules = [ln.strip() for ln in ProfileStore(db).sections().get("Approved rules", "").splitlines()
                 if ln.strip()][:CARRY_RULES]
    except Exception as e:
        logger.warning("Couldn't read the saved rules: %s", e)
    corrections: List[str] = []
    try:
        from thirties_core.verbs.journal import format_corrections_for_context
        tz = getattr(manager.scheduler, "tz", None)
        corrections = format_corrections_for_context(db, days=CARRY_DAYS, limit=CARRY_LINES, tz=tz).splitlines()
    except Exception as e:
        logger.warning("Couldn't read the recent corrections: %s", e)
    return "\n".join((rules + corrections)[:CARRY_LINES])


def _wrapper(manager: Any, set_up: str, waiting: int) -> str:
    """What goes before the person's words: where the state database is, what changed since the last turn, the
    recent corrections (verbs.journal) and, on the first turn of a day, a short carry-over from the last few days,
    each under its own heading."""
    db_path = getattr(manager.scheduler.state_db, "db_path", "")
    parts = [f"(From the app, not the user. The app's state database is {db_path}.)"]
    since = _since_last_turn(manager, set_up, waiting)
    if since:
        parts.append("## SINCE YOUR LAST TURN\n" + since)
    try:
        from thirties_core.verbs.journal import format_corrections_for_context
        tz = getattr(manager.scheduler, "tz", None)
        corrections = format_corrections_for_context(manager.scheduler.state_db, tz=tz)
    except Exception as e:
        logger.warning("Couldn't read the recent corrections: %s", e)
        corrections = ""
    if corrections:
        parts.append("## RECENT CORRECTIONS\n" + corrections)
    if _first_turn_of_the_day(manager):
        carried = _carry_over(manager)
        if carried:
            parts.append("## CARRY-OVER FROM RECENT DAYS\n" + carried)
    return "\n\n".join(parts) + "\n\n"


def take_turn(manager: Any, batch: list, via: str, *, silent: bool = False) -> Optional[tuple]:
    """(reply, True) when handled here; None when the fallback assistant takes the turn.

    When ``silent=True``, tools run and the plan refreshes while chat history and Telegram remain untouched."""
    import uuid
    from thirties_core.agent_demo import calls, claude, route, workspace
    from thirties_core.agent_demo.bridge import ToolBridge
    from thirties_core.agent_demo.session import TurnResult
    from thirties_core.engineer_notes import without_note
    setattr(manager, route.NOTICE_KEY, "")
    paused, failed, changed = route.notices(claude.CLI_NAME)
    assistant = getattr(manager.scheduler.config, "assistant", None)
    try:
        ws = workspace.prepare()
    except OSError as e:
        logger.warning("The agent's workspace couldn't be made: %s", e)
        setattr(manager, route.NOTICE_KEY, failed)
        return None
    manager._catch_up()
    set_up = route.before_the_agent(manager)  # the app's own bookkeeping, as for any turn; the agent is told of it
    head = _wrapper(manager, set_up, workspace.waiting(ws))
    before = len(manager.brain.messages)
    if not silent:
        for item in batch:
            manager.brain.messages.append({"role": "user", "content": item.text})
    shield = _truthy(_setting(manager, SHIELD_SETTING, False))
    text = "\n".join(i.text for i in batch)
    if shield:
        from thirties_core.privacy import SHIELD
        text = SHIELD.redact_prompt(text)
        head = SHIELD.redact_prompt(head)
    said = f"[{via}] " + " / ".join(without_note(i.text) for i in batch)  # the cause the journal keeps for each change
    agent_calls = calls.make_calls(manager, said, uuid.uuid4().hex)
    named = workspace.sent(ws)
    prompt_lead = (
        "Direct UI action (silent mode; apply changes immediately and reply with a single short confirmation):\n"
        if silent else "The user:\n"
    )
    try:
        with ToolBridge(ws / "app.sock", lambda name, args: calls.call(agent_calls, shield, name, args)):
            result = claude.run(ws, head + prompt_lead + text, manager.day_plan.target_date, _profile(manager),
                                getattr(assistant, "agent_model", ""), getattr(assistant, "agent_cli_effort", ""),
                                float(getattr(assistant, "agent_timeout_seconds", 0) or 600.0))
    except Exception as e:
        logger.exception("The agent's turn failed")
        result = TurnResult(False, error=str(e))
    manager.scheduler.state_db.set_sync_meta(LAST_END, datetime.now(timezone.utc).isoformat())
    new = sorted(n for n, stamp in workspace.sent(ws).items() if named.get(n) != stamp)
    workspace.ping(str(_setting(manager, PING_SETTING, "")), ws, new)
    if agent_calls.writes:
        route._refresh(manager)
        if agent_calls.plan_set:
            route.morning_built(manager, manager.day_plan.target_date)
    if not result.ok:
        if not silent:
            del manager.brain.messages[before:]
        if agent_calls.writes:  # it changed things and then failed: say so, never hand the same words to another model
            if silent:
                return changed, True
            for item in batch:
                manager.brain.messages.append({"role": "user", "content": item.text})
            return route._store(manager, batch, before, changed, via), True
        route._hand_over(manager, ws, paused if result.quota else failed, result.error[:200])
        return None
    route._set_told(ws, False)
    reply = result.reply or route.EMPTY_REPLY
    if shield:
        from thirties_core.privacy import SHIELD
        reply = SHIELD.restore(reply)
    if silent:
        return reply, True
    return route._store(manager, batch, before, reply, via), True


def undo_last(manager: Any) -> str:
    """The undo command: the last change taken back, by the same `undo` verb the agent has."""
    from thirties_core.agent_demo import calls, route
    report = calls.make_calls(manager, UNDO_COMMAND, origin="user_command").verb("undo", {"id": "last"})
    if report.get("ok"):
        route._refresh(manager)
        return str(report.get("summary") or "Done.")
    return str((report.get("error") or {}).get("message") or "Nothing could be taken back.")
