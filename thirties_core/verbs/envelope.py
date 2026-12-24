"""Shared report envelope, error codes, and pure argument parsers for verbs."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

# Canonical refusal codes
ERR_UNKNOWN_ID = "unknown_id"
ERR_AMBIGUOUS_TITLE = "ambiguous_title"
ERR_BAD_ARGS = "bad_args"
ERR_BAD_TIME = "bad_time"
ERR_WOULD_CORRUPT_NOTE = "would_corrupt_note"
ERR_NOTE_NOT_WRITABLE = "note_not_writable"
ERR_NOT_ALLOWED = "not_allowed"
ERR_DUPLICATE = "duplicate"
ERR_CHANGED_SINCE = "changed_since"
ERR_NEEDS_CONFIRMATION = "needs_confirmation"
ERR_UNSUPPORTED = "unsupported"

ALLOWED_BECAUSE: Dict[str, frozenset] = {
    "place": frozenset({"named", "make_room", "today_copy", "home_list"}),
    "change": frozenset({"named", "shift", "make_room", "today_copy"}),
    "take_off": frozenset({"named", "today_copy"}),
    "replan": frozenset({"named", "replan_range", "today_copy"}),
    "undo": frozenset({"named", "today_copy", "home_list", "own_line", "rekey"}),
    "record": frozenset({"named", "own_line"}),
    "record_day": frozenset({"named"}),
    "facts": frozenset({"named"}),
    "lists": frozenset({"named", "rekey", "today_copy"}),
    "period": frozenset({"named"}),
    "routine": frozenset({"named", "today_copy", "replan_range"}),
    "time_off": frozenset({"named"}),
    "remind": frozenset({"named", "today_copy"}),
    "quiet": frozenset({"named"}),
    "memory": frozenset({"named"}),
    "calendar": frozenset({"named"}),
    "settings": frozenset({"named"}),
}

_TIME_24_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_TIME_12_RE = re.compile(r"^(\d{1,2})(?::([0-5]\d))?\s*(am|pm)$", re.IGNORECASE)
_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UNDO_ID_RE = re.compile(r"^u_[0-9a-f]{10}$")


class VerbError(Exception):
    """Structured refusal from a verb (causes rollback; nothing persisted)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        candidates: Optional[List[Dict[str, Any]]] = None,
        needs_confirmation: Optional[Dict[str, Any]] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.candidates = candidates
        self.needs_confirmation = needs_confirmation
        self.details = details


def new_undo_id(dry_run: bool = False) -> str:
    prefix = "d_" if dry_run else "u_"
    return prefix + uuid.uuid4().hex[:10]


def strip_prefix(ref: str, expected: str = "") -> Tuple[str, str]:
    """Return (prefix, raw_id). Prefixes: 'p', 'l', 'n', 'r', 'm', ''."""
    s = str(ref or "").strip()
    if len(s) >= 2 and s[1] == ":" and s[0] in ("p", "l", "n", "r", "m"):
        p, raw = s[0], s[2:]
        if expected and p != expected:
            return p, raw
        return p, raw
    return "", s


def parse_day(value: Optional[str], today: date) -> date:
    """Parse 'YYYY-MM-DD', 'today', or 'tomorrow' against the diurnal today."""
    if value is None or str(value).strip() == "" or str(value).strip().lower() == "today":
        return today
    s = str(value).strip().lower()
    if s == "tomorrow":
        return today + timedelta(days=1)
    if s == "yesterday":
        return today - timedelta(days=1)
    if _ISO_DAY_RE.match(s):
        try:
            return date.fromisoformat(s)
        except ValueError as e:
            raise VerbError(ERR_BAD_ARGS, f"Invalid calendar date {value!r}.") from e
    raise VerbError(ERR_BAD_ARGS, f"Invalid day {value!r}; use YYYY-MM-DD, 'today', or 'tomorrow'.")


def parse_time(value: str, day_start: datetime) -> datetime:
    """Parse 24-hour 'HH:MM' (or unambiguous 'H:MM AM/PM') onto the diurnal day starting at day_start.

    Times earlier than day_start's wall clock belong to the next calendar night of the same diurnal day.
    No AM/PM guessing on bare times.
    """
    s = str(value or "").strip()
    m24 = _TIME_24_RE.match(s)
    if m24:
        hour, minute = int(m24.group(1)), int(m24.group(2))
    else:
        m12 = _TIME_12_RE.match(s)
        if not m12:
            raise VerbError(ERR_BAD_TIME, f"Invalid time {value!r}; use 24-hour HH:MM (e.g. '16:00').")
        h12 = int(m12.group(1))
        if not 1 <= h12 <= 12:
            raise VerbError(ERR_BAD_TIME, f"Invalid time {value!r}; use 24-hour HH:MM (e.g. '16:00').")
        minute = int(m12.group(2) or 0)
        ampm = m12.group(3).lower()
        hour = (h12 % 12) + (12 if ampm == "pm" else 0)

    tz = day_start.tzinfo
    cand = datetime.combine(day_start.date(), time(hour, minute), tzinfo=tz)
    if cand < day_start:
        cand += timedelta(days=1)
    return cand


def time_on(value: str, plan: Any, now: Optional[datetime] = None) -> datetime:
    """A clock time on this day's plan. From 04:00 to sunrise is that day's own early morning; after midnight but
    earlier than that is late the same night (day_edges.py)."""
    from thirties_core.day_edges import clock_base

    return parse_time(value, clock_base(plan, now))


def end_on(value: str, plan: Any, start: datetime, now: Optional[datetime] = None) -> datetime:
    """Where something that begins at ``start`` ends: an early-morning time not after it is the next morning's
    (Sleep from 23:00 to 06:30)."""
    end = time_on(value, plan, now)
    return end + timedelta(days=1) if end <= start and end < plan.day_start else end


def parse_minutes(value: Any, *, field_name: str = "minutes") -> int:
    param = field_name
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            if isinstance(value, str) and value.strip().isdigit():
                value = int(value.strip())
            else:
                raise ValueError
        except ValueError as e:
            raise VerbError(ERR_BAD_ARGS, f"{param} expects integer 1..1440, got {value!r}.") from e
    if not 1 <= value <= 1440:
        raise VerbError(ERR_BAD_ARGS, f"{param} range is 1..1440, got {value}.")
    return value


def fmt_hhmm(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.strftime("%H:%M")


def ok_read(verb: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ok": True,
        "verb": verb,
        "data": data,
        "undo_id": None,
        "dry_run": False,
    }


def ok_write(
    verb: str,
    *,
    summary: str,
    changed: List[Dict[str, Any]],
    conflicts_left: Optional[List[Dict[str, Any]]] = None,
    facts_broken: Optional[List[Dict[str, Any]]] = None,
    not_done: Optional[List[Dict[str, Any]]] = None,
    notes: Optional[List[str]] = None,
    undo_id: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    return {
        "ok": True,
        "verb": verb,
        "summary": summary,
        "changed": changed,
        "conflicts_left": list(conflicts_left or []),
        "facts_broken": list(facts_broken or []),
        "needs_confirmation": None,
        "not_done": list(not_done or []),
        "notes": list(notes or []),
        "undo_id": None if dry_run else undo_id,
        "dry_run": bool(dry_run),
    }


def err_report(verb: str, err: VerbError, *, dry_run: bool = False) -> Dict[str, Any]:
    error_obj: Dict[str, Any] = {"code": err.code, "message": err.message}
    if err.candidates is not None:
        error_obj["candidates"] = err.candidates
    if err.details is not None:
        error_obj["details"] = err.details
    out: Dict[str, Any] = {
        "ok": False,
        "verb": verb,
        "error": error_obj,
        "changed": [],
        "conflicts_left": [],
        "facts_broken": [],
        "needs_confirmation": err.needs_confirmation,
        "not_done": [],
        "notes": [],
        "undo_id": None,
        "dry_run": bool(dry_run),
    }
    return out


def validate_args(args: Any, schema: Dict[str, Any]) -> Dict[str, Any]:
    """Validate tool arguments against a JSON Schema subset used in specs.py."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise VerbError(ERR_BAD_ARGS, f"Arguments must be an object, got {type(args).__name__}.")
    if "_parse_error" in args:
        raise VerbError(ERR_BAD_ARGS, f"Invalid JSON arguments: {args['_parse_error']}")
    props = schema.get("properties") or {}
    req = schema.get("required") or []
    for k in req:
        if k not in args or args[k] is None:
            raise VerbError(ERR_BAD_ARGS, f"Missing required parameter {k!r}.")
    unknown = [k for k in args if k not in props]
    if unknown:
        raise VerbError(ERR_BAD_ARGS, f"Unknown parameter(s): {', '.join(sorted(unknown))}.")
    for k, val in args.items():
        if val is None:
            continue
        _check_type(k, val, props[k])
    if "corrects" in args and args["corrects"]:
        if not _UNDO_ID_RE.match(str(args["corrects"])):
            raise VerbError(ERR_BAD_ARGS, f"Invalid corrects undo_id {args['corrects']!r}.")
    return dict(args)


def _check_type(path: str, val: Any, sub: Dict[str, Any]) -> None:
    t = sub.get("type")
    if t == "string":
        if not isinstance(val, str):
            raise VerbError(ERR_BAD_ARGS, f"{path} must be a string.")
    elif t == "boolean":
        if not isinstance(val, bool):
            raise VerbError(ERR_BAD_ARGS, f"{path} must be a boolean.")
    elif t == "integer":
        if isinstance(val, bool) or not isinstance(val, int):
            raise VerbError(ERR_BAD_ARGS, f"{path} must be an integer.")
        if "minimum" in sub and val < sub["minimum"]:
            raise VerbError(ERR_BAD_ARGS, f"{path} must be >= {sub['minimum']}.")
        if "maximum" in sub and val > sub["maximum"]:
            raise VerbError(ERR_BAD_ARGS, f"{path} must be <= {sub['maximum']}.")
    elif t == "number":
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise VerbError(ERR_BAD_ARGS, f"{path} must be a number.")
    elif t == "array":
        if not isinstance(val, list):
            raise VerbError(ERR_BAD_ARGS, f"{path} must be an array.")
        if "minItems" in sub and len(val) < sub["minItems"]:
            raise VerbError(ERR_BAD_ARGS, f"{path} must have at least {sub['minItems']} item(s).")
        item_schema = sub.get("items")
        if item_schema:
            for i, elem in enumerate(val):
                _check_type(f"{path}[{i}]", elem, item_schema)
    elif t == "object":
        if not isinstance(val, dict):
            raise VerbError(ERR_BAD_ARGS, f"{path} must be an object.")
        sub_props = sub.get("properties")
        if sub_props is not None:
            for rk in sub.get("required") or []:
                if rk not in val or val[rk] is None:
                    raise VerbError(ERR_BAD_ARGS, f"Missing required field {path}.{rk}.")
            for sk, sv in val.items():
                if sk in sub_props and sv is not None:
                    _check_type(f"{path}.{sk}", sv, sub_props[sk])
    if "enum" in sub and val not in sub["enum"]:
        raise VerbError(ERR_BAD_ARGS, f"{path} must be one of {sub['enum']}, got {val!r}.")


@dataclass
class VerbContext:
    scheduler: Any
    joplin_engine: Any = None
    writer_factory: Any = None
    brain: str = ""
    turn_id: str = ""
    message: str = ""
    origin: str = "assistant"  # 'assistant' | 'user_command' | 'app'
    on_change: Any = None
    plan_tools: Any = None
    assistant_tools: Any = None
    services: Any = None
    notes_dir: Any = None
    extra: Dict[str, Any] = field(default_factory=dict)
