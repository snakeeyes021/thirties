"""What the agent's two commands reach inside the app, while a turn runs (agent_mode/bridge.py serves the socket).

The app's own tool verbs (agent_mode/tools.py) are called as they are, with the two holds that mode adds left out:
a person's own lines change without waiting for a confirmation, and routine notes can be written. Every list write
still goes through JoplinWriter.submit and into the journal that /agent-undo reads. Reads are plain. With the
privacy shield setting on, what goes back and forth is shielded as in the other modes; off (the default), it isn't.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

from thirties_core.agent_mode import tools as t
from thirties_core.agent_mode.tools import AgentTools, Journal, ToolError

logger = logging.getLogger(__name__)

# What the agent may call by name: the app's own reads and writes, minus the held-change confirmation and its notes
OWN = tuple(n for n in t.OWN_TOOLS if n not in t.NOTES_TOOLS and n != "confirm_change")
WRITES = tuple(n for n in t.WRITE_TOOLS if n in OWN) + t.REGULAR_WRITE


class OpenTools(AgentTools):
    """The app's tool verbs without the holds of the old mode."""

    def own_turn(self):
        return None  # no hold on the person's own lines (own_text.check does nothing without a turn record)

    def _guard_note(self, note_id: str) -> None:
        return None


def make_tools(manager: Any) -> OpenTools:
    """The verbs for this person: the same wiring as route.tools_for, and the same journal, so /agent-undo works."""
    from thirties_core.agent_mode import route
    from thirties_core.agent_mode.session import agent_dir
    from thirties_core.joplin_writeback import JoplinWriter
    scheduler, joplin = manager.scheduler, manager.joplin_engine

    def writer():
        api = getattr(joplin, "api_client", None) if joplin is not None else None
        return None if scheduler is None or api is None else JoplinWriter(scheduler.config, scheduler.state_db, api)

    return OpenTools(scheduler, joplin, writer, Journal(route.journal_path(agent_dir())),
                     day=lambda: manager.day_plan.target_date,
                     on_plan_set=lambda day: route.morning_built(manager, day),
                     regular=lambda name, args: route.run_regular(manager, name, args))


def tool_list() -> List[Dict[str, str]]:
    from thirties_core.agent_mode.tools_server import TOOLS
    own = [{"name": s["name"], "description": s["description"]} for s in TOOLS if s["name"] in OWN]
    regular = [{"name": s["name"], "description": s["description"]} for s in t.regular_tool_schemas()]
    return own + regular


def write_op(tools: AgentTools, op: Any) -> Dict[str, Any]:
    """One of the writer's own change kinds, as it takes them: written now or queued, and journaled for undo."""
    writer = tools._writer_factory()
    if writer is None or not getattr(writer, "allowed", False):
        raise ToolError("Changing the lists is turned off on this device (Preferences, Tasks).")
    if not isinstance(op, dict) or not op.get("op"):
        raise ToolError("An --op needs a JSON object with an \"op\" kind.")
    op = {k: v for k, v in op.items() if not str(k).startswith("_")}
    op = writer.stamp(op)
    state, msg = writer.submit(op)
    if state not in ("done", "queued"):
        raise ToolError(msg or "The change didn't go through.")
    entry = {"kind": "note", "verb": str(op["op"]), "args": {"op": op}}
    if state == "queued":
        tools.journal.append({**entry, "note_id": op.get("note_id"), "title": str(op.get("title") or ""),
                              "queued": op["_id"], "before": "", "after": ""})
    for note_id, title, before, after in [e for e in getattr(writer, "last_edits", []) if e[0]]:
        tools.journal.append({**entry, "note_id": note_id, "title": title, "before": before, "after": after})
    return {"ok": True, state: msg or "written"}


def call(tools: OpenTools, shield: bool, name: str, args: Dict[str, Any]) -> str:
    """One call from the agent's commands: the reply as JSON text ("error" in it when it didn't work)."""
    args = t.restored(dict(args or {})) if shield else dict(args or {})
    try:
        if name == "tools":
            result: Any = {"tools": tool_list()}
        elif name == "op":
            result = write_op(tools, args.get("op"))
        elif name in OWN:
            result = getattr(tools, f"t_{name}")(**args)
        elif name in t.REGULAR_TOOLS:
            result = {"result": tools._regular(name, args)}
        else:
            return json.dumps({"error": f"no tool named {name!r}; thirties-tool lists them"})
    except ToolError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    except TypeError as e:
        return json.dumps({"error": f"bad arguments for {name}: {e}"}, ensure_ascii=False)
    except Exception as e:  # say what broke; never take the socket down
        logger.exception("Agent demo call %s failed", name)
        return json.dumps({"error": f"{name} failed: {e}"}, ensure_ascii=False)
    if name == "op" or name in WRITES:
        tools.writes += 1
    return json.dumps(t.shielded(result) if shield else result, ensure_ascii=False)
