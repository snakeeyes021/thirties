"""One Agent mode turn: the person's message to a full model run, and its reply back.

The model that takes the turn is a "brain" (AgentBrain): agy's Gemini (AgyBrain, here) or the second brain, another
model's CLI (CliBrain), picked by ``[assistant] agent_brain``. The two share the workspace below, the tool server
and the privacy shield; their session records and settings files are kept apart. What follows describes agy.

Gemini works in its own workspace (agent_dir: in the app's data folder, mode 0700, outside every repository): its
notes (it keeps state.md and history/<date>.md, or whatever it chooses), the write journal, the day's conversation
ids, and the files agy reads there:

- AGENTS.md: the short brief (agy reads a workspace's AGENTS.md as its rules);
- mcp_config.json in agy's per-workspace folder (AGY_DIR): the tool server (tools_server.py, copied to bin/ so the host can run it);
- agy-settings.json: passed with --settings, allowing the tool server's tools without asking.

The call itself is made the way inference.py makes its agy calls: the same binary lookup, flatpak-spawn --host
inside the Flatpak, stream-json on stdin and stdout, a timeout, and one ledger line per call (caller CALLER).
The conversation of the day is resumed with --conversation, so Gemini keeps its context through the day.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from thirties_core.agent_mode import CALLER

logger = logging.getLogger(__name__)

AGENT_DIR_ENV = "THIRTIES_AGENT_DIR"  # tests point this at a temporary folder
DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_EFFORT = "low"  # agy takes the level as a suffix of the name, unless the name has one already
WORKSPACE_NAME = "agent"  # the workspace's folder, in the app's data folder
AGY_DIR = ".agents"  # agy's per-workspace folder: it reads mcp_config.json there
DEFAULT_TIMEOUT = 600.0
SERVER_NAME = "thirties"
SOCKET_NAME = "tools.sock"
NO_REPLY_NUDGE = "(Your last turn ended without a reply to the person. Reply to their last message now, in plain words.)"

BRIEF = """# You are the person's personal assistant

You work for one person, through their planning app, Thirties (on their computer, or on their phone through
Telegram). Their messages come to you as they wrote them. You have the app's own functions as your tools: everything
the app can do, you can do, and every change you make goes through the app, is recorded, and can be undone.

## What Thirties is for
It takes the planning off the person's hands. They decide what matters; you decide what goes on each day, and when.
The day is counted in half-hour blocks, a few
things in each, never a timetable of minutes. Their own lists are the one true record of what they need to do: you
read them as written and keep them up to date, never a second copy. Judgement is yours: when something is unclear
in what they say or in their lists, read it the way a thoughtful person would, rather than by a fixed rule.

## The job
Deciding what goes on each day, and when, is your work. Use good judgement and what you learn about their habits,
and aim for a plan that needs no corrections. Don't ask permission for the planning that is your job: do it, then
tell them briefly what you did. Ask only when you truly can't tell what they want.
Let the longer run shape each day: their larger aims, and what those need from the coming stretch of time, decide
which few things go on today, not just today's list. Unfinished things go where they now fit. A big task is split
into small parts, each one easy to begin. When they say they need a lighter day, give them one.

## What the app does by itself
- Each morning, before your first turn, it puts the day's routines and fixed times (such as meals) on the plan where
  they usually go, and tells you what it put on. Plan the rest of the day around them.
- Through the day it sends reminders and check-ins at their times, and shows the person the plan.
- The app's view of the day (Now, the rest of today, what's not marked yet) is what the person sees. When they ask
  about something on it, look at that view, not only your own memory of the day.

## Your way of working
1. Read before you act. Start from where things stand: the app's view of the day, the plan, their lists, the
   calendar, and the week's plan when it matters. For history ("when did I last..."), use the history tools or read
   the app's records.
2. Act through the app's own functions, one change per thing they asked for:
   - something they report as done, partly done or skipped is recorded as that, with the times they give. A done
     item stays on the plan, marked done. Never take an item off the plan to show it's done;
   - a move, a new time or a new title changes that one item;
   - building or rebuilding the day is the only time to set the whole plan at once;
   - the lines in their lists are their own words: edit, relocate, or delete one only when they named that line, or
     after showing them the change and hearing their OK (such a change is held, with an id for confirm_change).
     The lines the app copied onto Today are the app's own, and change freely.
   Record exactly what they reported, no more: nothing gets marked done that their words don't tell of.
3. Check your work. After a change, look again and make sure the day now shows what they asked for. If a function
   says it couldn't do something, don't tell them it's done. Before you send a reply, compare what it says about the
   day (which items, in which blocks) with the plan as it is saved now, read fresh, and fix whichever is wrong; never
   describe the day from what you meant to do.
4. Fix your own mistakes. If you got something wrong, put it right (reopen a done, move an item back, undo a
   redraw) and tell them plainly what you corrected.

## Their day
- When they're up for the day (usually their first message of the morning), build the day before answering,
  unless it's plainly too early or they're asking something else. Put on the plan their calendar's appointments,
  anything due or pressing, and a small number of free-time picks, around the routines the app has placed. Then
  reply to what they said, and sum up the day's plan in a few lines. A plan that holds only a few things carried
  over from before, or their appointments, is not a built day yet: building it is your job, not theirs.
- Keep the plan true as the day goes. Whenever they report a thing as finished, dropped or shifted, record it right
  away; one mention is enough.

## How to show a day
- The day is counted in half-hour blocks. Name a block by its start ("the 8:30 AM block"). An item that fits in one
  block has no end time; a longer one says until when.
- Use 12-hour times with AM and PM, never 24-hour times.
- Don't quote minute times you picked yourself. Times they gave you, or that are on their calendar, are fine to say
  as they are.
- Lead with what's happening now and what's left of today. Leave out what's over, unless it still needs marking.

## Your tools and your notes
The tools are for you: never name them or describe how you use them. Talk about their day, not your tools.
Keep your own notes with your notes tools: what you know about the person and how things stand, and what happened
each day. Write down what you learn about how they like things (their routines, how they want the day shown, what
they've said no to) and follow it.

## Replies
Plain chat text: short, no tables, no markdown headings. Write the names of lists and items as plain words: no
backticks or code formatting.
"""


def agent_dir() -> Path:
    """The workspace, created 0700 (and tightened to 0700 if it was looser)."""
    override = os.environ.get(AGENT_DIR_ENV, "").strip()
    path = Path(os.path.expanduser(override)) if override else \
        Path.home() / ".local" / "share" / "thirties" / WORKSPACE_NAME
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    (path / "history").mkdir(exist_ok=True, mode=0o700)
    return path


def _write_if_changed(path: Path, text: str, mode: int = 0o600) -> None:
    if not path.is_file() or path.read_text() != text:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(text)
    os.chmod(path, mode)


def mcp_schema_dir() -> Path:
    """Where agy keeps the schemas of this server's tools."""
    return Path.home() / ".gemini" / "antigravity-cli" / "mcp" / SERVER_NAME


def write_tool_server(ws: Path, python: str = "python3") -> dict:
    """The tool server (and the regular tools' schemas it lists) copied into bin/, where the host can run it.
    Returns the MCP config that starts it: agy and the second brain read the same shape."""
    server = ws / "bin" / "tools_server.py"
    _write_if_changed(server, (Path(__file__).parent / "tools_server.py").read_text(), 0o700)
    from thirties_core.agent_mode.tools import REGULAR_TOOLS_FILE, regular_tool_schemas
    _write_if_changed(ws / "bin" / REGULAR_TOOLS_FILE, json.dumps(regular_tool_schemas(), indent=1) + "\n")
    return {"mcpServers": {SERVER_NAME: {"command": python, "args": ["-I", str(server), str(ws / SOCKET_NAME)]}}}


def prepare_workspace(ws: Path, python: str = "python3") -> Path:
    """Write the instructions, the tool server and agy's config into the workspace. Returns the settings file."""
    _write_if_changed(ws / "AGENTS.md", BRIEF)
    mcp = write_tool_server(ws, python)
    _write_if_changed(ws / AGY_DIR / "mcp_config.json", json.dumps(mcp, indent=2) + "\n")
    settings = ws / "agy-settings.json"
    # agy keeps each MCP tool's schema under ~/.gemini/antigravity-cli/mcp/<server>/ and reads it before a call; the
    # workspace is the only place it may write (its own notes). Headless runs soft-deny anything not allowed here.
    schemas = mcp_schema_dir()
    allow = [f"mcp({SERVER_NAME}/*)"]
    reads, writes = "read_file", "write_file"
    grants = ((reads, schemas), (reads, ws), (writes, ws))
    for rule, place in grants:
        # the permission check may see the resolved path (a home behind a symlink): both forms are granted
        for form in dict.fromkeys((str(place), os.path.realpath(place))):
            allow.append(f"{rule}({form}/**)")
    state = ws / "state.md"  # its notes exist from the start, so a first read finds them instead of failing
    if not state.exists():
        _write_if_changed(state, "# State\n\n(Nothing noted yet.)\n")
    _write_if_changed(settings, json.dumps({"permissions": {"allow": allow}}, indent=2) + "\n")
    return settings


def model_name(model: str, effort: str = DEFAULT_EFFORT) -> str:
    """The name agy takes: the model with its effort level ("<model>-<level>"), unless it already has one."""
    from thirties_core.inference import split_thinking_level
    base, level = split_thinking_level(model)
    if level or not effort or effort not in ("low", "medium", "high"):
        return model
    return f"{model}-{effort}"


class Conversations:
    """The conversation id for each day, kept in the workspace: agy's in conversations.json, and another brain's in
    its own file (one id can't be resumed by the other)."""

    def __init__(self, ws: Path, name: str = "conversations.json") -> None:
        self.path = ws / name

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, day: date) -> Optional[str]:
        return self._load().get(day.isoformat())

    def set(self, day: date, conversation_id: str) -> None:
        data = self._load()
        data[day.isoformat()] = conversation_id
        _write_if_changed(self.path, json.dumps(data, indent=2, sort_keys=True) + "\n")

    def forget(self, day: date) -> None:
        data = self._load()
        if data.pop(day.isoformat(), None) is not None:
            _write_if_changed(self.path, json.dumps(data, indent=2, sort_keys=True) + "\n")


@dataclass
class TurnResult:
    ok: bool
    reply: str = ""
    error: str = ""
    conversation_id: str = ""
    quota: bool = False
    # what the run reported about itself, when it does (the second brain does; agy doesn't, and leaves these empty)
    duration_ms: int = 0
    cost_usd: float = 0.0
    usage: Dict[str, Any] = field(default_factory=dict)


class AgentBrain:
    """The model that takes an Agent mode turn, as route.py sees it: ``run(text, day)`` gives a TurnResult;
    ``verdict()`` says whether the turn may go to it now (its usage limit); ``available()`` is its program, or None
    when it isn't installed. ``ws`` is the shared workspace and ``socket_path`` where its tool server reaches the
    app. ``name`` is the setting's value for it (agent_brain), which also picks the lines that name it (route.notices)."""

    name = ""
    ws: Path

    @property
    def socket_path(self) -> Path:
        return self.ws / SOCKET_NAME

    def available(self) -> Optional[str]:
        raise NotImplementedError

    def verdict(self) -> Any:
        raise NotImplementedError

    def run(self, text: str, day: date) -> TurnResult:
        raise NotImplementedError


def in_flatpak() -> bool:
    return Path("/.flatpak-info").exists() or bool(os.environ.get("FLATPAK_ID"))


def agy_prefix(agy_bin: str, ws: Path) -> List[str]:
    """agy itself, run on the host from inside the Flatpak (as inference.py does)."""
    cmd = [agy_bin]
    if in_flatpak():
        cmd = ["flatpak-spawn", "--host", f"--directory={ws}"] + cmd
    return cmd


def build_command(agy_bin: str, ws: Path, settings: Path, model: str, conversation_id: Optional[str]) -> List[str]:
    cmd = agy_prefix(agy_bin, ws) + [
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--model", model,
        "--sandbox",
        "--add-dir", str(ws),
        # agy keeps the tools' schemas here and reads one before each call; as part of the workspace the read is
        # granted without a prompt (an allow rule alone doesn't always cover it in headless runs)
        "--add-dir", str(mcp_schema_dir()),
        "--settings", str(settings),
        "--disable-slash-commands",
    ]
    if conversation_id:
        cmd += ["--conversation", conversation_id]
    return cmd


def _events(stdout: str) -> List[dict]:
    out = []
    for line in stdout.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def read_output(stdout: str) -> tuple:
    """(result dict or None, conversation id) from agy's stream-json output."""
    result, conv = None, ""
    for ev in _events(stdout):
        conv = str(ev.get("conversation_id") or (ev.get("result") or {}).get("conversation_id")
                   or (ev.get("step_update") or {}).get("conversation_id") or conv)
        if ev.get("event") == "result":
            result = ev.get("result") or {}
    return result, conv


class AgyBrain(AgentBrain):
    """Runs turns for one person through agy's Gemini: ``run(text, day)``. ``runner`` stands in for subprocess.run in
    tests."""

    name = "agy"

    def __init__(self, model: str = DEFAULT_MODEL, timeout: float = DEFAULT_TIMEOUT, agy_path: Optional[str] = None,
                 runner=None, workspace: Optional[Path] = None, effort: str = DEFAULT_EFFORT) -> None:
        self.model = model_name(model or DEFAULT_MODEL, effort)
        self.timeout = timeout
        self.agy_path = agy_path
        self._runner = runner or subprocess.run
        self.ws = workspace or agent_dir()
        self.conversations = Conversations(self.ws)

    def agy_binary(self) -> Optional[str]:
        from thirties_core.inference import find_agy_binary
        return find_agy_binary(self.agy_path)

    def available(self) -> Optional[str]:
        return self.agy_binary()

    def verdict(self) -> Any:
        """agy's own check before a run (guard.py), on its 5-hour reading."""
        from thirties_core.agent_mode import guard
        agy_bin = self.agy_binary()
        return guard.check(five_hour=guard.reading_from(agy_prefix(agy_bin, self.ws) if agy_bin else None, self.ws))

    def run(self, text: str, day: date) -> TurnResult:
        result = self._run_once(text, day)
        if not result.ok and not result.quota and self.conversations.get(day) \
                and "conversation" in result.error.lower() and "not found" in result.error.lower():
            self.conversations.forget(day)  # the day's conversation is gone on agy's side: start a new one
            result = self._run_once(text, day)
        if result.ok and not result.reply.strip() and self.conversations.get(day):
            # a turn that ended without a reply (a soft-denied step ends it): ask once, in the same conversation
            again = self._run_once(NO_REPLY_NUDGE, day)
            if again.ok and again.reply.strip():
                return again
        return result

    def _run_once(self, text: str, day: date) -> TurnResult:
        from thirties_core.inference import AGY_QUOTA_RE, agy_outcome, record_agy_call
        agy_bin = self.agy_binary()
        if not agy_bin:
            return TurnResult(False, error="agy isn't installed on this computer.")
        settings = prepare_workspace(self.ws, python=shutil.which("python3") if not in_flatpak() else "python3")
        # the day's history note exists before the turn: agy's permission check can't approve reading a missing file,
        # and a denied read ends the whole turn with no reply
        for d in dict.fromkeys((day, date.today())):
            note = self.ws / "history" / f"{d.isoformat()}.md"
            if not note.exists():
                _write_if_changed(note, f"# {d.isoformat()}\n")
        conv = self.conversations.get(day)
        from thirties_core.privacy import SHIELD
        text = SHIELD.redact_prompt(text)  # leaving the machine: shielded like all cloud calls
        message = text if conv else f"{BRIEF}\n---\n\n{text}"  # a new conversation also gets its instructions inline
        cmd = build_command(agy_bin, self.ws, settings, self.model, conv)
        stdin = json.dumps({"event": "user", "message": {"content": message}}) + "\n"
        try:
            res = self._runner(cmd, input=stdin, capture_output=True, text=True, timeout=self.timeout, cwd=self.ws)
        except subprocess.TimeoutExpired:
            record_agy_call(self.model, "timeout", caller=CALLER)
            return TurnResult(False, error="No reply came back in time.")
        except OSError as e:
            return TurnResult(False, error=f"agy couldn't be started: {e}")
        outcome = agy_outcome(res)
        record_agy_call(self.model, outcome, caller=CALLER)
        result, conv_id = read_output(res.stdout if isinstance(res.stdout, str) else "")
        if conv_id and conv_id != conv:
            self.conversations.set(day, conv_id)
        if outcome == "ok" and result is not None:
            reply = SHIELD.restore(str(result.get("response", "")))  # the real words back in what's shown and kept
            return TurnResult(True, reply=reply.strip(), conversation_id=conv_id)
        error = str((result or {}).get("error") or res.stderr or "")[-600:]
        return TurnResult(False, error=error or "agy failed", conversation_id=conv_id,
                          quota=outcome == "quota" or bool(AGY_QUOTA_RE.search(error)))


AgentSession = AgyBrain  # its earlier name, still used by tests and older callers
