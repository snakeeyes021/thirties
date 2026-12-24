"""The schedule as the user wants it laid out: a presentation projection of the plan, nothing more.

``render_schedule`` takes a day plan and the clock and returns text: sections in the order the user chose
(Now, Next, Not Marked Yet, If there's time, Done today), times written the way they like them. It decides
nothing: it never moves, adds, drops or marks an item, and it has no opinion about what matters. Which section an
item lands in follows only from stored facts (its status and where it sits against the clock). The assistant picks
what to change; this only draws what is there.

The user's choices are one small JSON setting (``SETTING_KEY``), read by ``load_schedule_format`` and written by
``save_schedule_format``; anything missing falls back to ``DEFAULT_SCHEDULE_FORMAT``.

Pure Python: no GUI, no model, no network.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from thirties_core.clock import format_clock, thirty_ceil, thirty_of
from thirties_core.models import DayPlan, EventSpan, SpanCategory, SpanStatus

SETTING_KEY = "schedule.format"

# token, heading as the user reads it
SECTION_TOKENS: Tuple[Tuple[str, str], ...] = (
    ("now", "Now"),
    ("next", "Next"),
    ("not_marked", "Not Marked Yet"),
    ("if_time", "If there's time"),
    ("done", "Done today"),
)
_HEADINGS = dict(SECTION_TOKENS)

DEFAULT_SCHEDULE_FORMAT: Dict[str, Any] = {
    "sections": ["now", "next", "not_marked", "if_time"],
    "clock_12h": True,
    "half_hour_blocks": True,
    "hide_envelopes_in_now": True,
    "ranges_only_before_gap": True,
    "group_routines": True,
}
_BOOL_KEYS = tuple(k for k, v in DEFAULT_SCHEDULE_FORMAT.items() if isinstance(v, bool))
HALF = timedelta(minutes=30)
_PLANNABLE = (SpanCategory.TASK, SpanCategory.ACTIVITY)


# ----------------------------------------------------------------------------
# the setting
# ----------------------------------------------------------------------------

def validate_format(raw: Any) -> Dict[str, Any]:
    """The format with every missing key at its default. ValueError (in plain words) for anything unreadable."""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValueError("The schedule format must be a set of options.")
    unknown = sorted(set(raw) - set(DEFAULT_SCHEDULE_FORMAT))
    if unknown:
        raise ValueError(f"Unknown schedule option(s): {', '.join(str(k) for k in unknown)}.")
    out = copy.deepcopy(DEFAULT_SCHEDULE_FORMAT)
    for key in _BOOL_KEYS:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key} must be true or false.")
            out[key] = raw[key]
    if "sections" in raw:
        sections = raw["sections"]
        if isinstance(sections, str) or not isinstance(sections, Sequence):
            raise ValueError("sections must be a list of section names.")
        seen: List[str] = []
        for token in sections:
            if token not in _HEADINGS:
                raise ValueError(f"Unknown section {token!r}; choose from {', '.join(_HEADINGS)}.")
            if token not in seen:
                seen.append(token)
        out["sections"] = seen
    return out


def _lenient(raw: Any) -> Dict[str, Any]:
    """Like validate_format, but an unreadable stored value falls back to its default instead of failing."""
    out = copy.deepcopy(DEFAULT_SCHEDULE_FORMAT)
    if not isinstance(raw, Mapping):
        return out
    for key in _BOOL_KEYS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    sections = raw.get("sections")
    if isinstance(sections, Sequence) and not isinstance(sections, str):
        kept = [t for t in dict.fromkeys(sections) if t in _HEADINGS]
        if kept or not sections:
            out["sections"] = kept
    return out


def load_schedule_format(db: Any) -> Dict[str, Any]:
    """The user's stored format (defaults for whatever isn't set)."""
    if db is None:
        return copy.deepcopy(DEFAULT_SCHEDULE_FORMAT)
    from thirties_core.settings import Settings

    try:
        raw = Settings(db).get(SETTING_KEY)
    except Exception:
        raw = None
    return _lenient(raw)


def save_schedule_format(db: Any, fmt: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and store the format; returns what was stored. ValueError for anything unreadable."""
    clean = validate_format(fmt)
    from thirties_core.settings import Settings

    Settings(db).set(SETTING_KEY, clean)
    return clean


# ----------------------------------------------------------------------------
# rows
# ----------------------------------------------------------------------------

@dataclass
class Row:
    start: datetime
    end: datetime
    title: str
    ids: List[str] = field(default_factory=list)
    group: Optional[str] = None  # routine rows: the name they group under ("" when unnamed), else None

    def as_dict(self, h12: bool) -> Dict[str, Any]:
        return {"ids": [f"p:{i}" for i in self.ids], "title": self.title,
                "start": _clock(self.start, h12), "end": _clock(self.end, h12)}


def _clock(dt: datetime, h12: bool) -> str:
    return format_clock(dt) if h12 else dt.strftime("%H:%M")


def _when(a: datetime, b: datetime, h12: bool, range_: bool) -> str:
    if not range_:
        return _clock(a, h12)
    if not h12:
        return f"{a:%H:%M}–{b:%H:%M}"
    first = format_clock(a)
    if a.strftime("%p") == b.strftime("%p") and a.date() == b.date():
        first = first.rsplit(" ", 1)[0]  # "3:00–3:30 PM"
    return f"{first}–{format_clock(b)}"


def _is_routine(span: EventSpan) -> bool:
    return span.source == "routine" or str(span.id).startswith("routine-")


def _shown(span: EventSpan) -> bool:
    return not span.shown_only and not span.tentative and span.end_dt > span.start_dt


def _keeps_exact_clock(span: EventSpan, exact_ids: Iterable[str]) -> bool:
    return span.source == "calendar" or span.category == SpanCategory.CALENDAR or span.id in exact_ids \
        or span.exact_time


def _row(span: EventSpan, fmt: Mapping[str, Any], names: Mapping[str, str],
         exact_ids: Iterable[str] = ()) -> Row:
    a, b = span.start_dt, span.end_dt
    if fmt["half_hour_blocks"] and not _keeps_exact_clock(span, exact_ids):
        a, b = thirty_of(a), thirty_ceil(b)
        if b <= a:
            b = a + HALF
    key = span.title.strip().lower()
    group = names[key] if key in names else ("" if _is_routine(span) else None)
    return Row(a, b, span.title, [span.id], group)


def _merge_routines(rows: List[Row]) -> List[Row]:
    """Back-to-back routine steps of one routine become one row: "Name (step, step)", or "step, step" unnamed."""
    out: List[Row] = []
    run: List[Row] = []

    def flush() -> None:
        if len(run) < 2:
            out.extend(run)
        else:
            name = run[0].group or ""
            steps = ", ".join(r.title for r in run)
            out.append(Row(run[0].start, max(r.end for r in run), f"{name} ({steps})" if name else steps,
                           [i for r in run for i in r.ids], run[0].group))
        run.clear()

    for row in rows:
        if row.group is not None and run and run[-1].group == row.group and row.start <= max(r.end for r in run):
            run.append(row)
            continue
        flush()
        if row.group is None:
            out.append(row)
        else:
            run.append(row)
    flush()
    return out


def _lines(rows: List[Row], fmt: Mapping[str, Any], following: Optional[Row] = None) -> List[str]:
    """One line per row: its time, then its title. With ranges_only_before_gap, only a row with a gap after it
    shows where it ends; one the next row follows straight on from shows just its start."""
    h12 = fmt["clock_12h"]
    out = []
    for i, row in enumerate(rows):
        nxt = rows[i + 1] if i + 1 < len(rows) else following
        run_on = bool(fmt["ranges_only_before_gap"]) and nxt is not None and nxt.start <= row.end
        out.append(f"{_when(row.start, row.end, h12, not run_on)} – {row.title}")
    return out


# ----------------------------------------------------------------------------
# sections
# ----------------------------------------------------------------------------

def schedule_sections(plan: DayPlan, now: datetime, fmt: Optional[Mapping[str, Any]] = None, *,
                      routine_groups: Optional[Mapping[str, Sequence[str]]] = None,
                      exact_ids: Iterable[str] = ()) -> Dict[str, List[Row]]:
    """Each section's rows, by token (empty ones included), by where each span stands against ``now``."""
    f = validate_format(fmt)
    exact_set = frozenset(exact_ids)
    names: Dict[str, str] = {}
    for name, titles in (routine_groups or {}).items():
        for t in titles:
            names[str(t).strip().lower()] = str(name)
    if f["half_hour_blocks"]:
        lo, hi = thirty_of(now), thirty_of(now) + HALF
    else:
        lo, hi = now, now + timedelta(seconds=1)
    hide = f["hide_envelopes_in_now"]
    spans = sorted((s for s in plan.spans if _shown(s) and s.status != SpanStatus.SKIPPED),
                   key=lambda s: (s.start_dt.timestamp(), s.end_dt.timestamp()))

    def visible(s: EventSpan) -> bool:
        return not (hide and s.is_envelope)

    planned = [s for s in spans if s.status == SpanStatus.PLANNED and visible(s)]
    real = {s.id: s.as_happened() for s in planned}  # where Work stands now goes by when it really began or ended
    here = [s for s in planned if real[s.id].start_dt < hi and real[s.id].end_dt > lo
            and (s.actual_end is None or s.actual_end > now)]
    here_ids = {s.id for s in here}
    upcoming = [s for s in planned if real[s.id].start_dt >= hi and s.id not in here_ids]
    past = [s for s in planned if s.end_dt <= lo and s.id not in here_ids and s.category in _PLANNABLE
            and s.time_source not in ("running", "auto_done")]
    done = [s for s in spans if s.status == SpanStatus.DONE]

    def rows(items: Iterable[EventSpan]) -> List[Row]:
        built = [_row(s, f, names, exact_set) for s in items]
        return _merge_routines(built) if f["group_routines"] else built

    return {"now": rows(here), "next": rows(upcoming), "not_marked": [Row(s.start_dt, s.end_dt, s.title, [s.id])
                                                                         for s in past],
            "if_time": [], "done": rows(done)}


def _clean_if_time(plan: DayPlan, if_time_items: Sequence[str]) -> List[str]:
    """Open If there's time titles, excluding any already PLANNED on today's plan (Now, Next, or Not Marked Yet)."""
    planned = {s.title.strip().lower() for s in plan.spans if _shown(s) and s.status == SpanStatus.PLANNED}
    return [str(t).strip() for t in if_time_items if str(t).strip() and str(t).strip().lower() not in planned]


def render_schedule(plan: DayPlan, now: datetime, fmt: Optional[Mapping[str, Any]] = None, *,
                    if_time_items: Sequence[str] = (),
                    routine_groups: Optional[Mapping[str, Sequence[str]]] = None,
                    exact_ids: Iterable[str] = ()) -> str:
    """The schedule text, sections a blank line apart in the user's order. An empty Not Marked Yet, If there's
    time or Done today is left out; Now and Next always say something. ``routine_groups``: routine name ->
    its step titles, so back-to-back steps read "Name (step, step)"."""
    f = validate_format(fmt)
    sec = schedule_sections(plan, now, f, routine_groups=routine_groups, exact_ids=exact_ids)
    blocks: List[str] = []
    for token in f["sections"]:
        heading = _HEADINGS[token]
        if token == "now":
            lines = _lines(sec["now"], f, sec["next"][0] if sec["next"] else None)
            if lines:
                blocks.append("\n".join([f"{heading}:"] + lines))
            else:
                nxt = sec["next"][0] if sec["next"] else None
                blocks.append(f"{heading}: free" + (f" until {_clock(nxt.start, f['clock_12h'])}" if nxt else ""))
        elif token == "next":
            lines = _lines(sec["next"], f)
            blocks.append("\n".join([f"{heading}:"] + lines) if lines else f"{heading}: nothing else planned today")
        elif token == "not_marked":
            if sec["not_marked"]:
                blocks.append("\n".join([f"{heading}:"] + [r.title for r in sec["not_marked"]]))
        elif token == "if_time":
            titles = _clean_if_time(plan, if_time_items)
            if titles:
                blocks.append("\n".join([f"{heading}:"] + titles))
        elif token == "done":
            lines = _lines(sec["done"], f)
            if lines:
                blocks.append("\n".join([f"{heading}:"] + lines))
    return "\n\n".join(blocks)


def schedule_data(plan: DayPlan, now: datetime, fmt: Optional[Mapping[str, Any]] = None, *,
                  if_time_items: Sequence[str] = (),
                  routine_groups: Optional[Mapping[str, Sequence[str]]] = None,
                  exact_ids: Iterable[str] = ()) -> Dict[str, Any]:
    """The same sections as plain data (what ``look`` returns beside the text)."""
    f = validate_format(fmt)
    sec = schedule_sections(plan, now, f, routine_groups=routine_groups, exact_ids=exact_ids)
    items = {token: [r.as_dict(f["clock_12h"]) for r in sec[token]] for token, _ in SECTION_TOKENS}
    items["if_time"] = [{"title": t} for t in _clean_if_time(plan, if_time_items)]
    return {"text": render_schedule(plan, now, f, if_time_items=if_time_items, routine_groups=routine_groups,
                                    exact_ids=exact_ids),
            "format": f, "items": items}


__all__ = ["SETTING_KEY", "SECTION_TOKENS", "DEFAULT_SCHEDULE_FORMAT", "validate_format", "load_schedule_format",
           "save_schedule_format", "render_schedule", "schedule_sections", "schedule_data"]
