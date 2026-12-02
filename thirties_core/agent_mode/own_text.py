"""Agent mode and the person's own text in Joplin: the app's own copies may change freely, the person's own lines only
when they named the line or saw the change first.

Every Joplin write goes through joplin_writeback.JoplinWriter.submit. During an Agent mode turn (``agent_turn`` is
set by AgentTools.call), a write that would rewrite, remove or move an existing line is checked here first:

- **The app's own copies** change freely: a line on the Today note that the app put there, i.e. linked to its home
  item (today.TodayLinks) or added by one of the app's own writes to that note (the write log, joplin_writes: an
  added line, a step put under an item, a line Agent mode added). Stored facts only; no words are read.
- **Every other line is the person's own text.** A change to one isn't written: it's held under an id with its exact
  before and after, and the model is told to show it and ask. ``confirm_change`` writes a held change either
  - in the next turn after the one that proposed it (the person has seen it; whether their answer is a yes is the
    model's reading), or
  - in the same turn, with a quote of the person's words that is in their message and holds the line's own text (a
    substring fact, as add_source checks a citation; not a reading of what the words mean). A quote that doesn't
    match falls back to asking.
- Adding a line, and ticking or unticking a box, change none of the person's words: they go through as before
  (journaled; UNDO_COMMAND takes the last one back). Regular mode is untouched.

A confirmed change of the person's own text is journaled like any Agent mode edit, so UNDO_COMMAND reverses it, and
a summary footer lists every modified entry in the reply (route.with_own_changes).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

HELD_FILE = "held-changes.json"
LOG_FILE = "own-text-log.jsonl"  # the guard's record: held, written, refused, dropped
KEEP = timedelta(days=3)  # a held change nobody confirmed is dropped after this
# Writes that rewrite, remove or move an existing line (joplin_writeback op kinds). Adding, ticking, unticking,
# filing a done line in the Done note and the morning's own resets aren't among them.
CHANGES_TEXT = {"remove", "rename", "split", "move", "move_many", "file_dropped", "clear_ticked"}
AGENT_CHANGES_TEXT = {"edit_line", "remove_line"}  # an agent_edit's verbs that do
APP_ADDS = {"add_task", "break_down"}  # write kinds whose added lines are the app's own
CONFIRMED = "_own_text_confirmed"  # set on a held change being written by confirm_change
NEXT_TURN = "_own_text_next_turn"  # set when it was confirmed in a later turn than the one that proposed it


class AgentTurn:
    """Metadata for an active Agent mode turn: identifier, user text, workspace directory."""

    def __init__(self, turn_id: str, said: str, workspace: Optional[Path]) -> None:
        self.id = turn_id
        self.said = said
        self.workspace = workspace
        self.changed: List[str] = []  # the person's own lines changed this turn, said under the reply


agent_turn: contextvars.ContextVar[Optional[AgentTurn]] = contextvars.ContextVar("agent_turn", default=None)

_BOX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")


def norm(text: Any) -> str:
    """A line's own words, for comparing: no indent, bullet or box, spacing collapsed, any case."""
    return " ".join(_BOX.sub("", str(text or "")).split()).lower()


def _today_note_id(db: Any) -> str:
    from thirties_core.lists import ListCatalog
    try:
        roles = ListCatalog(db).roles()
    except Exception:
        return ""
    return next((nid for nid, row in roles.items() if row.get("role") == "today"), "")


def managed_lines(db: Any, note_id: str) -> set:
    """The lines (norm) on ``note_id`` that the app itself put there: only ever on the Today note."""
    if not note_id or note_id != _today_note_id(db):
        return set()
    out = set()
    try:
        from thirties_core.today import TodayLinks
        out |= {norm(link["today_title"]) for link in TodayLinks(db).all()}
    except Exception as e:
        logger.warning("Couldn't read the Today links: %s", e)
    try:
        with db._get_connection() as conn:
            rows = conn.execute("SELECT op, added FROM joplin_writes WHERE ok = 1 AND note_id = ?",
                                (note_id,)).fetchall()
    except Exception as e:  # no write log yet: only the links count
        logger.warning("Couldn't read the write log: %s", e)
        rows = []
    for raw_op, added in rows:
        try:
            op = json.loads(raw_op or "{}")
            lines = json.loads(added or "[]")
        except ValueError:
            continue
        if op.get("op") in APP_ADDS or (op.get("op") == "agent_edit" and op.get("verb") == "add_line"):
            out |= {norm(line) for line in lines if norm(line)}
    return out


def _targets(op: Dict[str, Any]) -> Optional[List[str]]:
    """The existing lines a write would rewrite, remove or move; None when it changes none of them."""
    kind = op.get("op")
    if kind == "agent_edit":
        return [str(op.get("_expect") or "")] if op.get("verb") in AGENT_CHANGES_TEXT else None
    if kind not in CHANGES_TEXT:
        return None
    if kind == "move_many":  # its items, each {"title", "occurrence"}; "title" is the list's own
        return [str(i.get("title") if isinstance(i, dict) else i) for i in (op.get("items") or [])] or \
            [str(op.get("title") or "")]
    if kind == "clear_ticked":
        return [str(t) for t in (op.get("only") or [])] or ["(every ticked line)"]
    return [str(op.get("title") or "")]


def _held_path(turn: AgentTurn) -> Optional[Path]:
    return (turn.workspace / HELD_FILE) if turn.workspace is not None else None


def log(turn: AgentTurn, event: str, hid: str, **fields: Any) -> None:
    """The guard's own record, one line per event: held, written, refused, dropped (LOG_FILE, in the workspace)."""
    if turn.workspace is None:
        return
    path = turn.workspace / LOG_FILE
    with path.open("a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "event": event, "id": hid,
                            "turn": turn.id, **fields}, ensure_ascii=False) + "\n")
    path.chmod(0o600)


def load_held(turn: AgentTurn) -> Dict[str, Dict[str, Any]]:
    """The held changes still open (less than KEEP old; end_turn drops the rest sooner)."""
    path = _held_path(turn)
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    cutoff = (datetime.now(timezone.utc) - KEEP).isoformat()
    return {k: v for k, v in data.items() if isinstance(v, dict) and str(v.get("at") or "") >= cutoff}


def end_turn(turn: AgentTurn) -> List[str]:
    """As a turn ends: a held change proposed in an earlier turn and not confirmed in this one (the person said no,
    or moved on) is dropped, and logged as dropped. One proposed this turn waits for the next. Returns the ids."""
    held = load_held(turn)
    gone = [k for k, v in held.items() if v.get("turn") != turn.id]
    for k in gone:
        log(turn, "dropped", k, lines=held[k].get("lines"))
        del held[k]
    if gone:
        save_held(turn, held)
    return gone


def save_held(turn: AgentTurn, held: Dict[str, Dict[str, Any]]) -> None:
    path = _held_path(turn)
    if path is None:
        return
    path.write_text(json.dumps(held, indent=1, ensure_ascii=False) + "\n")
    path.chmod(0o600)


def check(op: Dict[str, Any], db: Any, note_title: str = "") -> str:
    """Return empty string when allowed; otherwise return a hold notice carrying the change id."""
    turn = agent_turn.get()
    if turn is None or op.get(CONFIRMED):
        return ""
    targets = _targets(op)
    if targets is None:
        return ""
    copies = managed_lines(db, str(op.get("note_id") or ""))
    if copies and all(norm(t) in copies for t in targets):
        return ""  # only the app's own copies on Today
    held = load_held(turn)
    hid = uuid.uuid4().hex[:8]
    clean = {k: v for k, v in op.items() if not k.startswith("_") or k in ("_expect",)}
    held[hid] = {"op": clean, "turn": turn.id, "at": datetime.now(timezone.utc).isoformat(),
                 "note": note_title or str(op.get("note_title") or op.get("title") or ""), "lines": targets,
                 "after": str(op.get("text") or op.get("new_title") or "")}
    save_held(turn, held)
    log(turn, "held", hid, note=held[hid]["note"], lines=targets, after=held[hid]["after"], op=op.get("op"))
    what = "; ".join(t.strip() for t in targets)
    return (f"held, not written: {what} is the user's own text (change id {hid}). Tell them exactly what you'd "
            "change and ask. If their message this turn names that line, confirm_change with this id and a quote "
            "of their words naming it writes it now; otherwise confirm_change with this id in their next turn, once "
            "they've agreed.")


def may_confirm(entry: Dict[str, Any], turn: AgentTurn, quote: str = "") -> str:
    """Return empty string when confirmation passes; otherwise return a refusal message."""
    if entry.get("turn") != turn.id:
        return ""  # proposed in an earlier turn: the user has seen it
    said, q = norm(turn.said), norm(quote)
    if not q:
        return ("not yet: deferred edit created during this turn. Present the proposed edit first, "
                "or supply an exact quote naming that entry.")
    if q not in said:
        return "not written: that quote isn't in the user's message this turn. Ask them instead."
    if not all(norm(line) and norm(line) in q for line in entry.get("lines") or []):
        return ("not written: cited excerpt doesn't name the line verbatim. Present the edit awaiting approval; "
                "reconfirm next turn.")
    return ""


def changed_line(names: Iterable[str]) -> str:
    """Format the reply footer listing user-authored list entries modified during this turn."""
    names = [n for n in names if n]
    if not names:
        return ""
    from thirties_core.agent_mode import UNDO_COMMAND
    return ("Changed in your own lists: " + "; ".join(names) + f". Send {UNDO_COMMAND} to take the last change back.")


__all__ = ["AgentTurn", "agent_turn", "managed_lines", "changed_line", "check", "end_turn", "load_held", "log",
           "may_confirm", "norm", "save_held", "CONFIRMED", "NEXT_TURN", "HELD_FILE", "LOG_FILE"]
