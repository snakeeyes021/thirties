"""SlmChatEngine: wraps a runtime for simple text exchanges.

Used by the nightly digest (background.py) to send messages without
running the full lenses pipeline.
"""

from __future__ import annotations

from typing import Any, Dict, List


class SlmChatEngine:
    """Thin wrapper around a ConversationRuntime for single-turn text calls.

    .chat(messages=[...]) -> {"content": str}

    messages is a list of dicts with "role" and "content" keys.
    The last user message is extracted as the user turn; earlier messages
    are summarised into the system prompt.
    """

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    def chat(self, messages: List[Dict[str, Any]], max_output_tokens: int = 400) -> Dict[str, str]:
        system, user = _split_messages(messages)
        try:
            out = self.runtime.text_call(system, user, max_output_tokens=max_output_tokens)
        except Exception:
            out = ""
        return {"content": str(out).strip()}


def _split_messages(messages: List[Dict[str, Any]]) -> tuple:
    """Return (system_str, last_user_str) from a messages list."""
    system_parts = []
    user = ""
    for m in messages:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if role == "system":
            system_parts.append(content)
        elif role == "user":
            user = content
        elif role == "assistant":
            system_parts.append(f"Assistant: {content}")
    system = "\n".join(system_parts) if system_parts else "You are a helpful assistant."
    return system, user
