"""The second brain: an Agent mode turn taken by another model's command-line program (the CLI), run headless,
instead of agy's Gemini.

It works in the same workspace as agy (session.agent_dir) and reaches the app through the same tool server and
socket. What it reads there is its own, in CLI_DIR:

- brief.md: the same BRIEF agy gets, passed as the whole system prompt (--system-prompt-file);
- mcp.json: the tool server, its one allowed MCP server (--strict-mcp-config);
- settings.json: the one settings file it loads (--settings), with automatic memory off.

What it must not read is the person's own set-up for this CLI on the computer: their instruction files, the CLI's
automatic memory, their settings, hooks, plugins and skills. Those are kept out by the command itself (MEMORY_ENV,
an empty --setting-sources, --disable-slash-commands, --tools ""): with them the run's "init" event names no memory
paths. It has no built-in tools at all; its tools are the thirties server's, allowed without asking
(--allowedTools), and anything else is refused without a prompt (--permission-mode dontAsk).

One session per day: its id is kept in SESSIONS_FILE and resumed with --resume. The call is made the way agy's is:
flatpak-spawn --host inside the Flatpak, stream-json on stdin and stdout, a timeout, one ledger line per call (model
"<CLI_NAME>:<model>", caller CALLER), and the person's words through the privacy shield both ways.

The Gemini quota guard (guard.py) is agy's own reading and doesn't apply here: ``verdict`` lets every turn run, and
is where a guard on this brain's plan limits would go.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import List, Optional, Tuple

from thirties_core.agent_mode import CALLER
from thirties_core.agent_mode.session import (BRIEF, DEFAULT_TIMEOUT, NO_REPLY_NUDGE, SERVER_NAME, AgentBrain,
                                              Conversations, TurnResult, _events, _write_if_changed, agent_dir,
                                              in_flatpak, write_tool_server)

logger = logging.getLogger(__name__)

CLI_NAME = "claude"  # the program's name, and this brain's value of the agent_brain setting
DEFAULT_CLI_MODEL = "sonnet"  # an alias the CLI resolves to the latest model of that name
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # what --effort takes; anything else is left out
CLI_DIR = "cli"  # its files, in the workspace (a dot-folder of the CLI's name would be read as project settings)
SESSIONS_FILE = "cli-sessions.json"
ALLOWED_TOOLS = f"mcp__{SERVER_NAME}__*"  # every tool of the thirties server, and nothing else
# The person's instruction files and the CLI's automatic memory, kept out of the run (the CLI reads these variables)
# The CLI's own variable for the folder it signs in from: always set, to the one chosen in the settings
PROFILE_ENV = "CLAUDE_CONFIG_DIR"
NO_PROFILE = ("No profile folder is chosen for this model (agent_cli_profile), so it doesn't run: it never "
              "falls back on whichever one its command line would pick by itself.")
MEMORY_ENV = ("CLAUDE_CODE_DISABLE_CLAUDE_MDS=1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1")
# How the CLI says a run was stopped by its plan's limits (it also sends a "rejected" rate-limit event)
LIMIT_RE = re.compile(r"usage limit|rate.?limit|\b429\b|too many requests", re.IGNORECASE)
LIMIT = "limit"  # the ledger's outcome for a run its plan's limits stopped
TOO_LONG = "No answer arrived before the time limit."
FAILED_RUN = "The run stopped with an error."


def find_cli(custom_path: Optional[str] = None) -> Optional[str]:
    """The CLI: a path given, else on PATH, else where its installer puts it, else (inside the Flatpak) on the host,
    as find_agy_binary looks. The test package replaces this function, so tests call look_for_cli."""
    return look_for_cli(custom_path)


def look_for_cli(custom_path: Optional[str] = None, runner=subprocess.run) -> Optional[str]:
    if custom_path:
        expanded = Path(os.path.expanduser(custom_path))
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return str(expanded)
        if shutil.which(custom_path):
            return custom_path
    found = shutil.which(CLI_NAME)
    if found:
        return found
    from thirties_core.inference import get_host_home
    for folder in (Path.home() / ".local" / "bin", get_host_home() / ".local" / "bin", Path("/usr/local/bin"),
                   Path("/usr/bin")):
        place = folder / CLI_NAME
        if place.is_file() and os.access(place, os.X_OK):
            return str(place)
    if in_flatpak():
        return on_the_host(get_host_home(), runner)
    return None


def on_the_host(host_home: Path, runner=subprocess.run) -> Optional[str]:
    """Where the CLI is on the host. Inside the Flatpak the host's own folders (its ~/.local/bin) can't be seen, so
    the host is asked; the CLI then runs there as well (build_cli_command)."""
    for place in (host_home / ".local" / "bin" / CLI_NAME, Path("/usr/local/bin") / CLI_NAME,
                  Path("/usr/bin") / CLI_NAME):
        try:
            res = runner(["flatpak-spawn", "--host", "test", "-x", str(place)], capture_output=True, timeout=2)
        except Exception:
            continue
        if res.returncode == 0:
            return str(place)
    return None


def cli_model(model: str) -> str:
    """The model it's asked for: the setting's, unless that's empty or one of agy's Gemini names (agent_model may
    still hold one from when agy was the brain)."""
    model = (model or "").strip()
    return model if model and not model.lower().startswith("gemini") else DEFAULT_CLI_MODEL


def prepare_cli_workspace(ws: Path, python: str = "python3") -> Tuple[Path, Path, Path]:
    """Write the instructions, the tool server's MCP config and the settings the CLI reads. Returns the three files'
    paths: instructions, MCP config, settings."""
    mcp = write_tool_server(ws, python)
    for server in mcp["mcpServers"].values():
        server["type"] = "stdio"
    folder = ws / CLI_DIR
    brief, mcp_file, settings = folder / "brief.md", folder / "mcp.json", folder / "settings.json"
    _write_if_changed(brief, BRIEF)
    _write_if_changed(mcp_file, json.dumps(mcp, indent=2) + "\n")
    # automatic memory off here too, in case a CLI version stops reading the variable in MEMORY_ENV
    _write_if_changed(settings, json.dumps({"autoMemoryEnabled": False}, indent=2) + "\n")
    os.chmod(folder, 0o700)
    return brief, mcp_file, settings


def chosen_profile(profile: str) -> str:
    """The profile folder from the settings, as an absolute path, or '' when none was chosen. The CLI's own
    default folder (the one it would use with nothing set), or anything inside it, never counts as chosen, however
    the path is written: both sides are compared with every link and '..' resolved."""
    text = (profile or "").strip()
    if not text:
        return ""
    folder = Path(text).expanduser()
    if not folder.is_absolute():
        return ""
    real = Path(os.path.realpath(folder))
    default = Path(os.path.realpath(Path.home() / f".{CLI_NAME}"))
    if real == default or default in real.parents:
        return ""
    return str(folder)


def build_cli_command(cli_bin: str, ws: Path, brief: Path, mcp: Path, settings: Path, model: str,
                      effort: str, session_id: Optional[str], profile: str) -> List[str]:
    chosen = f"{PROFILE_ENV}={profile}"
    cmd = ["env", *MEMORY_ENV, chosen, cli_bin]  # env sets them on the host side of flatpak-spawn as well
    if in_flatpak():
        cmd = ["flatpak-spawn", "--host", f"--directory={ws}"] + cmd
    cmd += [
        "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",  # stream-json output needs it
        "--tools", "",  # no built-in tools: no shell, no files, no web
        "--strict-mcp-config", "--mcp-config", str(mcp),
        "--setting-sources", "",  # none of the person's own settings files (their hooks, plugins, permissions)
        "--settings", str(settings),
        "--disable-slash-commands",  # nor their skills and commands
        "--permission-mode", "dontAsk",  # what isn't allowed below is refused, never asked about
        "--allowedTools", ALLOWED_TOOLS,
        "--model", model,
        "--system-prompt-file", str(brief),
    ]
    if effort in EFFORTS:
        cmd += ["--effort", effort]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def read_cli_output(stdout: str) -> Tuple[Optional[dict], str, bool]:
    """(the final "result" event or None, the session id, whether a rate-limit event said the run was rejected)."""
    result, session, rejected = None, "", False
    for ev in _events(stdout):
        session = str(ev.get("session_id") or session)
        if ev.get("type") == "result":
            result = ev
        elif ev.get("type") == "rate_limit_event" and (ev.get("rate_limit_info") or {}).get("status") == "rejected":
            rejected = True
    return result, session, rejected


def cli_outcome(returncode: int, result: Optional[dict], rejected: bool, stderr: str) -> str:
    """What the ledger records: "ok" only for exit 0 and a result that isn't an error; LIMIT when the plan's limits
    stopped it (a rejected rate-limit event, a 429, or the CLI's words for it); else "error"."""
    if returncode == 0 and result is not None and not result.get("is_error"):
        return "ok"
    said = f"{stderr}\n{(result or {}).get('result') or ''}\n{' '.join(map(str, (result or {}).get('errors') or []))}"
    if rejected or (result or {}).get("api_error_status") == 429 or LIMIT_RE.search(said):
        return LIMIT
    return "error"


def _lost_session(error: str) -> bool:
    """The CLI's error for a --resume id it no longer has ("No conversation found with session ID: ...")."""
    return "no conversation found" in error.lower()


class CliBrain(AgentBrain):
    """Runs turns for one person through the CLI: ``run(text, day)``. ``runner`` stands in for subprocess.run in
    tests."""

    name = CLI_NAME

    def __init__(self, model: str = DEFAULT_CLI_MODEL, timeout: float = DEFAULT_TIMEOUT,
                 cli_path: Optional[str] = None, runner=None, workspace: Optional[Path] = None,
                 effort: str = "", profile: str = "") -> None:
        self.model = cli_model(model)
        self.profile = chosen_profile(profile)
        self.effort = (effort or "").strip().lower()
        self.timeout = timeout
        self.cli_path = cli_path
        self._runner = runner or subprocess.run
        self.ws = workspace or agent_dir()
        self.sessions = Conversations(self.ws, SESSIONS_FILE)

    def cli_binary(self) -> Optional[str]:
        return find_cli(self.cli_path)

    def available(self) -> Optional[str]:
        return self.cli_binary()

    def verdict(self):
        """No guard on this brain's plan limits yet (guard.py reads Gemini's): every turn runs. A turn the limits
        stop comes back with ``quota`` set, and the usual assistant takes it."""
        from thirties_core.agent_mode import guard
        return guard.Verdict(True, "this brain has no usage check of its own so far")

    def run(self, text: str, day: date) -> TurnResult:
        result = self._run_once(text, day)
        if not result.ok and not result.quota and self.sessions.get(day) and _lost_session(result.error):
            self.sessions.forget(day)  # the day's session is gone on the CLI's side: start a new one
            result = self._run_once(text, day)
        if result.ok and not result.reply.strip() and self.sessions.get(day):
            # a turn that ended without a reply: ask once, in the same session (as agy's turns are)
            again = self._run_once(NO_REPLY_NUDGE, day)
            if again.ok and again.reply.strip():
                return again
        return result

    def _run_once(self, text: str, day: date) -> TurnResult:
        from thirties_core.inference import record_agy_call
        cli_bin = self.cli_binary()
        if not cli_bin:
            return TurnResult(False, error="The model's program can't be found on this computer.")
        brief, mcp, settings = prepare_cli_workspace(
            self.ws, python=shutil.which("python3") if not in_flatpak() else "python3")
        session = self.sessions.get(day)
        from thirties_core.privacy import SHIELD
        text = SHIELD.redact_prompt(text)  # leaving the machine: shielded like all cloud calls
        if not self.profile:
            return TurnResult(False, error=NO_PROFILE)
        cmd = build_cli_command(cli_bin, self.ws, brief, mcp, settings, self.model, self.effort, session,
                                self.profile)
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
        ledger_model = f"{CLI_NAME}:{self.model}"
        try:
            res = self._runner(cmd, input=stdin, capture_output=True, text=True, timeout=self.timeout, cwd=self.ws)
        except subprocess.TimeoutExpired:
            record_agy_call(ledger_model, "timeout", caller=CALLER)
            return TurnResult(False, error=TOO_LONG)
        except OSError as e:
            return TurnResult(False, error=f"The model's program couldn't be started: {e}")
        stdout = res.stdout if isinstance(res.stdout, str) else ""
        stderr = res.stderr if isinstance(res.stderr, str) else ""
        result, session_id, rejected = read_cli_output(stdout)
        outcome = cli_outcome(res.returncode, result, rejected, stderr)
        record_agy_call(ledger_model, outcome, caller=CALLER)
        if session_id and session_id != session:
            self.sessions.set(day, session_id)
        r = result or {}
        usage = r.get("usage") if isinstance(r.get("usage"), dict) else {}
        try:
            cost = float(r.get("total_cost_usd") or 0.0)
            duration = int(r.get("duration_ms") or 0)
        except (TypeError, ValueError):
            cost, duration = 0.0, 0
        logger.info("Agent mode (%s): %s in %d ms, $%.4f", ledger_model, outcome, duration, cost)
        if outcome == "ok":
            reply = SHIELD.restore(str(r.get("result") or ""))  # the real words back in what's shown and kept
            return TurnResult(True, reply=reply.strip(), conversation_id=session_id, duration_ms=duration,
                              cost_usd=cost, usage=usage)
        said = (str(r.get("result") or "") if r.get("is_error") else "", *map(str, r.get("errors") or []), stderr)
        error = " ".join(s.strip() for s in said if s.strip())[-600:]
        why = error or FAILED_RUN
        stopped_by_plan = outcome == LIMIT
        return TurnResult(False, error=why, conversation_id=session_id, quota=stopped_by_plan, duration_ms=duration,
                          cost_usd=cost, usage=usage)
