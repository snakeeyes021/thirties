"""Compact context for the Design C lenses pipeline.

Builds a small (~5 k char) dict from context.gather() so each lens can slice
exactly what it needs without passing the full context string.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

_MAX_TOTAL = 5000


def build(gathered: Any, messages: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Return a compact dict from a _Gathered object (context.gather result)."""
    return {
        "now": _trim(gathered.now_line, 120),
        "since": _trim_list(gathered.since, 600),
        "day_rows": _day_rows(gathered),
        "after_now": _trim_list(gathered.after, 800),
        "free": _trim(gathered.free, 300),
        "rules": _trim(gathered.rules, 600),
        "corrections": _trim(gathered.corrections, 400),
        "notebook": "",   # digest notebook lines — filled by brain if available
        "talk_tail": _talk_tail(messages, 6),
        "pressing": _trim(
            "\n".join(gathered.pressing) if gathered.pressing else "", 300),
    }


def _trim(text: str, cap: int) -> str:
    text = (text or "").strip()
    return text[:cap] if len(text) > cap else text


def _trim_list(items: List[str], cap: int) -> List[str]:
    result: List[str] = []
    total = 0
    for item in (items or []):
        s = (item or "").strip()
        if not s:
            continue
        if total + len(s) > cap:
            break
        result.append(s)
        total += len(s)
    return result


def _day_rows(gathered: Any) -> List[str]:
    rows: List[str] = []
    for row in (gathered.earlier or []):
        rows.append(row)
    for row in (gathered.after or []):
        rows.append(row)
    return _trim_list(rows, 1200)


def _talk_tail(messages: Optional[List[Dict[str, Any]]], n: int) -> List[str]:
    if not messages:
        return []
    tail = []
    for m in reversed(messages):
        role = m.get("role", "")
        if role not in ("user", "assistant"):
            continue
        content = str(m.get("content") or "").strip()
        if content:
            tail.append(f"{role}: {content[:200]}")
        if len(tail) >= n:
            break
    return list(reversed(tail))
