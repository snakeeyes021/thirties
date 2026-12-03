"""Agent demo mode: a developer switch under Agent mode that gives the turn to a plain `claude` run (docs/AGENT_DEMO.md).

The app is the display; the agent is the crew behind it. A turn is the person's message, the agent's reply and
whatever it changed, with no rules of the app's between them. The only thing added to what the person said is what
the app itself did in their name since the last turn (a day set up, messages it sent, changes to their lists), and
whether the agent has messages waiting. When the agent can't answer (no program, no profile, its usage limit, an
error) the turn goes to the regular assistant, with the usual one-line notice.

Off by default. On with the device setting ``assistant.agent_demo`` (Preferences, Developer options) while the
Assistant is set to One-shot agent mode, or THIRTIES_AGENT_DEMO=1. ``assistant.agent_demo_shield`` (off) is the one
switch for the privacy shield on this path; ``assistant.agent_demo_ping`` is the host command that gets the engineers' line.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

SETTING = "assistant.agent_demo"
SHIELD_SETTING = "assistant.agent_demo_shield"
PING_SETTING = "assistant.agent_demo_ping"
ENV = "THIRTIES_AGENT_DEMO"
LAST_END = "agent_demo_last_turn_end"  # the app's own record of when the last turn ended
KIND = "gemini_run"  # how the conversation marks an agent's reply (route._store)
MAX_SAID = 10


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


def for_manager(manager: Any) -> bool:
    if os.environ.get(ENV, "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return str(_setting(manager, SETTING, False)).strip().lower() in ("1", "true", "yes", "on")


def _since_last_turn(manager: Any, set_up: str, waiting: int, ws: Any) -> str:
    """What the app did in the person's name since the agent's last reply, as plain lines ('' when nothing)."""
    lines: List[str] = []
    if set_up:
        lines.append(f"The app set up the day: {set_up}")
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
    if waiting:
        lines.append(f"{waiting} message(s) wait for you in to-agent/.")
    return "\n".join(f"- {line}" for line in lines)


def take_turn(manager: Any, batch: list, via: str) -> Optional[tuple]:
    """(reply, True) when the agent answered; None when the regular assistant takes the turn."""
    from thirties_core.agent_demo import calls, claude, workspace
    from thirties_core.agent_mode import route
    from thirties_core.agent_mode.bridge import ToolBridge
    from thirties_core.agent_mode.session import TurnResult
    setattr(manager, route.NOTICE_KEY, "")
    paused, failed, changed = route.notices(claude.CLI_NAME)
    assistant = getattr(manager.scheduler.config, "assistant", None)
    try:
        ws = workspace.prepare()
    except OSError as e:
        logger.warning("The agent demo's workspace couldn't be made: %s", e)
        setattr(manager, route.NOTICE_KEY, failed)
        return None
    manager._catch_up()
    set_up = route.before_the_agent(manager)  # the app's own bookkeeping, as for any turn; the agent is told of it
    context = _since_last_turn(manager, set_up, workspace.waiting(ws), ws)
    before = len(manager.brain.messages)
    for item in batch:
        manager.brain.messages.append({"role": "user", "content": item.text})
    shield = str(_setting(manager, SHIELD_SETTING, False)).strip().lower() in ("1", "true", "yes", "on")
    text = "\n".join(i.text for i in batch)
    if shield:
        from thirties_core.privacy import SHIELD
        text = SHIELD.redact_prompt(text)
    db_path = getattr(manager.scheduler.state_db, "db_path", "")
    head = f"(From the app, not the user. The app's state database is {db_path}.\n{context})\n\n" if context else \
        f"(From the app, not the user. The app's state database is {db_path}.)\n\n"
    tools = calls.make_tools(manager)
    named = workspace.sent(ws)
    try:
        with ToolBridge(ws / "app.sock", lambda name, args: calls.call(tools, shield, name, args)):
            result = claude.run(ws, head + "The user:\n" + text, manager.day_plan.target_date,
                                getattr(assistant, "agent_cli_profile", ""), getattr(assistant, "agent_model", ""),
                                getattr(assistant, "agent_cli_effort", ""),
                                float(getattr(assistant, "agent_timeout_seconds", 0) or 600.0))
    except Exception as e:
        logger.exception("The agent demo turn failed")
        result = TurnResult(False, error=str(e))
    manager.scheduler.state_db.set_sync_meta(LAST_END, datetime.now(timezone.utc).isoformat())
    new = sorted(n for n, stamp in workspace.sent(ws).items() if named.get(n) != stamp)
    workspace.ping(str(_setting(manager, PING_SETTING, "")), ws, new)
    if tools.writes:
        route._refresh(manager)
    if not result.ok:
        del manager.brain.messages[before:]
        if tools.writes:  # it changed things and then failed: say so, never hand the same words to another model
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
    return route._store(manager, batch, before, reply, via), True
