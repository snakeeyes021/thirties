"""One list-line change worked out on a note's body: the writer's `agent_edit` change, as the outbox keeps it.

The `lists` verb stages its line changes in this form (verbs/lists.py ``agent_op``). When Joplin is closed they are
kept in the outbox, and the writer works each one out again, on the note as it is then, with ``apply_edit``: the line
is found by its number and wording, so a line added above it meanwhile doesn't move the change to a wrong one.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_BOX_RE = re.compile(r"^(\s*)([-*+])\s+\[([ xX])\]\s?(.*)$")
_BULLET_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_NUMBERED_RE = re.compile(r"^(\s*)(\d+[.)])\s+(.*)$")
_MARKUP_START_RE = re.compile(r"^\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s)")


class LineEditError(Exception):
    """Refused note edit (reason returned to caller)."""


def _lines(body: str) -> List[str]:
    return body.split("\n") if body else []


def _tick(text: str, on: bool) -> Optional[str]:
    m = _BOX_RE.match(text)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)} [{'x' if on else ' '}] {m.group(4)}".rstrip()


def _indent_of(text: str) -> str:
    return re.match(r"^\s*", text).group(0)


def _indent_unit(lines: List[str]) -> str:
    for line in lines:
        ind = _indent_of(line)
        if ind and line.strip():
            return "\t" if ind.startswith("\t") else ind
    return "    "


def _new_line(text: str, indent: str = "", checkbox: bool = True) -> str:
    """The line to write: as given when it already has markup, else a to-do (or a plain bullet)."""
    text = str(text).rstrip("\n")
    if "\n" in text:
        raise LineEditError("One line at a time: the text has a line break.")
    if _MARKUP_START_RE.match(text):
        return indent + text.lstrip()
    return f"{indent}- [ ] {text.strip()}" if checkbox else f"{indent}- {text.strip()}"


def _change(verb: str, lines: List[str], i: int, op: Dict[str, Any]) -> List[str]:
    """``lines`` with the change made at index ``i`` (for add_line: the line it goes after, -1 for the top)."""
    if verb == "add_line":
        indent = _indent_of(lines[i]) if i >= 0 and not lines[i].lstrip().startswith("#") else ""
        if op.get("nested") and i >= 0:
            indent += _indent_unit(lines)
        lines.insert(i + 1, _new_line(op["text"], indent, op.get("checkbox", True)))
    elif verb in ("tick_line", "untick_line"):
        changed = _tick(lines[i], verb == "tick_line")
        if changed is None:
            raise LineEditError(f"Line {i + 1} has no checkbox: {lines[i]!r}.")
        lines[i] = changed
    elif verb == "edit_line":
        text, old = str(op["text"]), lines[i]
        if "\n" in text:
            raise LineEditError("One line at a time: the text has a line break.")
        if _MARKUP_START_RE.match(text):
            lines[i] = _indent_of(old) + text.lstrip()
        else:  # the words change; the indent, bullet and box stay
            m = _BOX_RE.match(old)
            b = _BULLET_RE.match(old) or _NUMBERED_RE.match(old)
            if m:
                lines[i] = f"{m.group(1)}{m.group(2)} [{m.group(3)}] {text.strip()}"
            elif b:
                lines[i] = f"{b.group(1)}{b.group(2)} {text.strip()}"
            else:
                lines[i] = _indent_of(old) + text.strip()
    elif verb == "remove_line":
        del lines[i]
    else:
        raise LineEditError(f"unknown change {verb!r}")
    if not any(line.strip() for line in lines):
        raise LineEditError("Refusing to empty the entire note.")
    return lines


def _end(lines: List[str]) -> int:
    """The last line with words on it (-1 for an empty note): where a line added at the end goes after."""
    anchor = len(lines) - 1
    while anchor >= 0 and not lines[anchor].strip():
        anchor -= 1
    return anchor


def _found(lines: List[str], number: Any, text: Optional[str]) -> int:
    """Where the line the change was worked out for is now: at its number if it still says the same, else the one
    line that says it (a line added above it meanwhile)."""
    n = int(number)
    if 1 <= n <= len(lines) and lines[n - 1] == text:
        return n - 1
    same = [k for k, line in enumerate(lines) if line == text]
    if len(same) == 1:
        return same[0]
    raise LineEditError("the line isn't there any more")


def apply_edit(op: Dict[str, Any], body: str) -> Optional[str]:
    """An "agent_edit" change made on ``body``, the note as it is when the change is written: the new body, or None
    when the line it was for isn't there any more."""
    lines = _lines(body)
    verb = op.get("verb")
    try:
        if verb == "add_line":
            after = op.get("after_line")
            i = _end(lines) if after is None else -1 if int(after) == 0 else _found(lines, after, op.get("_anchor"))
        else:
            i = _found(lines, op.get("line"), op.get("_expect"))
        return "\n".join(_change(str(verb), list(lines), i, op))
    except (LineEditError, KeyError, TypeError, ValueError):
        return None
