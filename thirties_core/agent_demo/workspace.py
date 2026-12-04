"""The agent's workspace folder (0700, beside the old agent workspace in the app's data folder):

    job-note.md      the short note it is told its job in (read-only; written by the app)
    blueprint/       a read-only copy of the app's code and docs, refreshed when they change
    bin/             thirties-tool, its one command for reaching the app
    notes/           its plain-text notes of facts, and rules the user agreed to
    to-agent/        one small text file per message for it
    from-agent/      one small text file per message from it; a new one sends one line to the engineers (ping)
    app.sock         the app's side of the two commands, there only while a turn runs
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List

HERE = Path(__file__).resolve().parent
FOLDER = "agent-demo"
COPIED = ("thirties_core", "src", "thirties", "docs", "AGENTS.md", "README.md")  # what the blueprint holds, from the repo's root
LEFT_OUT = shutil.ignore_patterns("__pycache__", "*.pyc", "model_ladder", "day_scripts")


def workspace_dir() -> Path:
    from thirties_core.agent_demo.session import agent_dir
    return agent_dir().parent / FOLDER


def _put(path: Path, text: str, mode: int) -> None:
    """A file written when it differs, and left read-only (or executable) as asked."""
    if not path.is_file() or path.read_text() != text:
        path.unlink(missing_ok=True)
        path.write_text(text)
    os.chmod(path, mode)


def prepare() -> Path:
    ws = workspace_dir()
    ws.mkdir(parents=True, exist_ok=True)
    os.chmod(ws, 0o700)
    for sub in ("bin", "notes", "to-agent", "from-agent"):
        (ws / sub).mkdir(mode=0o700, exist_ok=True)
        os.chmod(ws / sub, 0o700)
    _put(ws / "job-note.md", (HERE / "job_note.md").read_text(), 0o444)
    _put(ws / "bin" / "thirties-tool", (HERE / "client.py").read_text(), 0o700)
    (ws / "bin" / "thirties-write").unlink(missing_ok=True)  # an older command, replaced by the lists verb
    refresh_blueprint(ws)
    return ws


def _walk(top: Path, files: int, folders: int) -> None:
    for here, dirs, names in os.walk(top, topdown=False):
        for n in names:
            os.chmod(Path(here, n), files)
        os.chmod(here, folders)


def _fingerprint(root: Path) -> str:
    """Changes whenever the app's code or docs do: how many files, and the newest one's time."""
    stamps = [p.stat().st_mtime_ns for name in COPIED for p in
              ([root / name] if (root / name).is_file() else (root / name).rglob("*")) if p.is_file()]
    return f"{len(stamps)}:{max(stamps, default=0)}"


def refresh_blueprint(ws: Path) -> None:
    """The app's code and docs, copied in read-only; copied again only when they changed."""
    import thirties_core
    root = Path(thirties_core.__file__).resolve().parent.parent
    target, stamp = ws / "blueprint", ws / "blueprint.version"
    key = _fingerprint(root)
    if target.is_dir() and stamp.is_file() and stamp.read_text() == key:
        return
    if target.exists():
        _walk(target, 0o644, 0o755)
        shutil.rmtree(target)
    target.mkdir()
    for name in COPIED:
        src = root / name
        if src.is_dir():
            shutil.copytree(src, target / name, ignore=LEFT_OUT)
        elif src.is_file():
            shutil.copy2(src, target / name)
    _walk(target, 0o444, 0o555)
    stamp.write_text(key)


def waiting(ws: Path) -> int:
    """How many messages wait in to-agent/."""
    return sum(1 for p in (ws / "to-agent").iterdir() if p.is_file())


def sent(ws: Path) -> Dict[str, int]:
    """The messages in from-agent/ (name to time), to tell new ones apart after a turn."""
    return {p.name: p.stat().st_mtime_ns for p in (ws / "from-agent").iterdir() if p.is_file()}


def ping(command: str, ws: Path, names: List[str]) -> None:
    """One line to the engineers about new messages from the agent: ``command`` (the device setting) is run on the host
    with the line on its standard input. Nothing runs when it's empty; a failure is only logged."""
    import logging
    from thirties_core.agent_demo.session import in_flatpak
    if not command.strip() or not names:
        return
    line = (f"Thirties agent demo left {len(names)} new note(s) in {ws / 'from-agent'}: {', '.join(names[:5])}. "
            "Evidence only; nothing to start.")
    cmd = ["sh", "-c", command]
    if in_flatpak():
        cmd = ["flatpak-spawn", "--host"] + cmd
    try:
        subprocess.run(cmd, input=line, text=True, capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        logging.getLogger(__name__).warning("The agent demo's ping to the engineers didn't go: %s", e)
