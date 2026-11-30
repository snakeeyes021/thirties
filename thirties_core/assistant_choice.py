"""Which assistant answers: one choice of three, shown the same in the main menu and in Preferences → Assistant.

- "slm": Thirties' own assistant, Gemma on this computer (``assistant.brain = "slm"``);
- "frontier": Thirties' assistant on Gemini, debug mode (``assistant.brain = "frontier"``), the default while the
  on-device model isn't ready (brains.DEFAULT_BRAIN);
- "agent": one-shot agent mode, each turn handed to one Gemini run on its own (agent_mode/), stored as the Agent
  mode setting on with ``assistant.brain = "frontier"``.

Picking Gemma or Gemini turns Agent mode off. While THIRTIES_AGENT_MODE=1 holds Agent mode on for the run, the
choice reads "agent" and can't be changed in the app (``held()``).
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Tuple

SLM, FRONTIER, AGENT = "slm", "frontier", "agent"
CHOICES: List[Tuple[str, str]] = [
    (SLM, "Thirties' own assistant (Gemma, on this computer)"),
    (FRONTIER, "Gemini (debug mode)"),
    (AGENT, "One-shot agent mode (Gemini, no Thirties harness)"),
]
LABELS = dict(CHOICES)
HELD = "Kept on for this run by THIRTIES_AGENT_MODE."


def current(config: Any = None, state_db: Any = None, brain: Optional[str] = None) -> str:
    """The choice the stored settings make: Agent mode on means one-shot, else the brain in use (``brain``, when
    the caller already knows it, else brains.brain_choice). Gemini on the parked pipeline reads as Gemini."""
    from thirties_core import agent_mode
    if agent_mode.is_on(config, state_db):
        return AGENT
    if brain is None:
        from thirties_core.brains import brain_choice
        brain = brain_choice(config, state_db)
    return SLM if brain == SLM else FRONTIER


def held() -> bool:
    """Agent mode is held on for this run by the environment: the choice can't be changed in the app."""
    from thirties_core import agent_mode
    return agent_mode.env_on()


def settings_for(choice: str) -> List[Tuple[str, Any]]:
    """The device settings a choice writes, in order."""
    from thirties_core import agent_mode
    if choice not in LABELS:
        raise ValueError(f"Unknown assistant choice {choice!r}")
    return [(agent_mode.SETTING, choice == AGENT), ("assistant.brain", brain_of(choice))]


def choose(choice: str, set_setting: Callable[[str, Any], None]) -> None:
    """Store a choice through ``set_setting(key, value)`` (Settings.set, or Preferences' own setter)."""
    from thirties_core import agent_mode
    for key, value in settings_for(choice):
        set_setting(key, value)
    agent_mode.forget_choice()  # the next turn reads the new Agent mode setting, not a cached one


def brain_of(choice: str) -> str:
    """The brain a choice uses (one-shot runs on Gemini; its turns skip the brain while Agent mode holds)."""
    return SLM if choice == SLM else FRONTIER


__all__ = ["SLM", "FRONTIER", "AGENT", "CHOICES", "LABELS", "HELD", "current", "held", "settings_for", "choose",
           "brain_of"]
