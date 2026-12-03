"""One turn of the agent: the `claude` program run directly, with its own system prompt and its normal tools.

What it is given: the folder its login lives in (``agent_cli_profile``, chosen on purpose, never the program's
default), the job note added to the end of its system prompt, and the workspace as its working folder. What it is
not given: the person's own instruction files, settings, hooks and skills for the program (they are written for
engineers' work, and would load a long prompt on every turn). Its tools are all of the program's, with no
permission prompts. The day's conversation is resumed from one turn to the next. The call is made like the older
modes' second brain: on the host from inside the Flatpak, stream-json on stdin and stdout, a timeout, one line in
the calls ledger.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import date
from pathlib import Path
from typing import List, Optional

from thirties_core.agent_mode.claude_brain import (CLI_NAME, EFFORTS, LIMIT, NO_PROFILE, PROFILE_ENV, cli_model,
                                                   cli_outcome, find_cli, read_cli_output)
from thirties_core.agent_mode.session import Conversations, TurnResult, in_flatpak

logger = logging.getLogger(__name__)

CALLER = "agent-demo"
NO_PROGRAM = "The model's program can't be found on this computer."
TOO_LONG = "No answer arrived before the time limit."
FAILED_RUN = "The run stopped with an error."
OFF = ("CLAUDE_CODE_DISABLE_CLAUDE_MDS=1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1")  # its own notes are in notes/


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
    from thirties_core.agent_mode.claude_brain import chosen_profile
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
