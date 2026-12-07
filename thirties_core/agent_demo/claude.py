"""One turn of the agent: the `claude` program run directly, with its own system prompt and its normal tools.

What it is given: the folder its login lives in (``agent_cli_profile``, chosen on purpose, never the program's
default), the job note added to the end of its system prompt, and the workspace as its working folder. What it is
not given: the person's own instruction files, settings, hooks and skills for the program (they are written for
engineers' work, and would load a long prompt on every turn). Its tools are all of the program's, with no
permission prompts. The day's conversation is resumed from one turn to the next. The call is made on the host
from inside the Flatpak, with stream-json on stdin and stdout, a timeout, and one line in
the calls ledger.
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

from thirties_core.agent_demo.session import Conversations, TurnResult, _events, in_flatpak

logger = logging.getLogger(__name__)

CALLER = "agent-demo"
CLI_NAME = "claude"  # the program's name
DEFAULT_CLI_MODEL = "sonnet"  # an alias the program resolves to the latest model of that name
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # what --effort takes; anything else is left out
# The program's own variable for the folder it signs in from: always set, to the one chosen in the settings
PROFILE_ENV = "CLAUDE_CONFIG_DIR"
NO_PROFILE = ("No account folder is chosen for Claude (Preferences, Assistant), so it doesn't run: it never "
              "falls back on whichever one its command line would pick by itself.")
# How the program says a run was stopped by its plan's limits (it also sends a "rejected" rate-limit event)
LIMIT_RE = re.compile(r"usage limit|rate.?limit|\b429\b|too many requests", re.IGNORECASE)
LIMIT = "limit"  # the ledger's outcome for a run its plan's limits stopped
NO_PROGRAM = "The model's program can't be found on this computer."
TOO_LONG = "No answer arrived before the time limit."
FAILED_RUN = "The run stopped with an error."
OFF = ("CLAUDE_CODE_DISABLE_CLAUDE_MDS=1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1")  # its own notes are in notes/


def find_cli(custom_path: Optional[str] = None) -> Optional[str]:
    """The program: a path given, else on PATH, else where its installer puts it, else (inside the Flatpak) on the
    host. The test package replaces this function, so tests call look_for_cli."""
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
    """Where the program is on the host. Inside the Flatpak the host's own folders can't be seen, so the host is
    asked; the program then runs there as well (command)."""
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
    """The model it's asked for: the setting's, unless that's empty or one of Gemini's names (agent_model may still
    hold one from an earlier mode)."""
    model = (model or "").strip()
    return model if model and not model.lower().startswith("gemini") else DEFAULT_CLI_MODEL


def chosen_profile(profile: str) -> str:
    """The account folder from the settings, as an absolute path, or '' when none was chosen. The program's own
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
    stopped it (a rejected rate-limit event, a 429, or the program's words for it); else "error"."""
    if returncode == 0 and result is not None and not result.get("is_error"):
        return "ok"
    said = f"{stderr}\n{(result or {}).get('result') or ''}\n{' '.join(map(str, (result or {}).get('errors') or []))}"
    if rejected or (result or {}).get("api_error_status") == 429 or LIMIT_RE.search(said):
        return LIMIT
    return "error"


def command(cli: str, ws: Path, profile: str, model: str, effort: str, session: Optional[str]) -> List[str]:
    cmd = ["env", *OFF, f"{PROFILE_ENV}={profile}", cli]
    if in_flatpak():
        cmd = ["flatpak-spawn", "--host", f"--directory={ws}"] + cmd
    cmd += ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--permission-mode", "bypassPermissions",
            "--setting-sources", "", "--disable-slash-commands",
            "--append-system-prompt-file", str(ws / "job-note.md"),
            "--model", model]
    if effort in EFFORTS:
        cmd += ["--effort", effort]
    if session:
        cmd += ["--resume", session]
    return cmd


def run(ws: Path, text: str, day: date, profile: str, model: str = "", effort: str = "",
        timeout: float = 600.0, runner=subprocess.run) -> TurnResult:
    """The agent's answer to ``text``, as a TurnResult (``quota`` set when its plan's limits stopped it)."""
    from thirties_core.inference import record_agy_call
    cli = find_cli(None)
    if not cli:
        return TurnResult(False, error=NO_PROGRAM)
    profile = chosen_profile(profile)
    if not profile:
        return TurnResult(False, error=NO_PROFILE)
    model = cli_model(model)
    sessions = Conversations(ws, "sessions.json")
    stdin = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    for attempt in (0, 1):
        session = sessions.get(day)
        try:
            res = runner(command(cli, ws, profile, model, (effort or "").strip().lower(), session), input=stdin,
                         capture_output=True, text=True, timeout=timeout, cwd=ws)
        except subprocess.TimeoutExpired:
            record_agy_call(f"{CLI_NAME}:{model}", "timeout", caller=CALLER)
            return TurnResult(False, error=TOO_LONG)
        except OSError as e:
            return TurnResult(False, error=f"The model's program couldn't be started: {e}")
        stdout = res.stdout if isinstance(res.stdout, str) else ""
        stderr = res.stderr if isinstance(res.stderr, str) else ""
        result, session_id, rejected = read_cli_output(stdout)
        outcome = cli_outcome(res.returncode, result, rejected, stderr)
        record_agy_call(f"{CLI_NAME}:{model}", outcome, caller=CALLER)
        r = result or {}
        if outcome == "ok":
            if session_id:
                sessions.set(day, session_id)
            return TurnResult(True, reply=str(r.get("result") or "").strip(), conversation_id=session_id,
                              duration_ms=int(r.get("duration_ms") or 0), cost_usd=float(r.get("total_cost_usd") or 0))
        said = (str(r.get("result") or "") if r.get("is_error") else "", *map(str, r.get("errors") or []), stderr)
        error = " ".join(s.strip() for s in said if s.strip())[-600:]
        if attempt == 0 and session and "no conversation found" in error.lower():
            sessions.forget(day)  # the day's session is gone on the program's side: start a new one
            continue
        return TurnResult(False, error=error or FAILED_RUN, conversation_id=session_id, quota=outcome == LIMIT)
    return TurnResult(False, error=FAILED_RUN)
