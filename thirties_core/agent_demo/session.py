"""Per-turn session state: working folder, daily conversation ids, and turn output."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

AGENT_DIR_ENV = "THIRTIES_AGENT_DIR"  # tests point this at a temporary folder
WORKSPACE_NAME = "agent"  # the folder's name, in the app's data folder (the agent's own workspace is its sibling)


def agent_dir() -> Path:
    """The agent's folder in the app's data folder, created 0700 (and tightened to 0700 if it was looser)."""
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


class Conversations:
    """Daily conversation id file under the configured directory."""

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
    # what the run reported about itself, when it does
    duration_ms: int = 0
    cost_usd: float = 0.0
    usage: Dict[str, Any] = field(default_factory=dict)


def in_flatpak() -> bool:
    return Path("/.flatpak-info").exists() or bool(os.environ.get("FLATPAK_ID"))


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
