"""Parsing helpers kept for list_sorter.py and bench scripts."""

from __future__ import annotations

from typing import Any, Dict, Optional


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    """The first JSON object in a model reply (tolerates code fences and stray prose)."""
    import json
    import re
    cleaned = re.sub(r"```(?:json)?", "", text or "").strip()
    start = cleaned.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(cleaned)):
            if cleaned[i] == "{":
                depth += 1
            elif cleaned[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(cleaned[start:i + 1])
                        return value if isinstance(value, dict) else None
                    except ValueError:
                        break
        start = cleaned.find("{", start + 1)
    return None
